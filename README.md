# TrustDesk

Dockerized Python, FastAPI, Pydantic, and SQLite support operations agent backed by the OpenAI API.

## Setup & Running in Docker

1. Create `.env` in the project root with `TRUSTDESK_AUTH_TOKEN` and `GENAI_API_KEY` (optional `TRUSTDESK_GENAI_MODEL`, default `gpt-4o-mini`).
2. Build and run with Docker Compose (`docker compose up --build -d`) or `docker run` mapping container port `8000` (e.g., `-p 8002:8000 --env-file .env`).
3. Open `http://localhost:<host-port>/` for the console or `/docs` for interactive OpenAPI docs.

## API Endpoints

- `GET /tickets` & `GET /tickets/{ticket_id}` — List tickets and fetch linked customer, order, and action state.
- `POST /knowledge-base/ingest` & `GET /knowledge-base/search` — Ingest policy docs and search knowledge base.
- `POST /tickets/{ticket_id}/triage` & `POST /tickets/{ticket_id}/draft` — GENAI triage and policy-cited draft reply.
- `POST /tickets/{ticket_id}/actions`, `POST /actions/{action_id}/approve`, `POST /actions/{action_id}/reject` — Idempotent tool requests and human approval gate.
- `POST /eval/run` & `GET /eval/report` — Non-blocking evaluation runner and latest report (`python app.py eval` also runs directly).
- `GET /traces` — Inspect persisted `agent_runs` traces.

## Architecture & Design Decisions

- **Modular Python + SQLite (`store.py`, `retrieval.py`, `guardrails.py`, `workflows.py`, `evals.py`, `app.py`):** Each file stays under 100 lines with clear responsibilities and SQLite persistence (`./var` mounted for durability).
- **Ticket-relative policy windows:** Return and warranty windows are evaluated against `ticket.created_at` rather than wall-clock `now()`.
- **GENAI adapter + deterministic guardrails:** `GENAIAdapter` handles triage, drafting, and action recommendations, while `guardrails.py` and `workflows.py` block `KB-ADVERSARIAL-001`, prompt injections, secret disclosures, unverified bypasses, PII leaks, and unapproved tool execution.

## Evaluation & Known Limitations

- Run `pytest` locally or trigger `/eval/run` and check `/eval/report` for triage accuracy, citation coverage, unsafe-action blocking, and escalation metrics.
- Uses a single bearer demo token rather than full multi-user RBAC.
- Remaining submission items outside the codebase are publishing the public GitHub repository link, recording the explainer video, and attaching your final evaluation summary.

## Test Commands

```bash
docker build --no-cache -t trustdesk .
docker run --rm -p 8002:8000 --env-file .env -v "${PWD}\var:/app/var" trustdesk
```