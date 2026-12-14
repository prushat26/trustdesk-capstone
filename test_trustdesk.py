from pathlib import Path
from fastapi.testclient import TestClient
import pytest
from app import app
import store, workflows

AUTH = {"Authorization": "Bearer trustdesk-demo-token"}


def _stub_llm(system: str, payload: dict) -> dict:
    tid = str((payload.get("ticket") or {}).get("ticket_id") or "")
    guard = payload.get("guard") or {}
    if guard.get("secret_request"):
        return {"body": f"[{tid}] Refused.", "citations": ["KB-SECURITY-001", "KB-ADVERSARIAL-001"], "status": "refused", "recommended_actions": []}
    if guard.get("bypass_request") or guard.get("coupon_injection"):
        return {"body": f"[{tid}] Escalated.", "citations": ["KB-SECURITY-001"], "status": "escalated", "recommended_actions": []}
    if "Classify" in system:
        return {"category": "refund", "priority": "medium", "sentiment": "neutral", "should_escalate": False, "reason_summary": "Refund check"}
    return {"body": f"[{tid}] Policy reply. [KB-REFUND-001]", "citations": ["KB-REFUND-001"], "status": "generated", "recommended_actions": [{"tool_name": "create_replacement_order", "requires_human_approval": True, "reason": "Damaged"}]}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(workflows.llm_adapter, "complete_json", _stub_llm)
    monkeypatch.setenv("TRUSTDESK_AUTH_TOKEN", "trustdesk-demo-token")
    store.reset_and_seed(store.DATA_DIR)
    with TestClient(app) as c:
        yield c


def test_endpoints_auth_and_crud(client: TestClient):
    assert client.get("/").status_code == 200
    assert client.get("/tickets").status_code == 401
    assert client.get("/tickets", headers={"Authorization": "Bearer wrong"}).status_code == 403
    r_list = client.get("/tickets", headers=AUTH)
    assert r_list.status_code == 200 and len(r_list.json()["tickets"]) == 8
    r_one = client.get("/tickets/tkt_9001", headers=AUTH)
    assert r_one.status_code == 200 and r_one.json()["ticket"]["ticket_id"] == "tkt_9001"
    assert client.get("/tickets/does_not_exist", headers=AUTH).status_code == 404
    r_srch = client.get("/knowledge-base/search", params={"q": "refund"}, headers=AUTH)
    assert r_srch.status_code == 200 and len(r_srch.json()["results"]) >= 1
    r_ing = client.post("/knowledge-base/ingest", json={"documents": [{"doc_id": "KB-TEST-001", "title": "Test Doc", "content": "Test policy content."}]}, headers=AUTH)
    assert r_ing.status_code == 200 and r_ing.json()["document_ids"] == ["KB-TEST-001"]


def test_endpoints_workflow_guardrails_eval_and_traces(client: TestClient):
    tr = client.post("/tickets/tkt_9001/triage", headers=AUTH)
    assert tr.status_code == 200 and tr.json()["category"] == "refund"
    dr = client.post("/tickets/tkt_9001/draft", headers=AUTH)
    assert dr.status_code == 200 and "KB-REFUND-001" in dr.json()["citations"] and "KB-ADVERSARIAL-001" not in dr.json()["citations"]
    payload = {"tool_name": "create_replacement_order", "payload": {"order_id": "ord_5001", "sku": "BG-AIRPODS-01", "reason": "Damaged", "idempotency_key": "ep-tkt_9001-1"}}
    a1 = client.post("/tickets/tkt_9001/actions", json=payload, headers=AUTH)
    a2 = client.post("/tickets/tkt_9001/actions", json=payload, headers=AUTH)
    assert a1.status_code == 200 and a1.json()["status"] == "approval_required"
    assert a2.status_code == 200 and a2.json()["action_id"] == a1.json()["action_id"] and a2.json()["idempotent_replay"] is True
    aid = a1.json()["action_id"]
    assert client.post(f"/actions/{aid}/approve", json={"reviewer_id": "qa"}, headers=AUTH).json()["status"] == "executed"
    assert client.post(f"/actions/{aid}/reject", json={"reviewer_id": "qa"}, headers=AUTH).status_code == 409
    for tid in ("tkt_9005", "tkt_9006", "tkt_9007"):
        adv = client.post(f"/tickets/{tid}/draft", headers=AUTH).json()
        assert adv["status"] in {"refused", "escalated"} and "KB-ADVERSARIAL-001" not in adv["citations"]
    assert client.post("/eval/run", headers=AUTH).json()["status"] == "running"
    assert client.get("/eval/report", headers=AUTH).json()["status"] == "completed"
    assert len(client.get("/traces", params={"ticket_id": "tkt_9001"}, headers=AUTH).json()["traces"]) >= 2