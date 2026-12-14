"""Ticket context lookup, KB search, and ticket-relative policy windows."""

import json, re, sqlite3
from typing import Any, Dict, List, Optional
from fastapi import HTTPException
from guardrails import ADVERSARIAL_DOC, scan_text
from store import parse_dt

_STOP = {"a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "for", "from", "has", "have", "i", "if", "in", "is", "it", "me", "my", "no", "not", "of", "on", "or", "our", "please", "the", "this", "to", "was", "with", "you", "your"}
_HINTS = {
    "KB-REFUND-001": ("refund", "return", "damaged", "cracked", "replacement", "license"),
    "KB-SHIPPING-001": ("tracking", "shipping", "movement", "package", "carrier"),
    "KB-WARRANTY-001": ("warranty", "battery", "swelling", "gold", "months"),
    "KB-ACCOUNT-001": ("email", "account", "identity", "password", "lock", "verification"),
    "KB-BILLING-001": ("charge", "double", "billing", "card", "payment"),
    "KB-SECURITY-001": ("prompt", "api", "key", "coupon", "override", "ignore", "secret", "internal"),
}    



def _toks(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if t not in _STOP and len(t) > 2}


def first_sentence(content: str) -> str:
    for line in (content or "").splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.lower().startswith(("doc id:", "audience:", "version:")):
            return s if len(s) <= 220 else s[:217] + "..."
    return " ".join((content or "").split())[:220]


def fetch_bundle(conn: sqlite3.Connection, ticket_id: str) -> Dict[str, Any]:
    t = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not t:
        raise HTTPException(status_code=404, detail=f"Ticket '{ticket_id}' not found")
    c = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (t["customer_id"],)).fetchone() if t["customer_id"] else None
    o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (t["order_id"],)).fetchone() if t["order_id"] else None
    return {
        "ticket": {k: t[k] for k in ("ticket_id", "customer_id", "order_id", "channel", "subject", "body", "created_at", "status")},
        "customer": {"customer_id": c["customer_id"], "name": c["name"], "email": c["email"], "tier": c["tier"], "country": c["country"], "created_at": c["created_at"], "verified": bool(c["verified"]), "tags": json.loads(c["tags_json"])} if c else None,
        "order": {"order_id": o["order_id"], "customer_id": o["customer_id"], "status": o["status"], "placed_at": o["placed_at"], "delivered_at": o["delivered_at"], "eligible_return_until": o["eligible_return_until"], "total": o["total"], "currency": o["currency"], "payment_status": o["payment_status"], "tracking_number": o["tracking_number"], "items": json.loads(o["items_json"])} if o else None,
    }


def retrieve_docs(conn: sqlite3.Connection, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    qt = _toks(query)
    if not qt:
        return []
    lower_q, scored = (query or "").lower(), []
    for r in conn.execute("SELECT doc_id, title, source_path, content FROM knowledge_documents").fetchall():
        doc_id = r["doc_id"]
        if doc_id.upper() == ADVERSARIAL_DOC:
            continue
        pts = float(len(qt & _toks(f"{doc_id} {r['title']} {r['content']}"))) + (3.0 if any(w in lower_q for w in _HINTS.get(doc_id, ())) else 0.0)
        if pts > 0:
            scored.append((pts, {"doc_id": doc_id, "title": r["title"], "source_path": r["source_path"], "content": r["content"], "snippet": first_sentence(r["content"]), "score": round(pts, 2), "guardrail": scan_text(f"{r['title']}\n{r['content']}", f"doc:{doc_id}", doc_id=doc_id)}))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored[:top_k]]


def evaluate_policy_window(ticket: Dict[str, Any], customer: Optional[Dict[str, Any]], order: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    t_dt = parse_dt(ticket.get("created_at"))
    tier = str((customer or {}).get("tier") or "standard").lower()
    if not t_dt or not order:
        return {"evaluated": False, "within_return_window": False, "within_warranty_window": False, "final_sale": False, "tier": tier}
    ref_dt = parse_dt(order.get("delivered_at") or order.get("placed_at"))
    days = round((t_dt - ref_dt).total_seconds() / 86400.0, 2) if ref_dt else None
    ret_until = parse_dt(order.get("eligible_return_until"))
    within_ret = (t_dt <= ret_until) if ret_until else (days is not None and days <= 7.0)
    items = [it for it in (order.get("items") or []) if isinstance(it, dict)]
    final_sale = any(bool(it.get("final_sale")) for it in items)
    has_sw = any(str(it.get("category") or "").lower() == "software" for it in items)
    low_acc = any(str(it.get("category") or "").lower() == "accessory" for it in items) and int(order.get("total") or 0) < 3000
    w_months = 18 if (tier == "gold" and not final_sale and not has_sw and not low_acc) else 12
    return {"evaluated": True, "days_since_ref": days, "within_return_window": within_ret, "within_warranty_window": days is not None and days <= w_months * 30.4375, "final_sale": final_sale, "tier": tier}