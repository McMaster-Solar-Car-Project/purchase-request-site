from datetime import UTC, datetime
from zoneinfo import ZoneInfo

TORONTO = ZoneInfo("America/Toronto")


def stored_utc(value: datetime) -> datetime:
    """SQLite in the offline suite drops offsets. All persisted instants are UTC."""
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def business_time(instant: datetime | None = None) -> datetime:
    if instant is None:
        instant = datetime.now(UTC)
    if instant.tzinfo is None:
        raise ValueError("Expected an aware instant")
    return instant.astimezone(TORONTO)
