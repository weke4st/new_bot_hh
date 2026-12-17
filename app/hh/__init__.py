"""HH.ru vacancy search, parsing, and application logic."""

from app.hh.parser import SearchParser, build_search_url, extract_hh_id_from_url

__all__ = ["HHClient", "SearchParser", "build_search_url", "extract_hh_id_from_url"]


def __getattr__(name):
    if name == "HHClient":
        from app.hh.client import HHClient
        return HHClient
    raise AttributeError(name)
