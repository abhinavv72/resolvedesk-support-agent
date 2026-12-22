"""The client view keeps ordinary chat readable, and image uploads say honestly what was read."""
import attachments
import client_bot
import client_safe
import db
from test_api import CASE_A, CLIENT, CSM, create


def test_everyday_slashes_and_dates_stay_readable():
    for text in ("Which inspection or checklist/template fails, and for which site?",
                 "It fails for crane inspection and/or lifting", "Is it one user/role or everyone?",
                 "Since 12/12/2026", "Web.config value"):
        assert client_safe.display(text) == text


def test_only_the_internal_part_is_hidden():
    assert client_safe.display("See FieldDesk/Platform.Scheduler/Services/X.cs@abc#L9 now") \
        == "See [withheld] now"
    assert client_safe.display("Same as PRJB-7795, see https://x.y/z") == "Same as [withheld], see [withheld]"
    assert client_safe.display(r"log at C:\logs\app.txt") == "log at [withheld]"
    assert client_safe.display("open SchedulerService.cs") == "open [withheld]"
    assert not client_safe.is_client_safe("src/app/timer")
    assert client_safe.is_client_safe("checklist/template")


def test_client_view_shows_answers_with_slashes(client):
    cid = create(client, CASE_A)
    case = db.get_case(cid)
    db.save_questions(cid, [{"id": "q1", "round": 1, "text": "Is it one user/role or everyone?", "why": "w",
                             "suggestedAnswer": "s", "answer": None}])
    db.save_answers(cid, [{"questionId": "q1", "answer": "Only approvers and/or site leads"}])
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    answered = {q["answer"] for q in view["questions"]}
    assert "Only approvers and/or site leads" in answered
    assert "withheld" not in str(view["intake"]) and case["caseId"] == cid


def test_image_without_ocr_is_saved_and_the_bot_asks_for_the_text(client, monkeypatch):
    monkeypatch.setattr(attachments, "_ocr_lines", lambda path: None)
    cid = create(client, CASE_A)
    r = client.post(f"/cases/{cid}/attachments", files={"file": ("shot.png", b"\x89PNG fake", "image/png")},
                    headers=CLIENT)
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "image" and body["extractedText"] is None
    assert body["note"] == attachments.IMAGE_NO_OCR
    assert body["reply"]["text"] == client_bot.IMAGE_NOT_READ
    texts = [m["text"] for m in client.get(f"/cases/{cid}", headers=CLIENT).json()["messages"]]
    assert client_bot.IMAGE_NOT_READ in texts


def test_image_text_is_read_by_local_ocr(client, monkeypatch):
    monkeypatch.setattr(attachments, "_ocr_lines", lambda path: ["Error 500", "  ", "Order WP-12"])
    cid = create(client, CASE_A)
    r = client.post(f"/cases/{cid}/attachments", files={"file": ("shot.png", b"\x89PNG fake", "image/png")},
                    headers=CSM)
    body = r.json()
    assert body["extractedText"] == "Error 500\nOrder WP-12"
    assert body["reply"] is None
