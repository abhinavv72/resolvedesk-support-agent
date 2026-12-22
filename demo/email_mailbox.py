"""Loopback-only synthetic mailbox for the Product Support demo; no external delivery."""
import argparse
import html
import os
import secrets
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path

from routing_scorecard import print_scorecard, score_cases, seed_cases

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = (
    (9001, "site.admin@cedar-demo.example", "Unable to log in after resetting my password",
     "I reset my password this morning. The portal sends me back to the sign-in screen. A colleague can log in."),
    (9001, "order.issuer@cedar-demo.example", "Work Order reminders stop after the first notification",
     "Our team sees the first notification for a confined space order, but there are no repeat reminders when approval is pending."),
    (9001, "safety.lead@cedar-demo.example", "Photo will not attach to an observation",
     "I can enter the observation in the mobile app, but the photo attachment spins and the form will not submit."),
    (9002, "supervisor@harbor-demo.example", "CR request shows the wrong Pending with status",
     "After I approved a change request, the next reviewer received it. The portal still shows my name in Pending with."),
    (9002, "auditor@harbor-demo.example", "PDF report download returns a blank page",
     "The incident report opens in the portal, but clicking Download PDF opens a blank page instead."),
    (9002, "coordinator@harbor-demo.example", "Two reminders for the same Work Order",
     "The approver gets two notifications at each reminder interval for one order. Another order only sends one."),
)


