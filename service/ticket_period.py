"""Current reporting month in IST, expressed as Platform's naive UTC timestamps."""
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def current_month_utc(now: datetime | None = None) -> tuple[datetime, datetime]:
    current = (now or datetime.now(timezone.utc)).astimezone(IST)
    start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return tuple(point.astimezone(timezone.utc).replace(tzinfo=None) for point in (start, end))
