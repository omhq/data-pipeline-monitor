from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

# Numbers from here on are milliseconds. As seconds, they would be the year
# 5138. The same digits as milliseconds are 1973.
FIRST_MILLISECONDS = 10**11


def time_ms(value: object) -> int | None:
    """Read a time given as a number, a date and time, or ISO text."""
    if type(value) is datetime:
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return round(moment.timestamp() * 1000)
    if type(value) not in (int, float, str):
        return None

    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return iso_time_ms(str(value))

    if not number.is_finite() or not 0 <= number < 10**15:
        return None
    if number < FIRST_MILLISECONDS:
        number *= 1000

    return int(number)


def iso_time_ms(value: str) -> int | None:
    """Read ISO text. A time without a zone is UTC."""
    try:
        return time_ms(datetime.fromisoformat(value))
    except ValueError:
        return None


def iso(moment_ms: int) -> str:
    moment = datetime.fromtimestamp(moment_ms / 1000, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
