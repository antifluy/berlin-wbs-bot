"""Listing sources. FETCHERS maps a source name to its fetch coroutine."""
from .ka import kleinanzeigen
from .misc import immowelt, immoscout, ohne_makler, wggesucht
from .ibw import FETCHERS

__all__ = ["FETCHERS", "immoscout", "immowelt", "kleinanzeigen",
           "ohne_makler", "wggesucht"]
