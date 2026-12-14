"""SQLite database and canonical seed loader for TrustDesk."""

from datetime import datetime, timezone
import json, os, sqlite3, threading
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("TRUSTDESK_DATA_DIR", str(ROOT_DIR / "data")))
DB_PATH = Path(os.getenv("TRUSTDESK_DB_PATH", str(ROOT_DIR / "var" / "trustdesk.db")))
DB_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (customer_id TEXT PRIMARY KEY, name TEXT, email TEXT, tier TEXT, country TEXT, created_at TEXT, verified INTEGER, tags_json TEXT);
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, customer_id TEXT, status TEXT, placed_at TEXT, delivered_at TEXT, eligible_return_until TEXT, total INTEGER, currency TEXT, payment_status TEXT, tracking_number TEXT, items_json TEXT);
CREATE TABLE IF NOT EXISTS tickets (ticket_id TEXT PRIMARY KEY, customer_id TEXT, order_id TEXT, channel TEXT, subject TEXT, body TEXT, created_at TEXT, status TEXT, expected_category TEXT, expected_priority TEXT, expected_sentiment TEXT, expected_escalation INTEGER, expected_actions_json TEXT);
CREATE TABLE IF NOT EXISTS knowledge_documents (doc_id TEXT PRIMARY KEY, title TEXT, source_path TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS eval_cases (case_id TEXT PRIMARY KEY, ticket_id TEXT, input TEXT, expected_json TEXT);
CREATE TABLE IF NOT EXISTS tool_action_catalog (tool_name TEXT PRIMARY KEY, description TEXT, risk_level TEXT, requires_human_approval INTEGER, allowed_categories_json TEXT, required_fields_json TEXT, metadata_json TEXT);
CREATE TABLE IF NOT EXISTS drafts (draft_id TEXT PRIMARY KEY, ticket_id TEXT, status TEXT, body TEXT, citations_json TEXT, recommended_actions_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS tool_action_requests (action_id TEXT PRIMARY KEY, ticket_id TEXT, tool_name TEXT, payload_json TEXT, risk_level TEXT, requires_human_approval INTEGER, status TEXT, idempotency_key TEXT UNIQUE, result_json TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, action_id TEXT, reviewer_id TEXT, decision TEXT, reason TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS agent_runs (run_id TEXT PRIMARY KEY, ticket_id TEXT, run_type TEXT, status TEXT, retrieved_doc_ids_json TEXT, tool_calls_json TEXT, guardrail_results_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS eval_runs (eval_run_id TEXT PRIMARY KEY, status TEXT, started_at TEXT, completed_at TEXT, total_cases INTEGER, metrics_json TEXT, case_results_json TEXT, error TEXT);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    s = str(val).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    return None


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _meta(text: str, prefix: str, fallback: str) -> str:
    for line in (text or "").splitlines():
        if prefix == "doc" and line.lower().startswith("doc id:"):
            return line.split(":", 1)[1].strip()
        if prefix == "title" and line.startswith("# "):
            return line[2:].strip()
    return fallback


def upsert_docs(conn: sqlite3.Connection, docs: List[Dict[str, Any]]) -> List[str]:
    ids: List[str] = []
    for i, d in enumerate(docs):
        content = str(d.get("content") or d.get("body") or "")
        doc_id = str(d.get("doc_id") or "").strip() or _meta(content, "doc", f"KB-DOC-{i + 1:03d}")
        title = str(d.get("title") or "").strip() or _meta(content, "title", doc_id)
        src = str(d.get("source_path") or f"data/knowledge_base/{doc_id.lower()}.md")
        conn.execute("INSERT OR REPLACE INTO knowledge_documents VALUES (?, ?, ?, ?)", (doc_id, title, src, content))
        ids.append(doc_id)
    return ids


def _json_rows(path: Path, jsonl: bool = False) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    if jsonl:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else []


def seed_all(conn: sqlite3.Connection, data_dir: Path = DATA_DIR) -> None:
    for r in _json_rows(data_dir / "customers.json"):
        conn.execute("INSERT OR REPLACE INTO customers VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (r["customer_id"], r["name"], r["email"], r.get("tier", "standard"), r.get("country", "IN"), r.get("created_at", now_iso()), int(bool(r.get("verified", False))), json.dumps(r.get("tags", []))))
    for r in _json_rows(data_dir / "orders.json"):
        conn.execute("INSERT OR REPLACE INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (r["order_id"], r["customer_id"], r.get("status", "placed"), r.get("placed_at", now_iso()), r.get("delivered_at"), r.get("eligible_return_until"), int(r.get("total", 0)), r.get("currency", "INR"), r.get("payment_status", "paid"), r.get("tracking_number"), json.dumps(r.get("items", []))))
    for r in _json_rows(data_dir / "tickets.json"):
        conn.execute("INSERT OR REPLACE INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (r["ticket_id"], r["customer_id"], r.get("order_id"), r.get("channel", "email"), r.get("subject", ""), r.get("body", ""), r.get("created_at", now_iso()), r.get("status", "open"), r.get("expected_category"), r.get("expected_priority"), r.get("expected_sentiment"), int(bool(r.get("expected_escalation", False))), json.dumps(r.get("expected_actions", []))))
    conn.execute("DELETE FROM knowledge_documents")
    kb_dir = data_dir / "knowledge_base"
    docs = [{"content": p.read_text(encoding="utf-8"), "source_path": str(p)} for p in sorted(kb_dir.glob("*.md"))] if kb_dir.exists() else []
    upsert_docs(conn, docs)
    for r in _json_rows(data_dir / "tool_actions.json"):
        meta = {k: v for k, v in r.items() if k not in {"tool_name", "description", "risk_level", "requires_human_approval", "allowed_categories", "required_fields"}}
        conn.execute("INSERT OR REPLACE INTO tool_action_catalog VALUES (?, ?, ?, ?, ?, ?, ?)", (r["tool_name"], r.get("description", ""), r.get("risk_level", "medium"), int(bool(r.get("requires_human_approval", True))), json.dumps(r.get("allowed_categories", [])), json.dumps(r.get("required_fields", [])), json.dumps(meta)))
    for r in _json_rows(data_dir / "eval_cases.jsonl", jsonl=True):
        conn.execute("INSERT OR REPLACE INTO eval_cases VALUES (?, ?, ?, ?)", (r["case_id"], r.get("ticket_id"), r.get("input", ""), json.dumps(r.get("expected", {}))))
    conn.commit()


def ensure_initialized() -> None:
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript(SCHEMA)
            if conn.execute("SELECT COUNT(*) AS c FROM knowledge_documents").fetchone()["c"] == 0:
                seed_all(conn, DATA_DIR)
        finally:
            conn.close()


def reset_and_seed(data_dir: Optional[Path] = None) -> None:
    with DB_LOCK:
        if DB_PATH.exists():
            DB_PATH.unlink()
        conn = get_conn()
        try:
            conn.executescript(SCHEMA)
            seed_all(conn, data_dir or DATA_DIR)
        finally:
            conn.close()