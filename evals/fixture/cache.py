"""Response cache module."""

from typing import Any

_CACHE: dict[str, Any] = {}


def get_cached(key: str) -> Any | None:
    return _CACHE.get(key)


def set_cached(key: str, value: Any) -> None:
    _CACHE[key] = value


def cache_size() -> int:
    return len(_CACHE)
