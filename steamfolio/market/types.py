from dataclasses import dataclass

from steamfolio.currencies import Currency


class MarketError(Exception):
    """Steam не отдал данные (сеть, лимит запросов, неожиданный ответ)."""


class RateLimited(MarketError):
    """HTTP 429: не продолжать серию запросов к Steam до окончания паузы."""

    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"HTTP 429, пауза {retry_after:.0f} с")


@dataclass(frozen=True)
class Quote:
    market_hash_name: str
    currency: Currency
    best_buy: int | None  # лучший ордер на покупку, в сотых долях; None — ордеров нет
    lowest_sell: int | None  # самый дешёвый лот на продажу
    source: str  # 'histogram' | 'orderbook'
