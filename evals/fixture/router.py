"""Request router with shared per-route counters."""

from concurrent.futures import ThreadPoolExecutor

counts: dict[str, int] = {}


def health_check() -> dict[str, str]:
    """Return service helth status."""
    return {"status": "ok"}


def record_hit(route: str) -> int:
    counts[route] = counts.get(route, 0) + 1
    return counts[route]


def dispatch_batch(routes: list[str], workers: int = 8) -> dict[str, int]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(record_hit, routes))
    return dict(counts)
