"""Deterministic projection of per-source observations into canonical events."""

import html
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from eventscout.config import settings

logger = logging.getLogger(__name__)

MATCH_WINDOW_SECONDS = 90 * 60

STATUS_SCHEDULED = "scheduled"
STATUS_POSTPONED = "postponed"
STATUS_CANCELLED = "cancelled"
STATUS_RANK = {STATUS_SCHEDULED: 0, STATUS_POSTPONED: 1, STATUS_CANCELLED: 2}

TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
}

EVENT_COLUMNS = (
    "title",
    "description",
    "start_time",
    "end_time",
    "venue_name",
    "venue_address",
    "latitude",
    "longitude",
    "url",
    "image_url",
    "price",
    "category",
    "source_id",
    "source_event_id",
    "canonical_key",
    "status",
    "is_all_day",
)

DATETIME_COLUMNS = frozenset({"start_time", "end_time"})

RESOLVED_FIELDS = (
    "title",
    "description",
    "start_time",
    "end_time",
    "venue_name",
    "venue_address",
    "latitude",
    "longitude",
    "url",
    "image_url",
    "price",
    "category",
)

SAFE_URL_SCHEMES = frozenset({"http", "https"})

URL_FIELDS = frozenset({"url", "image_url"})


class Occurrence(Protocol):
    """What matching needs from a record; satisfied by both `Event` and `Observation`."""

    @property
    def title(self) -> str: ...

    @property
    def start_time(self) -> datetime | None: ...

    @property
    def venue_name(self) -> str | None: ...

    @property
    def is_all_day(self) -> bool: ...


class SourceRank(Protocol):
    """The yaml-side source registry the projection consults; `SourceConfig` satisfies it."""

    @property
    def key(self) -> str: ...

    @property
    def priority(self) -> int: ...

    @property
    def enabled(self) -> bool: ...


@dataclass(frozen=True)
class ProjectionSource:
    """A source's yaml membership and trust rank."""

    key: str
    priority: int
    enabled: bool = True


@dataclass
class Observation:
    """One source's record of an occurrence, as the projection reads it."""

    id: int
    event_id: int | None
    source_id: int
    source_key: str
    source_event_id: str
    priority: int
    url: str
    title: str
    description: str | None
    start_time: datetime
    end_time: datetime | None
    venue_name: str | None
    venue_address: str | None
    latitude: float | None
    longitude: float | None
    image_url: str | None
    price: str | None
    category: str | None
    is_all_day: bool
    status: str
    last_seen: datetime | None


@dataclass
class ResolvedEvent:
    """The canonical row a cluster resolves to."""

    title: str
    description: str | None
    start_time: datetime
    end_time: datetime | None
    venue_name: str | None
    venue_address: str | None
    latitude: float | None
    longitude: float | None
    url: str
    image_url: str | None
    price: str | None
    category: str | None
    source_id: int
    source_event_id: str
    status: str
    is_all_day: bool
    canonical_key: str = ""


def normalize_text(value: str | None) -> str:
    """Normalize human text for deterministic matching."""
    if not value:
        return ""
    value = html.unescape(value)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.casefold().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", value))


def normalize_venue(value: str | None) -> str:
    normalized = normalize_text(value)
    normalized = re.sub(r"\b(?:san francisco|sf|california|ca)\b", " ", normalized)
    normalized = re.sub(r"^the\s+", "", normalized)
    return " ".join(normalized.split())


def normalize_url(value: str) -> str:
    """Remove tracking noise without conflating distinct ticket URLs."""
    if not value:
        return ""
    parts = urlsplit(value)
    query = [
        (key, item)
        for key, item in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING_QUERY_KEYS
    ]
    host = parts.netloc.casefold()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.casefold(), host, path, urlencode(query), ""))


def safe_url(value: str | None) -> str | None:
    """Allow only absolute http(s) URLs through to hrefs and payloads.

    Scraped pages can carry javascript:/data: URLs, which autoescaping does not
    defuse inside an href. Everything else — including scheme-relative and
    malformed values — is treated as absent rather than rendered.
    """
    if not value:
        return None
    try:
        scheme = urlsplit(value).scheme
    except ValueError:
        return None
    return value if scheme in SAFE_URL_SCHEMES else None


def canonical_key(event: Occurrence) -> str:
    if not event.start_time:
        raise ValueError("event.start_time is required")
    return "|".join(
        [
            normalize_text(event.title),
            event.start_time.strftime("%Y-%m-%dT%H:%M"),
            normalize_venue(event.venue_name),
        ]
    )


def _tokens(value: str) -> set[str]:
    return {token for token in value.split() if token}


def _similarity(left: str, right: str) -> tuple[float, float]:
    if not left or not right:
        return 0.0, 0.0
    sequence = SequenceMatcher(None, left, right).ratio()
    left_tokens = _tokens(left)
    right_tokens = _tokens(right)
    containment = len(left_tokens & right_tokens) / min(len(left_tokens), len(right_tokens))
    return sequence, containment


