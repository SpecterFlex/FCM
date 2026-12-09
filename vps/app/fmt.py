"""Formatting helpers shared by the web UI (spec section 12.1).

Money is always stored as integer cents; the UI formats it with a narrow
non-breaking space as the thousands separator and two decimal digits.
"""
from datetime import datetime, timezone

# Narrow no-break space used for money and quantity grouping.
SEP = "\u202f"

CROP_NAMES_RU = {
    "wheat": "Пшеница",
    "barley": "Ячмень",
    "canola": "Рапс",
    "corn": "Кукуруза",
    "soybean": "Соя",
    "sunflower": "Подсолнечник",
    "potato": "Картофель",
    "sugarbeet": "Сахарная свёкла",
    "bale_hay_round": "Рулон сена",
    "bale_straw_round": "Рулон соломы",
}

TIER_NAMES_RU = {
    "easy": "Лёгкий",
    "normal": "Средний",
    "hard": "Сложный",
}


def _group(value: int) -> str:
    digits = str(abs(value))
    parts = []
    while len(digits) > 3:
        parts.append(digits[-3:])
        digits = digits[:-3]
    parts.append(digits)
    return SEP.join(reversed(parts))


def money_c(cents: int) -> str:
    """Integer cents -> '1\u202f234.56' (rubles with a narrow separator)."""
    # int() guard: SQL aggregates (sum) arrive as Decimal via psycopg.
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}{_group(whole)}.{frac:02d}"


def qty(value: int, unit: str = "L") -> str:
    """Grouped quantity with the unit name."""
    return f"{_group(int(value))} {unit}"


def crop_name(sku: str) -> str:
    return CROP_NAMES_RU.get(sku, sku)


def tier_name(tier: str) -> str:
    return TIER_NAMES_RU.get(tier, tier)


def ago(dt: datetime, now: datetime | None = None) -> str:
    """Human 'how long ago' in Russian, spec section 12.1."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    seconds = max(0, int((now - dt).total_seconds()))
    if seconds < 60:
        return "только что"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч назад"
    days = hours // 24
    return f"{days} дн назад"


def datetime_russian(dt: datetime) -> str:
    """'09.12.2026 18:30' style timestamp."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%d.%m.%Y %H:%M")