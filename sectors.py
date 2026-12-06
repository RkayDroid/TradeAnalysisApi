"""
The sector taxonomy: the 11 sectors Yahoo Finance classifies equities
into (Morningstar's scheme - "Consumer Cyclical", "Healthcare" - not
GICS's "Consumer Discretionary", "Health Care").

This is reference data that ships with the code, like the `Period` enum:
no upstream call, no database, the same answer with the cache off or the
budget exhausted. It is neither cached upstream data (the L2 file, which
expires and can be wiped) nor user state (the state database). Yahoo has
used these 11 sectors unchanged for years; a change is a code change.

Each sector has two spellings, and Yahoo's APIs want specific ones:

* `key`  - lower-case slug: Yahoo's `sectorKey` in `.info`, and the id
           `yf.Sector(key)` takes (`technology`, `financial-services`).
* `name` - display name: Yahoo's `sector` in `.info` (what
           `/stock/{symbol}` serves as `sector`), and the only value the
           screener's `sector` filter accepts (`Technology`).

The list is our own copy rather than an import of yfinance's
`SECTOR_INDUSTY_MAPPING`, which is an internal constant with no
stability promise. The offline tests check that this list still agrees
with it and with the screener's accepted values, and an opt-in live
test checks it against Yahoo.
"""

from typing import NamedTuple, Optional, Tuple


class Sector(NamedTuple):
    key: str  # Yahoo's sectorKey, e.g. "technology"
    name: str  # Yahoo's sector display name, e.g. "Technology"

    def as_json(self) -> dict:
        return {"key": self.key, "name": self.name}


# Ordered by name, as Yahoo lists them.
SECTORS: Tuple[Sector, ...] = (
    Sector("basic-materials", "Basic Materials"),
    Sector("communication-services", "Communication Services"),
    Sector("consumer-cyclical", "Consumer Cyclical"),
    Sector("consumer-defensive", "Consumer Defensive"),
    Sector("energy", "Energy"),
    Sector("financial-services", "Financial Services"),
    Sector("healthcare", "Healthcare"),
    Sector("industrials", "Industrials"),
    Sector("real-estate", "Real Estate"),
    Sector("technology", "Technology"),
    Sector("utilities", "Utilities"),
)

_BY_SPELLING = {spelling.casefold(): sector for sector in SECTORS for spelling in (sector.key, sector.name)}


def find_sector(value: str) -> Optional[Sector]:
    """The sector `value` names - its key or its display name, trimmed and
    case-insensitive (`technology`, `Technology`, `financial services`,
    `Financial-Services`) - or None."""
    return _BY_SPELLING.get(value.strip().casefold())
