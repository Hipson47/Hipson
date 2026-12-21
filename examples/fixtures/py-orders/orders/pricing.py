from threading import Lock


class PriceCache:
    def __init__(self) -> None:
        self._prices: dict[str, int] = {}
        self._cache: dict[str, int] = {}
        self._lock = Lock()

    def get(self, sku: str) -> int:
        with self._lock:
            if sku not in self._cache:
                self._cache[sku] = self._prices[sku]
            return self._cache[sku]

    def update(self, sku: str, unit_price_cents: int) -> None:
        with self._lock:
            self._prices[sku] = unit_price_cents
            self._cache.pop(sku, None)
