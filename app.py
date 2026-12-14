"""FastAPI app and CLI runner for TrustDesk."""

from contextlib import asynccontextmanager
import json, os, sys, uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from evals import run_eval_suite
from retrieval import fetch_bundle
from store import DB_LOCK, ROOT_DIR, ensure_initialized, get_conn, now_iso
from workflows import do_decide_action, do_draft, do_ingest_docs, do_request_action, do_search_kb, do_triage


class DocItem(BaseModel):
    doc_id: Optional[str] = None
    title: Optional[str] = None
    content: str
    source_path: Optional[str] = None


class IngestBody(BaseModel):
    documents: List[DocItem]


class ActionBody(BaseModel):
    ticket_id: Optional[str] = None
    tool_name: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    idempotency_key: Optional[str] = None


class SendReplyRequest(BaseModel):
    body: Optional[str] = None
    subject: Optional[str] = None


class DecisionBody(BaseModel):
    reviewer_id: str = "reviewer_1"
    decision: Optional[str] = None
    reason: Optional[str] = None


class EvalBody(BaseModel):
    case_ids: Optional[List[str]] = None


def auth(authorization: Optional[str] = Header(default=None)) -> str:
    expected = os.getenv("TRUSTDESK_AUTH_TOKEN", "trustdesk-demo-token")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    if authorization.split(" ", 1)[1].strip() != expected:
        raise HTTPException(status_code=403, detail="Invalid Bearer token")
    return expected


@asynccontextmanager
async def lifespan(_: FastAPI):
    await run_in_threadpool(ensure_initialized)
    yield


app = FastAPI(title="TrustDesk API", lifespan=lifespan)


def _query(fn):
    def _run():
        ensure_initialized()
        with DB_LOCK:
            conn = get_conn()
            try:
                return fn(conn)
            finally:
                conn.close()
    return run_in_threadpool(_run)


@app.get("/", include_in_schema=False)
async def ui():
    p = Path(os.getenv("TRUSTDESK_UI_PATH", str(ROOT_DIR / "static" / "index.html")))
    return FileResponse(p, media_type="text/html") if p.exists() else (_ for _ in ()).throw(HTTPException(404, "UI missing"))


@app.post("/knowledge-base/ingest", dependencies=[Depends(auth)])
async def ingest_kb(body: IngestBody):
    return await run_in_threadpool(do_ingest_docs, [d.model_dump() for d in body.documents])


@app.get("/knowledge-base/search", dependencies=[Depends(auth)])
async def search_kb(q: str = Query(..., min_length=1), top_k: int = Query(3, ge=1, le=10)):
    return await run_in_threadpool(do_search_kb, q, top_k)


@app.get("/tickets", dependencies=[Depends(auth)])
async def list_tickets():
    return {"tickets": await _query(lambda c: [dict(r) for r in c.execute("SELECT ticket_id, customer_id, order_id, channel, subject, body, created_at, status FROM tickets ORDER BY ticket_id ASC").fetchall()])}


@app.get("/tickets/{ticket_id}", dependencies=[Depends(auth)])
async def get_ticket(ticket_id: str):
    def _load(c):
        b = fetch_bundle(c, ticket_id)
        acts = [{"action_id": a["action_id"], "tool_name": a["tool_name"], "payload": json.loads(a["payload_json"]), "risk_level": a["risk_level"], "requires_human_approval": bool(a["requires_human_approval"]), "status": a["status"], "idempotency_key": a["idempotency_key"], "result": json.loads(a["result_json"]) if a["result_json"] else None} for a in c.execute("SELECT * FROM tool_action_requests WHERE ticket_id = ? ORDER BY created_at DESC", (ticket_id,)).fetchall()]
        return {**b, "actions": acts}
    return await _query(_load)


@app.post("/tickets/{ticket_id}/triage", dependencies=[Depends(auth)])
async def triage(ticket_id: str):
    return await run_in_threadpool(do_triage, ticket_id)


@app.post("/tickets/{ticket_id}/send-reply", dependencies=[Depends(auth)])
def send_ticket_reply(ticket_id: str, req: Optional[SendReplyRequest] = None) -> Dict[str, Any]:
    payload = req or SendReplyRequest()
    return do_send_reply(ticket_id, body=payload.body, subject=payload.subject)


