"""Площадки, где куплен или продан предмет: Торговая площадка Steam и сторонние маркеты.

Сделки на сторонних маркетах — за реальные деньги: цена в валюте сделки, курс к USD — ЦБ РФ на дату сделки.
Значок — логотип маркета, скачанный с его сайта 01.12.2026 (web/static/markets/<code>.*); буквы на цветной
плашке (code → подпись, буквы, цвет) — запасной вариант, если файла нет.
"""

from pathlib import Path

ICON_DIR = Path(__file__).parent / "web" / "static" / "markets"


def icon_url(market: str) -> str | None:
    found = sorted(ICON_DIR.glob(f"{market}.*"))
    return f"/static/markets/{found[0].name}" if found else None


STEAM = "steam"

MARKETS: dict[str, tuple[str, str, str]] = {
    STEAM: ("Steam", "ST", "#47698c"),
    "csgo_market": ("Market.CSGO", "MC", "#e5622b"),
    "lis_skins": ("Lis-Skins", "LS", "#3c8d2f"),
    "cs_money": ("CS.Money", "CM", "#2b2f36"),
    "buff163": ("Buff163", "BF", "#c99a2e"),
    "youpin898": ("Youpin898", "YP", "#f2753a"),
    "c5game": ("C5Game", "C5", "#e23a3a"),
    "skinport": ("Skinport", "SP", "#2f6fdc"),
    "csfloat": ("CSFloat", "CF", "#1f9bd1"),
    "dmarket": ("DMarket", "DM", "#3fbe7a"),
    "bitskins": ("Bitskins", "BS", "#d6363c"),
    "tradeit": ("Tradeit.gg", "TI", "#7d4cdb"),
}


def is_external(market: str | None) -> bool:
    return (market or STEAM) != STEAM


def name(market: str | None) -> str:
    return MARKETS.get(market or STEAM, (market or "?",))[0]
