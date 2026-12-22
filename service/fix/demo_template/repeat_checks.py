"""Regression test for the demo bug. Named repeat_checks.py so the service's own pytest run does not collect it."""
from datetime import datetime, timedelta

from reminder_chain import schedule_repeats

FIRST = datetime(2026, 12, 1, 9, 0)


def test_three_repeats_give_three_reminders():
    times = schedule_repeats(FIRST, 30, 3)
    assert times == [FIRST + timedelta(minutes=30), FIRST + timedelta(minutes=60), FIRST + timedelta(minutes=90)]


def test_no_repeats_give_no_reminders():
    assert schedule_repeats(FIRST, 30, 0) == []
