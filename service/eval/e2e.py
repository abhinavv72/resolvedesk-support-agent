"""End-to-end check of a RUNNING agent service, through every way a case can come in.

    python eval/e2e.py http://localhost:8021 [secret]

Needs the service in demo auth with LLM_PROVIDER=auto (or a real key), AUTOPILOT=true, INBOUND_EMAIL_SECRET and
WEBHOOK_SECRET set to `secret` (default "demo-secret"), EMAIL_ORG_DOMAINS with northwind.example=9001 and
harbor.example=9002, and DEMO_CSM_ORG_IDS covering 9001 and 9002. See service/.env.example.

It prints one line per check and exits 1 if any check fails. All data is made up.
"""
from __future__ import annotations

import sys
import time

import httpx

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8021"
SECRET = sys.argv[2] if len(sys.argv) > 2 else "demo-secret"
CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}
HOOK = {"X-Webhook-Secret": SECRET}
TERMINAL = ("done", "failed", "change_request", "cancelled")
results: list[tuple[bool, str]] = []
http = httpx.Client(base_url=BASE, timeout=60)


def check(ok: bool, what: str) -> bool:
    results.append((bool(ok), what))
    print(("PASS " if ok else "FAIL ") + what)
    return bool(ok)


def case(cid: str, who=CSM) -> dict:
    return http.get(f"/cases/{cid}", headers=who).json()


def wait(cid: str, stages, timeout=90) -> dict:
    end = time.time() + timeout
    c = case(cid)
    while time.time() < end and c["stage"] not in stages:
        time.sleep(0.5)
        c = case(cid)
    return c


def email(sender: str, subject: str, text: str) -> dict:
    r = http.post("/inbound/email", json={"from": sender, "subject": subject, "text": text}, headers=HOOK)
    r.raise_for_status()
    return r.json()


def answer_by_email(cid: str, sender: str) -> dict:
    c = case(cid)
    open_qs = [q for q in c["questions"] if q["sentToClient"] and not q["answer"]]
    body = "\n".join(f"{i}. {a}" for i, a in enumerate(
        ["Action AT-2041, and every export since the update on Monday.", "All users in our site, every time."][
            :len(open_qs)], 1))
    return email(sender, f"Re: [{cid}] A few questions about your report", body + "\n\nOn Mon, Support wrote:\n> 1.")


def flow_email_two_orgs() -> None:
    print("\n# 1. Email in, questions by email, reply resumes, then the same issue from another organisation")
    text = ("Hi team,\n\nSince Monday, when we export the Task Tracker to Excel the file is blank. "
            "It shows the headers but no rows.\n\nThanks")
    first = email("Priya Rao <priya@northwind.example>", "Task tracker export is blank", text)
    check(first["action"] == "created", f"email created case {first['caseId']} with no CSM step")
    c = wait(first["caseId"], ("needs_input",) + TERMINAL)
    check(c["issue"]["module"] == "Task Tracker", f"triage read it as {c['issue']['module']} / {c['issue']['issueType']}")
    if c["stage"] == "needs_input":
        out = http.get(f"/cases/{first['caseId']}/outbox", headers=CSM).json()
        check(out and out[0]["kind"] == "questions", f"{len(c['questions'])} question(s) emailed ({out[0]['status']})")
        r = answer_by_email(first["caseId"], "priya@northwind.example")
        check(r["action"] == "answered", "the client's email reply answered the questions")
        c = wait(first["caseId"], ("needs_input",) + TERMINAL)
        if c["stage"] == "needs_input":  # a second round, at most
            answer_by_email(first["caseId"], "priya@northwind.example")
    c = wait(first["caseId"], TERMINAL)
    check(c["stage"] == "done", f"case 1 done: {c['diagnosis']['outcome']} ({c['diagnosis']['confidence']})")
    code = [e for e in c["evidence"] if e["kind"] == "code" and e["outcome"] == "found"]
    check(code and "TaskTrackers" in code[0]["ref"], f"real code evidence: {code[0]['ref'][:70] if code else 'none'}")
    check(bool(c["diagnosis"].get("proposedSolution")), "proposed solution written")
    check(any(m["author"] == "copilot" for m in c["messages"]), "client reply drafted by the autopilot")

    second = email("Arun <arun@harbor.example>", "Excel export from task tracker empty",
                   "Our Task Tracker Excel export is empty since this week. Every time, all users.")
    c2 = wait(second["caseId"], ("needs_input",) + TERMINAL)
    for _ in range(2):
        if c2["stage"] == "needs_input":
            answer_by_email(second["caseId"], "arun@harbor.example")
            c2 = wait(second["caseId"], ("needs_input",) + TERMINAL)
    c2 = wait(second["caseId"], TERMINAL)
    rel = (c2.get("diagnosis") or {}).get("relatedCases") or {}
    check(c2["orgId"] == 9002 and rel.get("otherOrgIds") == [9001],
          f"org 9002's case links org 9001's case {rel.get('caseIds')}")
    listed = {r["caseId"]: r for r in http.get("/cases", headers=CSM).json()}
    check(listed[second["caseId"]]["relatedOrgs"] == 1, "case list flags 'seen in 1 other org'")
    check("9001" not in c2["report"]["clientMd"], "client report does not mention the other organisation")

    sent = http.post(f"/cases/{second['caseId']}/send-update", json={}, headers=CSM).json()
    check(sent["email"]["kind"] == "client_update", f"one-click client update: email {sent['email']['status']}")


