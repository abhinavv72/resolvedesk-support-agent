"""A login report: the account is checked, known facts are not asked again, and replies show the real address."""
import json

import pytest
from pydantic import BaseModel

import db
import llm as llm_mod
import local_brain
import masking
import platform_db
import reproduce

MAIL = "asha.k@example.com"
REPORT = f"[Product Support T/ABCD/CII/26/00007]\n\n{MAIL} is unable to login"


@pytest.fixture()
def accounts(monkeypatch):
    rows = []
    monkeypatch.setattr(platform_db, "configured", lambda: True)
    monkeypatch.setattr(platform_db, "login_accounts", lambda org, email: rows)
    return rows


def _case():
    case_id = db.create_case(1000, "Portal user", "support_ticket", False, REPORT, None, created_by_user_id=101)
    db.save_issue(case_id, {"module": "Users and login"})
    return case_id


def _account(by_email=True, user_status=1, member=True, role=True):
    return {"by_email": by_email, "user_status": user_status, "member": member, "has_role": role}


def test_no_account_with_the_email_is_reproduced(accounts):
    result = reproduce.run(_case())
    assert result["verdict"] == "reproduced"
    assert f"No account has the email {MAIL}" in result["summary"]


def test_a_member_with_the_same_login_name_is_pointed_out_not_claimed(accounts):
    accounts.append(_account(by_email=False))
    result = reproduce.run(_case())
    assert result["verdict"] == "could_not_test"
    assert "login name" in result["summary"]


@pytest.mark.parametrize("account, words", [(_account(user_status=0), "inactive"),
                                            (_account(member=False), "not an active member"),
                                            (_account(role=False), "no role")])
def test_an_account_that_cannot_sign_in_is_reproduced(accounts, account, words):
    accounts.append(account)
    result = reproduce.run(_case())
    assert result["verdict"] == "reproduced" and words in result["summary"]


def test_a_healthy_account_is_not_reproduced(accounts):
    accounts.append(_account())
    result = reproduce.run(_case())
    assert result["verdict"] == "not_reproduced"
    assert any("Password" in c["detail"] for c in result["checks"])


def test_the_account_query_reads_no_secret_and_is_scoped(monkeypatch):
    asked = []
    monkeypatch.setattr(platform_db, "_select", lambda sql, args: asked.append((sql, args)) or [])
    assert platform_db.login_accounts(1000, MAIL) == []
    sql, args = asked[0]
    assert "organisation_id = ?" in sql and 1000 in args
    assert "password" not in sql.lower() and "token" not in sql.lower()


def test_an_account_already_named_is_not_asked_for():
    out = local_brain.questions({"issue": {"module": "Users and login"}, "text": REPORT,
                                 "checklist": [{"slot": "record"}, {"slot": "when_often"}]})["questions"]
    assert [q["slot"] for q in out] == ["when_often"]


def test_a_format_hint_is_never_offered_as_an_answer():
    out = local_brain.questions({"issue": {"module": "Work Order V2"}, "text": "It is wrong",
                                 "checklist": [{"slot": "record"}, {"slot": "when_often"}]})["questions"]
    assert out and all(q["suggestedAnswer"].startswith("e.g. ") for q in out)


def test_a_model_reply_gets_back_only_the_values_it_was_sent(monkeypatch):
    class Reply(BaseModel):
        text: str

    masking.mask("someone.else@example.com")  # another case's address, known to the process
    other = masking.mask("someone.else@example.com")
    sent = {}

    def fake(prompt):
        sent["prompt"] = prompt
        return json.dumps({"text": f"Ask {masking.mask(MAIL)} and {other} to retry"})

    monkeypatch.setattr(llm_mod, "_call_claude", fake)
    reply = llm_mod._from_provider("claude", "triage", {"text": REPORT}, Reply)
    assert MAIL not in sent["prompt"]
    assert reply.text == f"Ask {MAIL} and {other} to retry"


def test_the_title_drops_the_support_ticket_tag():
    assert db.short_title(REPORT) == f"{MAIL} is unable to login"
