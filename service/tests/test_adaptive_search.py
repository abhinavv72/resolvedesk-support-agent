import investigate as inv


def test_only_found_evidence_reorders_planned_searches(monkeypatch):
    plan = [inv.PlannedQuery(tool="code", query=name)
            for name in ("First", "Second", "Third", "Fourth")]
    plan.append(inv.PlannedQuery(tool="runbook", query="guide"))
    monkeypatch.setattr(inv, "plan_queries", lambda *_: (plan, "builtin"))
    monkeypatch.setattr(inv, "_run_runbook", lambda *_: [
        inv._item("runbook", "found", "guide", "Third Unplanned FirstSuffix"),
        inv._item("runbook", "empty", "empty", "Second Second"),
    ])
    monkeypatch.setattr(inv, "recheck", lambda _: True)
    calls = []

    def search(query, budget):
        calls.append(query.query)
        return [inv._item("code", "found", query.query, "Fourth" if query.query == "Third" else "")]

    monkeypatch.setattr(inv, "_run_code", search)
    inv.investigate({"module": "Work Order"})
    assert calls == ["Third", "Fourth", "First", "Second"]


def test_empty_async_search_retries_once_in_same_scope(monkeypatch):
    q = inv.PlannedQuery(tool="code", query="FindReminderAsync", paths=["src"])
    monkeypatch.setattr(inv, "plan_queries", lambda *_: ([q], "builtin"))
    calls, activity = [], []

    def search(query, budget):
        calls.append((query.query, query.paths))
        return [inv._item("code", "empty", query.query)]

    monkeypatch.setattr(inv, "_run_code", search)
    results = inv.investigate({"module": "Work Order"}, progress=activity.append)
    assert calls == [("FindReminderAsync", ["src"]), ("FindReminder", ["src"])]
    assert len(results) == 2
    assert activity == ["Selecting evidence sources", "Using built-in search rules",
                        "Searching source code", "Trying a shorter code identifier"]
