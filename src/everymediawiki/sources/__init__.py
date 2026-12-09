"""Source readers. Each writes rows to ``source_listing`` through :mod:`everymediawiki.sync`."""

from .base import Cursor, Listing, Page, Source
from .miraheze import Miraheze
from .weirdgloop import WeirdGloop
from .wikiapiary import WikiApiary
from .wikibase_cloud import WikibaseCloud
from .wikibase_world import WikibaseWorld
from .wikidata import Wikidata
from .wikigg import WikiGG
from .wikimedia import Wikimedia

SOURCES: dict[str, Source] = {
    s.name: s for s in (WikiApiary(), Wikimedia(), Miraheze(), WikibaseWorld(), WikibaseCloud(), WikiGG(), Wikidata(), WeirdGloop())
}

__all__ = ["SOURCES", "Cursor", "Listing", "Page", "Source"]
