"""Tests for masking.py (issue #11). Run from the repo root:
python -m pytest service/tests/test_masking.py -v
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import masking  # noqa: E402
from masking import mask  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_state():
    masking._placeholders.clear()
    masking._counters.clear()
    masking._known_names.clear()


def test_email_is_masked_and_stable():
    out = mask("Mail ravi.kumar@acme.com or Ravi.Kumar@ACME.com, not sita@acme.com")
    assert out == "Mail [EMAIL_1] or [EMAIL_1], not [EMAIL_2]"


@pytest.mark.parametrize("text", [
    "call 9876543210 now", "call +91 98765 43210 now", "call +91-9876543210 now",
    "call (98765) 43210 now", "call 98765-43210 now", "call 98765 43210 now",
])
def test_phone_formats_are_masked_to_the_same_placeholder(text):
    out = mask(text)
    assert "9876" not in out and "43210" not in out
    assert out == "call [PHONE_1] now"


def test_phone_with_and_without_country_code_is_the_same_person():
    assert mask("+91 9876543210 / 9876543210") == "[PHONE_1] / [PHONE_1]"


@pytest.mark.parametrize("text", [
    "Order WP/NW/OPS/26/00041 is pending",
    "Order number 487956 is pending",
    "Ticket PRJB-7795 and PRJT-1203",
    "Since 2026-12-11 10:30",
    "Reference 20261211103000 logged",
    "Reminder every 30 minutes, 3 times",
    "1234567890123456",
])
def test_not_personal_data_is_left_alone(text):
    assert mask(text) == text


def test_employee_ids():
    out = mask("Employee ID: A12345 and EMP-10234, also emp 9981 and employee no 55501")
    assert "A12345" not in out and "10234" not in out and "9981" not in out and "55501" not in out
    assert out.count("[EMPID_") == 4
    assert mask("EMP-10234") == mask("emp 10234") == mask("EMP_10234")  # same id, same placeholder


@pytest.mark.parametrize("text, secret", [
    ("Mr. Ravi Kumar called", "Ravi"),
    ("Spoke with Dr Sita Rao yesterday", "Sita"),
    ("My name is Anil Verma and I manage the site", "Anil"),
    ("Reported by Priya Nair.", "Priya"),
    ("Please check.\nRegards,\nSuresh Babu", "Suresh"),
    ("Thanks,\nMeena", "Meena"),
])
def test_names_after_honorifics_cues_and_signoffs(text, secret):
    out = mask(text)
    assert secret not in out and "[PERSON_1]" in out


def test_same_name_same_placeholder_different_name_different_placeholder():
    out = mask("Reported by Priya Nair. Later, Mr Priya Nair and Dr Arun Das agreed.")
    assert out.count("[PERSON_1]") == 2 and out.count("[PERSON_2]") == 1 and "Arun" not in out


def test_cue_does_not_eat_product_words():
    for text in ("This is Work Order V2 in the portal", "I am Unable to log in",
                 "Contact Support for help", "Please contact Service Alert team"):
        assert mask(text) == text


def test_registered_names_are_masked_anywhere():
    masking.register_names(["Gopal Rao", "Ravi"])
    out = mask("gopal rao told us. Ravi also. Raviraj is someone else.")
    assert out == "[PERSON_1] told us. [PERSON_2] also. Raviraj is someone else."


def test_idempotent_and_non_strings_pass_through():
    once = mask("Mr Ravi Kumar, ravi@acme.com, +91 98765 43210, EMP-10234")
    assert mask(once) == once
    assert mask("") == "" and mask(None) is None and mask(5) == 5


def test_demo_cases_are_unchanged_and_a_mixed_report_is_fully_masked():
    a = "Client called. Their approver stopped getting Work Order reminders. Not sure since when."
    b = ("Subject: Same reminder many times. Since yesterday our approvers get the same 'still "
         "awaiting your action' push two or three times every interval for one order. The order "
         "was re-requested once. Please check.")
    assert mask(a) == a and mask(b) == b
    out = mask("Hi, this is Ravi Kumar (ravi@acme.com, 98765 43210, EMP-10234). Order 487956 pending.")
    for secret in ("Ravi", "acme", "98765", "10234"):
        assert secret not in out
    assert "487956" in out


def test_register_reporter_masks_full_name_and_each_part():
    masking.register_reporter("Priya  Nair")
    out = mask("Priya Nair called. Later priya said nair will follow up.")
    assert out == "[PERSON_1] called. Later [PERSON_2] said [PERSON_3] will follow up."


@pytest.mark.parametrize("reporter", ["Support Desk", "csm@acme.com", "", None, "Al", 5])
def test_register_reporter_skips_non_names(reporter):
    masking.register_reporter(reporter)
    text = "Please contact Support Desk, the desk will reply to Al"
    assert mask(text) == text