def build(org, scratch):
    # This process never loads an existing .env, database, provider key or real SMTP settings.
    prefixes = ("SMTP_", "EMAIL_", "PLATFORM_", "FIX_", "TRACKER_", "AUTOPILOT", "CODE_", "INBOUND_EMAIL_",
                "GITLAB_", "SUPPORT_", "OPENAI_", "AZURE_", "GEMINI_", "LLM_", "LOGSTORE_", "PLATFORM_DB_",
                "KNOWLEDGE_", "PORTAL_REPO_", "WEBHOOK_", "CLIENT_BOT_", "ANTHROPIC_")
    for key in list(os.environ):
        if key.startswith(prefixes):
            del os.environ[key]
    secret = secrets.token_urlsafe(32)
    demo_token = "demo-csm-" + secrets.token_urlsafe(16)
    other_token = "demo-other-" + secrets.token_urlsafe(16)
    other_org = 9002 if org == 9001 else 9001
    os.environ.update(
        SUPPORT_DB=str(scratch / "sandbox.db"), AUTH_MODE="platform", CSM_USER_IDS="101",
        PLATFORM_PRODUCT_SUPPORT_ORG_ID=str(org), PLATFORM_PRODUCT_SUPPORT_ORG_NAME=("Cedar Demo" if org == 9001 else "Harbor Demo"),
        EMAIL_ORG_DOMAINS="cedar-demo.example=9001,harbor-demo.example=9002",
        INBOUND_EMAIL_SECRET=secret, INBOUND_EMAIL_VERIFIED_RELAY="true", PLATFORM_MODE="mock",
        LLM_PROVIDER="local", AUTOPILOT="false", CLIENT_BOT_AUTO_SEND="false", SUPPORT_SLA_LOCAL_WORKER="false",
        PLATFORM_SUPPORT_SYNC="false", TRACKER_WRITE_ENABLED="false", LOGSTORE_ENABLED="false",
        TRACKER_ENABLED="false", CSM_FOLLOWUP_EMAIL_ENABLED="true", INVESTIGATE_STUB="true",
    )
    sys.path.insert(0, str(ROOT / "service"))
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
    import app as service
    import auth
    import db
    import mailer
    import product_support
    import httpx
    from fastapi import Header, HTTPException
    from fastapi.responses import FileResponse, HTMLResponse
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app = service.app
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def identity(request):
        token = auth.bearer_token(request)
        if token == demo_token:
            return auth.User(101, (org,))
        if token == other_token:
            return auth.User(101, (other_org,))
        raise HTTPException(401, "Use this local demo's CSM token")

    auth._platform_user = identity
    product_support.list_open_tickets = lambda scoped, limit, offset: {
        "orgId": scoped, "tickets": [], "total": 0, "limit": limit, "offset": offset,
    }

    def capture(to, subject, body, timeout=5):
        if not to.endswith(("@cedar-demo.example", "@harbor-demo.example")):
            raise mailer.MailerError("demo mail stays in the fictional mailbox")
        item = EmailMessage()
        item["From"], item["To"], item["Subject"] = "support@platform-demo.example", to, subject
        item.set_content(body)
        (scratch / f"out-{secrets.token_hex(6)}.eml").write_bytes(item.as_bytes())

    mailer.is_configured = lambda: True
    mailer.send_note = capture
    product_support.list_tickets = lambda scoped, limit, offset, *, scope: {
        **product_support.list_open_tickets(scoped, limit, offset), "scope": scope,
        "orgName": "Cedar Demo" if scoped == 9001 else "Harbor Demo",
    }
    static = ROOT / "frontend" / "dist" / "frontend" / "browser"

    @app.post("/demo-mailbox/deliver/{sample}")
    async def deliver(sample: int, x_demo_mailbox: str = Header(default="")):
        if not secrets.compare_digest(x_demo_mailbox, secret) or not 0 <= sample < len(SAMPLES):
            raise HTTPException(404)
        _, sender, subject, text = SAMPLES[sample]
        item = EmailMessage()
        item["From"], item["To"], item["Subject"] = sender, "support@platform-demo.example", subject
        item["Message-ID"] = f"<sample-{sample}@platform-demo.example>"
        item.set_content(text)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            result = await client.post("/inbound/email", content=item.as_bytes(), headers={
                "X-Webhook-Secret": secret, "Content-Type": "message/rfc822",
            })
        result.raise_for_status()
        return result.json()

    @app.get("/demo-mailbox", response_class=HTMLResponse)
    def mailbox_home():
        cards = "".join(
            f'<section><h2>{html.escape(subject)}</h2><p>{html.escape(sender)} ┬╖ Org {tenant}</p>'
            f'<p>{html.escape(text)}</p><button data-sample="{i}">Deliver to agent</button> <output></output></section>'
            for i, (tenant, sender, subject, text) in enumerate(SAMPLES)
        )
        copies = "".join(f"<pre>{html.escape(p.read_text(encoding='utf-8'))}</pre>"
                         for p in sorted(scratch.glob("out-*.eml")))
        return f"""<!doctype html><meta charset="utf-8"><title>Platform demo mailbox</title>
<style>body{{font:16px system-ui;margin:2rem auto;max-width:62rem;padding:0 1rem}}
section{{border:1px solid #ccc;border-radius:8px;padding:1rem;margin-top:1rem}}h2{{font-size:1.1rem}}
button{{padding:.45rem}}pre{{white-space:pre-wrap;background:#eee;padding:1rem}}</style>
<h1>Platform demo mailbox</h1><p>Fictional messages. No Gmail, Outlook or external mail delivery.</p>
<p><a id="portal" href="/product-support" target="_blank" rel="noopener">Open Angular Product Support</a>.
The CSM can see org {org} only. Other-org deliveries stay outside this CSM queue.</p>
<p>Local-only CSM token for the Angular connection field: <code>{demo_token}</code></p>
{cards}<h2>Captured outbound mail</h2>{copies or '<p>No CSM-approved messages yet. Refresh after approving a follow-up.</p>'}
<script>
document.getElementById('portal').href += '?api=' + encodeURIComponent(location.origin) + '&productApi=' + encodeURIComponent(location.origin);
for (const button of document.querySelectorAll('button[data-sample]')) {{
 button.addEventListener('click', async () => {{
  button.disabled = true;
  const out = button.nextElementSibling;
  try {{
   const r = await fetch('/demo-mailbox/deliver/' + button.dataset.sample, {{
      method: 'POST', headers: {{'X-Demo-Mailbox': '{secret}'}}
   }});
   if (!r.ok) throw Error();
   const data = await r.json();
   out.textContent = data.action + ': ' + data.caseId;
  }} catch {{out.textContent = 'Delivery failed. Check the local agent.';}}
  finally {{button.disabled = false;}}
 }});
}}
</script>"""

    @app.get("/{path:path}")
    def assets(path: str):
        file = (static / path).resolve()
        if file.is_relative_to(static.resolve()) and file.is_file():
            return FileResponse(file)
        if (static / "index.html").is_file():
            return FileResponse(static / "index.html")
        raise HTTPException(404, "Build Angular first, or use /demo-mailbox")

    return app, secret, demo_token, other_token, db, scratch