def events_match(left: Occurrence, right: Occurrence) -> bool:
    """Conservatively decide whether two observations describe one occurrence."""
    if not left.start_time or not right.start_time:
        return False
    left_all_day = bool(left.is_all_day)
    right_all_day = bool(right.is_all_day)
    if left_all_day != right_all_day:
        return False
    if left_all_day:
        if left.start_time.date() != right.start_time.date():
            return False
    elif abs((left.start_time - right.start_time).total_seconds()) > MATCH_WINDOW_SECONDS:
        return False

    title_sequence, title_containment = _similarity(
        normalize_text(left.title), normalize_text(right.title)
    )
    left_venue = normalize_venue(left.venue_name)
    right_venue = normalize_venue(right.venue_name)
    venue_sequence, venue_containment = _similarity(left_venue, right_venue)

    if left_venue and right_venue:
        venue_matches = venue_sequence >= 0.72 or venue_containment >= 0.8
    else:
        venue_matches = title_sequence >= 0.97

    title_matches = title_sequence >= 0.88 or title_containment >= 0.8
    return title_matches and venue_matches


def sort_observations(observations: Iterable[Observation]) -> list[Observation]:
    """Order observations so clustering and anchoring never depend on row order."""
    return sorted(
        observations,
        key=lambda observation: (
            observation.priority,
            observation.source_id,
            observation.source_event_id,
        ),
    )


def cluster_observations(observations: Iterable[Observation]) -> list[list[Observation]]:
    """Group observations greedily; two observations of one source never co-cluster."""
    clusters: list[list[Observation]] = []
    for observation in sort_observations(observations):
        for cluster in clusters:
            if any(member.source_id == observation.source_id for member in cluster):
                continue
            if any(events_match(observation, member) for member in cluster):
                cluster.append(observation)
                break
        else:
            clusters.append([observation])
    return clusters


def _resolution_order(members: Sequence[Observation]) -> list[Observation]:
    return sorted(
        members,
        key=lambda member: (
            member.priority,
            -(member.last_seen.timestamp() if member.last_seen else 0),
            member.source_id,
            member.source_event_id,
        ),
    )


def _first_value(members: Sequence[Observation], name: str) -> Any:
    for member in members:
        value = getattr(member, name)
        if name in URL_FIELDS:
            # An unsafe URL falls through to the next trusted source's value
            # instead of blanking the field for the whole cluster.
            value = safe_url(value)
        if value is not None and value != "":
            return value
    return None


def resolve_cluster(members: Sequence[Observation]) -> ResolvedEvent:
    """Per field, the most trusted non-null value wins; freshness breaks rank ties."""
    anchor = members[0]
    ordered = _resolution_order(members)
    values = {name: _first_value(ordered, name) for name in RESOLVED_FIELDS}
    # events.url is NOT NULL; when no source offers a safe URL the templates and
    # payloads treat the empty string as "no link".
    values["url"] = values["url"] or ""
    resolved = ResolvedEvent(
        **values,
        source_id=anchor.source_id,
        source_event_id=anchor.source_event_id,
        status=max(members, key=lambda member: STATUS_RANK.get(member.status, 0)).status,
        is_all_day=bool(ordered[0].is_all_day),
    )
    return replace(resolved, canonical_key=canonical_key(resolved))


