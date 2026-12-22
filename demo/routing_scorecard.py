"""Five synthetic post-triage fixtures, scored through the real case API."""

PAIR = "Duplicate recurring approval reminders reach each approver after re-request"
BUG = "Work Order approval ETA column disappears after the export runs twice"


def seed_cases(client, db, org, headers):
    """Use a disposable demo database only. This does not file external tickets."""
    rows = []

    def seed(label, expected, symptom, issue_type, outcome=None, stage="done", prompts=()):
        case_id = db.create_case(org, "Synthetic routing fixture", "phone", True, symptom)
        db.save_issue(case_id, {"module": "Work Order V2", "symptom": symptom, "issueType": issue_type,
            "expected": "The configured order workflow completes normally",
            "actual": symptom, "steps": ["Open the fictional order", "Repeat the reported action"]}, "[Fixture] " + label)
        if outcome:
            hypotheses = []
            if outcome == "likely_cause":
                db.save_evidence(case_id, [{"id": "e1", "kind": "code", "outcome": "found",
                    "ref": "fixture:approval-workflow", "claim": "Synthetic code evidence for the fixture."}])
                hypotheses = [{"statement": "Fixture records a product defect", "evidenceIds": ["e1"]}]
            db.save_diagnosis(case_id, {"outcome": outcome, "confidence": "high", "hypotheses": hypotheses,
                "rootCause": "", "nextAction": {"owner": "csm", "action": "Review this fictional case."}})
        if prompts:
            db.save_questions(case_id, [{"text": prompt} for prompt in prompts])
        if stage == "change_request":
            db.save_change_request(case_id, {"summary": symptom, "criteria": ["Confirm requested behaviour"],
                "openQuestions": ["Which export formats should include the new column?"]})
        db.set_stage(case_id, stage)
        if expected:
            rows.append((label, case_id, expected))
        return case_id

    seed("Setup issue", "verify_setup", "The repeat interval is switched off for approval reminders", "config", "config")
    seed("Product defect", "prepare_handoff", BUG, "bug", "likely_cause")
    original = seed("Existing developer case", None, PAIR, "bug", "likely_cause")
    client.post(f"/cases/{original}/resolution", headers=headers,
                json={"action": "escalate", "developerRef": "FIXTURE-001"}).raise_for_status()
    seed("Duplicate candidate", "review_duplicate", PAIR, "bug", "likely_cause")
    seed("Change request", "plan_change", "Add a UTC column to the order export", "change_request",
         "change_request", "change_request")
    seed("Vague report", "clarify", "The screen did not work", "bug", stage="needs_input",
         prompts=("Which screen were you on?", "What did you expect to see?"))
    return rows


def score_cases(client, headers, rows):
    result = []
    for label, case_id, expected in rows:
        response = client.get(f"/cases/{case_id}", headers=headers)
        view = response.json() if response.is_success else {}
        actual = (view.get("recommendedAction") or {}).get("route", f"unavailable ({response.status_code})")
        # Rules and change-request plans store follow-up prompts in different fields.
        questions = {q.get("text") for q in view.get("questions") or [] if q.get("text")}
        questions.update((view.get("changeRequest") or {}).get("openQuestions") or [])
        # A recommendation is not a real escalation or a ticket.
        unnecessary = actual == "prepare_handoff" and expected != "prepare_handoff"
        contrast_passed = True
        if expected == "prepare_handoff":
            detail = client.get(f"/cases/{case_id}/resolution", headers=headers)
            state = detail.json() if detail.is_success else {}
            contrast_passed = bool(state.get("developerDraft")) and state.get("status") == "open"
        result.append({"case": label, "caseId": case_id, "expected": expected, "actual": actual,
            "prompts": len(questions), "unnecessaryEscalation": unnecessary,
            "match": actual == expected and contrast_passed, "handoffCheck": contrast_passed})
    return result


def print_scorecard(rows):
    print("SYNTHETIC POST-TRIAGE ROUTING SCORECARD (not model or production accuracy)")
    print("| Case | Expected | Actual | Recorded prompts | Unnecessary handoff suggestion | Result |")
    print("| --- | --- | --- | ---: | --- | --- |")
    for row in rows:
        print(f"| {row['case']} | {row['expected']} | {row['actual']} | {row['prompts']} | "
              f"{'yes' if row['unnecessaryEscalation'] else 'no'} | {'PASS' if row['match'] else 'MISS'} |")
    if any(not row["handoffCheck"] for row in rows):
        print("MISS: the engineering contrast should show a developer draft and remain open.")
    matched = sum(row["match"] for row in rows)
    unnecessary = sum(row["unnecessaryEscalation"] for row in rows)
    print(f"{matched}/{len(rows)} matched; {unnecessary} unnecessary handoff suggestions; no external tickets created.")
    return matched == len(rows)
