"""Event source parsers."""

from eventscout.scraper.parsers.base import BaseParser, SourceConfig
from eventscout.scraper.parsers.dobay import DobayParser
from eventscout.scraper.parsers.funcheap import FuncheapParser
from eventscout.scraper.parsers.nineteenhz import NineteenhzParser
from eventscout.scraper.parsers.sfstation import SfstationParser

__all__ = [
    "BaseParser",
    "DobayParser",
    "FuncheapParser",
    "NineteenhzParser",
    "SfstationParser",
    "SourceConfig",
]
