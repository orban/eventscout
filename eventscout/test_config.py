from eventscout.config import load_sources

SOURCES_YAML = """
sources:
  first:
    name: "First"
    url: "https://first.example/"
    parser: "first"
  ranked:
    name: "Ranked"
    url: "https://ranked.example/"
    parser: "ranked"
    priority: 9
  retired:
    name: "Retired"
    url: "https://retired.example/"
    parser: "retired"
    enabled: false
  fourth:
    name: "Fourth"
    url: "https://fourth.example/"
    parser: "fourth"
"""


def test_source_priority_falls_back_to_file_order_and_explicit_ranks_win(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(SOURCES_YAML)

    sources = load_sources(path)

    assert {key: config["priority"] for key, config in sources.items()} == {
        "first": 1,
        "ranked": 9,
        "fourth": 4,
    }


def test_include_disabled_returns_the_whole_registry_with_its_flags(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(SOURCES_YAML)

    sources = load_sources(path, include_disabled=True)

    assert {key: config["enabled"] for key, config in sources.items()} == {
        "first": True,
        "ranked": True,
        "retired": False,
        "fourth": True,
    }
    assert sources["retired"]["priority"] == 3


def test_a_missing_sources_file_loads_nothing(tmp_path):
    assert load_sources(tmp_path / "absent.yaml") == {}