def flow_phone_case_a() -> None:
    print("\n# 2. Phone summary, CSM on behalf of the client (demo case A)")
    r = http.post("/cases", headers=CSM, json={"orgId": 9001, "reporter": "Site admin", "channel": "phone",
                                               "onBehalfOf": True, "demoCase": "A",
                                               "text": "Client called. Their approver stopped getting Work Order reminders. Not sure since when."})
    cid = r.json()["caseId"]
    c = wait(cid, ("needs_input",) + TERMINAL)
    check(c["stage"] == "needs_input" and len(c["questions"]) == 2, "two questions for the CSM to ask on the phone")
    http.post(f"/cases/{cid}/answers", headers=CSM, json={"answers": [
        {"questionId": q["id"], "answer": q["suggestedAnswer"]} for q in c["questions"]], "continueWithout": False})
    c = wait(cid, ("needs_input",) + TERMINAL)
    if c["stage"] == "needs_input":
        http.post(f"/cases/{cid}/answers", headers=CSM, json={"answers": [], "continueWithout": True})
        c = wait(cid, TERMINAL)
    check(c["stage"] == "done", f"case A done: {c['diagnosis']['outcome']} ({c['diagnosis']['confidence']})")


def flow_email_case_b_and_c() -> None:
    print("\n# 3. Pasted email (demo case B) and the fixable bug (demo case C, autopilot fix loop)")
    b = http.post("/cases", headers=CSM, json={"orgId": 9001, "reporter": "Ops lead", "channel": "email",
                                               "demoCase": "B", "text": "Subject: Same reminder many times\n\nSince yesterday our approvers get the same 'still awaiting your action' push two or three times every interval for one order. The order was re-requested once."}).json()["caseId"]
    cb = wait(b, TERMINAL)
    check(cb["stage"] == "done" and not cb["questions"], f"case B: no questions, {cb['diagnosis']['outcome']}")
    cc = http.post("/cases", headers=CSM, json={"orgId": 9001, "reporter": "Site admin", "channel": "phone",
                                                "demoCase": "C", "onBehalfOf": True, "text": "Work Order repeat reminders: the rule says repeat 3 times every 30 minutes, but approvers only get 2 repeat reminders after the first one. Order WP-3001, since 1 Dec, every time."}).json()["caseId"]
    c = wait(cc, ("needs_input",) + TERMINAL)
    if c["stage"] == "needs_input":
        http.post(f"/cases/{cc}/answers", headers=CSM, json={"answers": [], "continueWithout": True})
    end = time.time() + 120
    while time.time() < end and not case(cc).get("fixLoop"):
        time.sleep(1)
    fix = case(cc).get("fixLoop")
    check(bool(fix) and fix["status"] == "proposed" and fix["tests"]["baseline"]["status"] == "fail"
          and fix["tests"]["patched"]["status"] == "pass",
          "autopilot proposed a tested fix (baseline fails, patched passes)" if fix else "no fix proposed")
    if fix:
        http.post(f"/cases/{cc}/fix/approve", headers=CSM)
        time.sleep(3)
        last = [t["detail"] for t in case(cc)["timeline"] if t["stage"] == "fix"][-1]
        check("Draft MR" in last, f"after approval: {last[:90]}")


def flow_portal_and_webhook() -> None:
    print("\n# 4. Portal chat (flow A, mock Platform) and the Service Alert webhook (flow B)")
    cid = http.post("/cases", headers=CLIENT, json={"orgId": 9001, "reporter": "Client user", "channel": "portal",
                                                    "text": "The inspection checklist score is wrong for inspection 5521."}).json()["caseId"]
    c = wait(cid, ("needs_input", "awaiting_confirmation") + TERMINAL)
    if c["stage"] == "needs_input":
        view = case(cid, CLIENT)
        check(any(m["author"] == "client_bot" for m in view["messages"]), "questions appeared in the client chat by themselves")
    for _ in range(2):
        if c["stage"] != "needs_input":
            break
        for _q in [q for q in c["questions"] if not q["answer"]]:
            http.post(f"/cases/{cid}/client-messages", headers=CLIENT, json={"text": "Inspection 5521, every time since the update."})
        c = wait(cid, ("needs_input", "awaiting_confirmation") + TERMINAL)
    if c["stage"] == "awaiting_confirmation":
        r = http.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
        check(r.status_code == 200, f"client confirmed: Service Alert ticket {r.json().get('ticketId', r.text[:60])}")
        c = wait(cid, TERMINAL)
    check(c["stage"] == "done" and c["issue"]["module"] == "Inspection", f"portal case done: {c['issue']['module']}")
    hook = http.post("/webhooks/service-alert", headers=HOOK, json={"ticketId": "SA-E2E-1", "orgId": 9001,
                     "title": "Alert page blank", "description": "The service alert detail page is blank after opening alert SA-E2E-1.",
                     "reporter": "Site admin"})
    check(hook.status_code in (200, 201, 202), f"Service Alert webhook accepted ({hook.status_code})")


def flow_change_request() -> None:
    print("\n# 5. Change request side exit")
    cid = email("Priya Rao <priya@northwind.example>", "New column request",
                "Can you add a new column for contractor company in the Stock issuance report?")["caseId"]
    c = wait(cid, TERMINAL)
    check(c["stage"] == "change_request" and c["changeRequest"]["criteria"], "change request with acceptance criteria")


def main() -> int:
    status = http.get("/agent/status", headers=CSM).json()
    print(f"agent: brain={status['engine']} code={status['codeSearch']} autopilot={status['autopilot']['enabled']}")
    for flow in (flow_email_two_orgs, flow_phone_case_a, flow_email_case_b_and_c, flow_portal_and_webhook,
                 flow_change_request):
        try:
            flow()
        except Exception as exc:  # noqa: BLE001
            check(False, f"{flow.__name__} crashed: {type(exc).__name__}: {exc}")
    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