def parse_datetime(value) -> datetime | None:
    """Read a stored timestamp: datetimes and None pass through, unparseable values are None."""
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _start_of_day(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _prune_expired(conn: sqlite3.Connection, now: datetime) -> None:
    cutoff = _start_of_day(now) - timedelta(days=settings.delete_after_days)
    conn.execute(
        "DELETE FROM event_observations WHERE COALESCE(end_time, start_time) < ?",
        (cutoff,),
    )


def _load_observations(
    conn: sqlite3.Connection, ranks: dict[str, SourceRank], now: datetime
) -> list[Observation]:
    """Read the observations allowed to contribute: registered source, successful recently."""
    stale_cutoff = now - timedelta(days=settings.stale_after_days)
    rows = conn.execute(
        """
        SELECT observation.*, sources.key AS source_key, sources.last_success_at AS last_success_at
        FROM event_observations observation
        JOIN sources ON sources.id = observation.source_id
        ORDER BY observation.id
        """
    ).fetchall()
    live: list[Observation] = []
    for row in rows:
        config = ranks.get(row["source_key"])
        if config is None:
            continue
        # A source that never recorded a success predates the timestamp rather than
        # having gone quiet, so only a recorded-but-old success suppresses it.
        last_success = parse_datetime(row["last_success_at"])
        if last_success is not None and last_success < stale_cutoff:
            continue
        live.append(
            Observation(
                id=row["id"],
                event_id=row["event_id"],
                source_id=row["source_id"],
                source_key=row["source_key"],
                source_event_id=row["source_event_id"],
                priority=config.priority,
                url=row["url"],
                title=row["title"],
                description=row["description"],
                start_time=parse_datetime(row["start_time"]),
                end_time=parse_datetime(row["end_time"]),
                venue_name=row["venue_name"],
                venue_address=row["venue_address"],
                latitude=row["latitude"],
                longitude=row["longitude"],
                image_url=row["image_url"],
                price=row["price"],
                category=row["category"],
                is_all_day=bool(row["is_all_day"]),
                status=row["status"],
                last_seen=parse_datetime(row["last_seen"]),
            )
        )
    return live


def _event_values(resolved: ResolvedEvent) -> tuple:
    return tuple(getattr(resolved, column) for column in EVENT_COLUMNS)


def _current_values(row: sqlite3.Row) -> tuple:
    return tuple(
        parse_datetime(row[column]) if column in DATETIME_COLUMNS else row[column]
        for column in EVENT_COLUMNS
    )


def _insert_event(conn: sqlite3.Connection, resolved: ResolvedEvent, now: datetime) -> int:
    columns = ", ".join(EVENT_COLUMNS)
    placeholders = ", ".join("?" * len(EVENT_COLUMNS))
    row = conn.execute(
        f"""
        INSERT INTO events ({columns}, created_at, updated_at)
        VALUES ({placeholders}, ?, ?)
        RETURNING id
        """,
        (*_event_values(resolved), now, now),
    ).fetchone()
    return row["id"]


def _update_event(
    conn: sqlite3.Connection,
    event_id: int,
    current: sqlite3.Row,
    resolved: ResolvedEvent,
    now: datetime,
) -> None:
    values = _event_values(resolved)
    if _current_values(current) == values:
        return
    assignments = ", ".join(f"{column} = ?" for column in EVENT_COLUMNS)
    conn.execute(
        f"UPDATE events SET {assignments}, updated_at = ? WHERE id = ?",
        (*values, now, event_id),
    )


def _link_members(conn: sqlite3.Connection, cluster: Sequence[Observation], event_id: int) -> None:
    ids = [member.id for member in cluster if member.event_id != event_id]
    if not ids:
        return
    placeholders = ", ".join("?" * len(ids))
    conn.execute(
        f"UPDATE event_observations SET event_id = ? WHERE id IN ({placeholders})",
        (event_id, *ids),
    )


def _clear_reassigned_identities(
    conn: sqlite3.Connection,
    claims: Sequence[tuple[list[Observation], int | None]],
    snapshot: dict[int, sqlite3.Row],
) -> None:
    """events.UNIQUE(source_id, source_event_id) spans rows this run is still rewriting:
    a re-anchored row holds the identity another row is about to claim."""
    reassigned = [
        event_id
        for cluster, event_id in claims
        if event_id is not None
        and (snapshot[event_id]["source_id"], snapshot[event_id]["source_event_id"])
        != (cluster[0].source_id, cluster[0].source_event_id)
    ]
    if not reassigned:
        return
    placeholders = ", ".join("?" * len(reassigned))
    conn.execute(
        f"UPDATE events SET source_id = NULL, source_event_id = NULL WHERE id IN ({placeholders})",
        reassigned,
    )


def _drop_unclaimed(conn: sqlite3.Connection, claimed: set[int]) -> None:
    """Event rows no cluster claims go; their observations survive, unlinked."""
    if not claimed:
        conn.execute("UPDATE event_observations SET event_id = NULL WHERE event_id IS NOT NULL")
        conn.execute("DELETE FROM events")
        return
    ids = sorted(claimed)
    placeholders = ", ".join("?" * len(ids))
    conn.execute(
        f"""
        UPDATE event_observations SET event_id = NULL
        WHERE event_id IS NOT NULL AND event_id NOT IN ({placeholders})
        """,
        ids,
    )
    conn.execute(f"DELETE FROM events WHERE id NOT IN ({placeholders})", ids)


def project(conn: sqlite3.Connection, source_configs: Iterable[SourceRank], now: datetime) -> int:
    """Rebuild canonical events from live observations inside the caller's transaction."""
    ranks = {config.key: config for config in source_configs if config.enabled}
    _prune_expired(conn, now)
    clusters = cluster_observations(_load_observations(conn, ranks, now))
    snapshot = {row["id"]: row for row in conn.execute("SELECT * FROM events").fetchall()}

    claims: list[tuple[list[Observation], int | None]] = []
    claimed: set[int] = set()
    for cluster in clusters:
        anchor_event_id = cluster[0].event_id
        reusable = anchor_event_id in snapshot and anchor_event_id not in claimed
        claims.append((cluster, anchor_event_id if reusable else None))
        if reusable:
            claimed.add(anchor_event_id)

    _drop_unclaimed(conn, claimed)
    _clear_reassigned_identities(conn, claims, snapshot)
    for cluster, event_id in claims:
        try:
            resolved = resolve_cluster(cluster)
            if event_id is None:
                event_id = _insert_event(conn, resolved, now)
            else:
                _update_event(conn, event_id, snapshot[event_id], resolved, now)
            _link_members(conn, cluster, event_id)
        except Exception:
            logger.error(
                "projection failed for cluster: observation_ids=%s source_ids=%s titles=%s",
                [member.id for member in cluster],
                [member.source_id for member in cluster],
                [member.title for member in cluster],
            )
            raise

    logger.debug(
        "projected %d events from %d live observations",
        len(clusters),
        sum(len(cluster) for cluster in clusters),
    )
    return len(clusters)