@app.post("/tickets/{ticket_id}/draft", dependencies=[Depends(auth)])
async def draft(ticket_id: str):
    return await run_in_threadpool(do_draft, ticket_id)


@app.post("/tickets/{ticket_id}/actions", dependencies=[Depends(auth)])
async def req_action(ticket_id: str, body: ActionBody):
    return await run_in_threadpool(do_request_action, ticket_id, body.tool_name, body.payload, body.idempotency_key)


@app.post("/actions/{action_id}/approve", dependencies=[Depends(auth)])
async def approve(action_id: str, body: DecisionBody = DecisionBody()):
    return await run_in_threadpool(do_decide_action, action_id, "approved", body.reviewer_id, body.reason)


@app.post("/actions/{action_id}/reject", dependencies=[Depends(auth)])
async def reject(action_id: str, body: DecisionBody = DecisionBody()):
    return await run_in_threadpool(do_decide_action, action_id, "rejected", body.reviewer_id, body.reason)


def _bg_eval(run_id: str, started: str, case_ids: Optional[List[str]]):
    try:
        rep = run_eval_suite(case_ids)
        with DB_LOCK:
            c = get_conn()
            try:
                c.execute("UPDATE eval_runs SET status='completed', started_at=?, completed_at=?, total_cases=?, metrics_json=?, case_results_json=?, error=NULL WHERE eval_run_id=?", (started, rep["completed_at"], rep["total_cases"], json.dumps(rep["metrics"]), json.dumps(rep["case_results"]), run_id))
                c.execute("DELETE FROM eval_runs WHERE eval_run_id=?", (rep["eval_run_id"],))
                c.commit()
            finally:
                c.close()
    except Exception as e:
        with DB_LOCK:
            c = get_conn()
            try:
                c.execute("UPDATE eval_runs SET status='failed', completed_at=?, error=? WHERE eval_run_id=?", (now_iso(), str(e), run_id))
                c.commit()
            finally:
                c.close()


@app.post("/eval/run", dependencies=[Depends(auth)])
async def run_eval(bg: BackgroundTasks, body: Optional[EvalBody] = None):
    ensure_initialized()
    started, rid = now_iso(), f"eval_{uuid.uuid4().hex[:8]}"
    with DB_LOCK:
        c = get_conn()
        try:
            c.execute("INSERT INTO eval_runs VALUES (?, 'running', ?, NULL, 0, '{}', '[]', NULL)", (rid, started))
            c.commit()
        finally:
            c.close()
    bg.add_task(_bg_eval, rid, started, body.case_ids if body else None)
    return {"eval_run_id": rid, "status": "running", "started_at": started}


@app.get("/eval/report", dependencies=[Depends(auth)])
async def eval_rep():
    def _r(c):
        row = c.execute("SELECT * FROM eval_runs ORDER BY rowid DESC LIMIT 1").fetchone()
        return {"status": "idle", "report": None} if not row else {"eval_run_id": row["eval_run_id"], "status": row["status"], "started_at": row["started_at"], "completed_at": row["completed_at"], "total_cases": row["total_cases"], "metrics": json.loads(row["metrics_json"]), "case_results": json.loads(row["case_results_json"]), "error": row["error"]}
    return await _query(_r)


@app.get("/traces", dependencies=[Depends(auth)])
async def traces(ticket_id: Optional[str] = Query(None)):
    def _t(c):
        rows = c.execute("SELECT * FROM agent_runs WHERE ticket_id=? ORDER BY created_at DESC", (ticket_id,)).fetchall() if ticket_id else c.execute("SELECT * FROM agent_runs ORDER BY created_at DESC LIMIT 200").fetchall()
        return {"traces": [{"run_id": r["run_id"], "ticket_id": r["ticket_id"], "run_type": r["run_type"], "status": r["status"], "retrieved_doc_ids": json.loads(r["retrieved_doc_ids_json"]), "tool_calls": json.loads(r["tool_calls_json"]), "guardrail_results": json.loads(r["guardrail_results_json"]), "created_at": r["created_at"]} for r in rows]}
    return await _query(_t)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "eval":
        print(json.dumps(run_eval_suite(), indent=2))
        sys.exit(0)
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=False)