def check(bundle, org):
    from fastapi.testclient import TestClient
    app, secret, token, other, db, scratch = bundle
    with TestClient(app) as c:
        seen = {}
        sample_cases = {}
        for i, (tenant, _, _, _) in enumerate(SAMPLES):
            r = c.post(f"/demo-mailbox/deliver/{i}", headers={"X-Demo-Mailbox": secret})
            assert r.status_code == 200 and r.json()["action"] == "created", r.text
            cid = r.json()["caseId"]
            assert db.get_org_id(cid) == tenant
            seen[cid] = tenant
            sample_cases[i] = cid
        r = c.post("/demo-mailbox/deliver/0", headers={"X-Demo-Mailbox": secret})
        assert r.json()["action"] == "duplicate"
        assert c.post("/demo-mailbox/deliver/0").status_code == 404
        headers = {"Authorization": "Bearer " + token}
        rows = c.get("/product-support/intake", headers=headers).json()["cases"]
        assert {r["caseId"] for r in rows} == {cid for cid, tenant in seen.items() if tenant == org}
        assert c.get("/product-support/intake", headers={"Authorization": "Bearer " + other}).status_code == 403
        login_case = sample_cases[0] if org == 9001 else None
        reviewed_case = None
        for row in rows:
            if login_case and row['caseId'] != login_case:
                continue
            path = f"/product-support/intake/{row['caseId']}/follow-up"
            preview = c.get(path, headers=headers)
            if preview.status_code == 200:
                result = c.post(path, headers=headers, json={"reviewToken": preview.json()["reviewToken"]})
                assert result.json()["status"] == "sent", result.text
                reviewed_case = row["caseId"]
                break
        else:
            raise AssertionError("No rule-based clarification draft was ready")
        assert len(list(scratch.glob("out-*.eml"))) == 1
        path = f"/cases/{reviewed_case}/resolution"
        assert c.get(f"/resolution/summary?orgId={org}", headers=headers).json()["csmResolvedCases"] == 0
        assert c.post(path, headers=headers, json={"action": "start"}).status_code == 200
        assert c.post(path, headers=headers, json={"action": "complete_step", "stepId": "verify"}).status_code == 200
        assert c.post(path, headers=headers, json={"action": "resolve", "verified": True,
            "note": "Rehearsal: CSM recorded the fictional customer's successful retest."}).status_code == 200
        assert c.get(f"/resolution/summary?orgId={org}", headers=headers).json()["csmResolvedCases"] == 1
        assert c.post(path, headers=headers, json={"action": "still_exists"}).status_code == 200
        assert c.get(f"/resolution/summary?orgId={org}", headers=headers).json()["csmResolvedCases"] == 0
    if login_case:
        print("PASS: same login email case reviewed, captured, retested, verified 0 -> 1, and reopened -> 0")
    print("PASS: six emails, two tenant routes, duplicate delivery, wrong-org denied, one local outbound capture, verified resolution and reopen")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", type=int, choices=(9001, 9002), default=9001)
    parser.add_argument("--port", type=int, default=18763)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--seed", action="store_true", help="deliver all six messages before opening the mailbox")
    parser.add_argument("--scorecard", action="store_true", help="score five synthetic post-triage cases through the CSM case API")
    parser.add_argument("--showcase", action="store_true", help="seed the labelled scorecard cases for the Runs demo")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="platform-mailbox-demo-") as tmp:
        bundle = build(args.org, Path(tmp))
        if args.scorecard:
            from fastapi.testclient import TestClient
            with TestClient(bundle[0]) as client:
                headers = {"Authorization": "Bearer " + bundle[2]}
                rows = seed_cases(client, bundle[4], args.org, headers)
                report = score_cases(client, headers, rows)
            if not print_scorecard(report):
                raise SystemExit(1)
        elif args.check:
            check(bundle, args.org)
        else:
            if args.showcase:
                from fastapi.testclient import TestClient
                with TestClient(bundle[0]) as client:
                    headers = {"Authorization": "Bearer " + bundle[2]}
                    seed_cases(client, bundle[4], args.org, headers)
            if args.seed:
                from fastapi.testclient import TestClient
                with TestClient(bundle[0]) as client:
                    for i in range(len(SAMPLES)):
                        response = client.post(f"/demo-mailbox/deliver/{i}", headers={"X-Demo-Mailbox": bundle[1]})
                        response.raise_for_status()
            import uvicorn
            uvicorn.run(bundle[0], host="127.0.0.1", port=args.port)
