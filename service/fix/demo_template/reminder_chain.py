"""DEMO BUG (case C), not Platform code. A made-up module that schedules a recurring reminder chain.

A order with "repeat every N minutes, R times" should get R repeat reminders after the first one.
"""
from datetime import datetime, timedelta


def schedule_repeats(first: datetime, every_minutes: int, repeats: int) -> list[datetime]:
    """Times of the repeat reminders that follow the first reminder."""
    times = []
    n = 1
    while n < repeats:
        times.append(first + timedelta(minutes=every_minutes * n))
        n += 1
    return times
