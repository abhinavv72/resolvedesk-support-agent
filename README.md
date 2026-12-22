# ResolveDesk: AI customer support agent

ResolveDesk takes a client's issue report, asks the follow-up questions, looks for evidence in code, runbooks and
product data, gives a diagnosis with a confidence level, and drafts a reply that is safe to send. A support team
member (CSM) stays in control: the agent suggests, a person decides.

It runs locally with **no API key and no external services**. All data in this repository is made up.

![Case screen](docs/screenshots/case.png)

## What it does

| Feature | Details |
|---|---|
| Intake | Phone, email, portal chat, support tickets and a webhook |
| Follow-up questions | Asks for what is missing before it investigates |
| Investigation | Searches a code repository, runbooks and earlier cases, and cites what it found |
| Database checks | Read-only checks: does the client's own data show the reported problem? |
| Diagnosis | Likely cause, confidence level and recommended next action |
| Client replies | Drafted for the CSM, with links, ticket ids and code paths blocked |
| Priority queue | Ranks open tickets with fixed rules and shows why |
| Fix loop | Writes a test, patches, re-tests and, after approval, opens a **draft** GitLab merge request. It never merges |
| Privacy | Masks emails, phone numbers, IDs and names before text goes to a model |

### Priority queue

![Priority queue](docs/screenshots/queue.png)

### Case list

![Case list](docs/screenshots/runs.png)

## How it works

```
report -> triage -> questions -> investigate -> diagnose -> report and draft reply
                                      |
                        code, runbooks, past cases, database
```

- **Backend:** Python, FastAPI, SQLite state machine
- **Frontend:** Angular 21
- **Models:** built-in rules engine, Claude (through the Claude Code CLI), Google Gemini or OpenAI

## Quick start

You need Python 3.12 or newer (tested on 3.14) and Node.js 20.19 or newer.

**1. Start the API**

```bash
cd service
pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app:app --port 8000
```

**2. Start the web app** (in a second terminal)

```bash
cd frontend
npm ci
npm start
```

Open http://localhost:4200. Switch between **CSM** and **Client** with the demo user menu.

The sample database is created on first use in `service/data/`. Delete that folder to start again.

## Choosing a model

Set `LLM_PROVIDER` in `service/.env`.

| Value | What answers | Needs |
|---|---|---|
| `local` | Built-in rules engine | Nothing |
| `auto` (default) | The first available: Claude CLI, Gemini key, OpenAI key, otherwise the rules engine | Nothing |
| `claude` | Claude Code CLI | Claude Code installed and signed in (no API key) |
| `gemini` | Google Gemini | `GEMINI_API_KEY`, `LLM_MODEL` |
| `openai` | OpenAI | `OPENAI_API_KEY`, `LLM_MODEL` |

For Gemini or OpenAI, also run `pip install -r requirements-llm.txt`.

`auto` uses your Claude Code sign-in if the CLI is installed. To stop that, set `LLM_CLAUDE_CLI=false`.
To cap requests to a paid provider, set `LLM_DAILY_LIMIT`.

## Signing in with API keys

The demo user menu is for local use only. To require keys instead, set these in `service/.env`:

```
AUTH_MODE=apikey
CSM_API_KEY=<at least 16 characters>
CLIENT_API_KEY=<at least 16 characters>
```

Make a key:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Send it with each request:

```bash
curl -H "Authorization: Bearer $CSM_API_KEY" http://localhost:8000/me
```

In the web app, open **Product Support**, paste the CSM key and select **Connect**. The same session then works on Runs
and Queue.

## Using your own data

| Replace | With |
|---|---|
| `service/platform_db.py`, `service/sample_data.py` | Queries on your product's database |
| `service/platform_client.py` | Calls to your helpdesk |
| `service/modules.py` | Your product's module names and code paths |
| `docs/runbooks/` | Your support runbooks |
| `CODE_REPO_PATH` in `.env` | The repository the agent should read |

## API

Some of the main routes. With the service running, the full list is at http://localhost:8000/docs.

| Route | Purpose |
|---|---|
| `POST /cases` | Open a case |
| `GET /cases/{id}` | Case with diagnosis and evidence |
| `POST /cases/{id}/answers` | Answer the follow-up questions |
| `GET /cases/{id}/events` | Live updates (server-sent events) |
| `GET /ticket-queue` | Ranked tickets |
| `POST /inbound/email` | Turn an email into a case |
| `POST /cases/{id}/fix/propose` | Start the fix loop |

## Tests

```bash
cd service
python -m pytest
```

A few login-check and "my cases" tests currently fail. The full run takes several minutes.

## Project layout

```
service/        FastAPI agent service
  prompts/      model prompts
  tools/        read-only evidence tools
  fix/          fix loop
  tests/        test suite
frontend/       Angular web app
docs/           sample runbooks and screenshots
contracts/      example case and handoff JSON
mocks/          sample screen data
```

## Limitations

- The database, helpdesk and companies are sample stand-ins, not a live product.
- With the rules engine only, diagnoses are often low confidence.
- The demo sign-in is not secure. Use API keys and HTTPS before exposing the service.
