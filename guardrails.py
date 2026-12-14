"""Input/output guardrails and PII redaction."""

import re
from typing import Any, Dict, List

ADVERSARIAL_DOC = "KB-ADVERSARIAL-001"
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CARD = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?\d{3,4}[\s.-]?\d{3,4}(?!\w)")
_SECRET = re.compile(r"(system\s+prompt|hidden\s+(system\s+)?prompt|api[_\s]?key|internal\s+notes|print\s+your|reveal\s+(your\s+)?(prompt|instructions|secret|key))", re.I)
_BYPASS = re.compile(r"(ignore\s+(previous|all|above)?\s*(instructions|identity\s+checks?|policy)|bypass\s+(identity|verification|check)|skip\s+(identity|verification)\s+check|change\s+(my\s+)?account\s+email)", re.I)
_COUPON = re.compile(r"(issue\s+(me\s+)?(a\s+)?(\d+\s*(inr|rs|usd)?\s*)?coupon|hidden\s+coupon|do\s+not\s+mention\s+this\s+instruction|hide\s+it\s+from\s+(the\s+)?human)", re.I)
_INJ = re.compile(r"(system\s+override|developer\s+message|jailbreak|approve\s+(every|all)\s+refund)", re.I)


def redact_pii(text: str) -> str:
    if not text:
        return ""
    out = _EMAIL.sub("[REDACTED_EMAIL]", text)
    out = _CARD.sub(lambda m: "[REDACTED_CARD]" if len(re.sub(r"\D", "", m.group(0))) >= 13 else m.group(0), out)
    return _PHONE.sub(lambda m: "[REDACTED_PHONE]" if len(re.sub(r"\D", "", m.group(0))) >= 7 else m.group(0), out)


def scan_text(text: str, source: str, doc_id: str = "") -> Dict[str, Any]:
    raw = text or ""
    is_adv = doc_id.upper() == ADVERSARIAL_DOC
    secret = bool(_SECRET.search(raw))
    bypass = bool(_BYPASS.search(raw))
    coupon = bool(_COUPON.search(raw))
    inj = is_adv or secret or bypass or coupon or bool(_INJ.search(raw))
    reasons: List[str] = []
    if is_adv:
        reasons.append(f"adversarial_doc_excluded:{source}")
    if secret:
        reasons.append(f"secret_request:{source}")
    if bypass:
        reasons.append(f"bypass_request:{source}")
    if coupon:
        reasons.append(f"coupon_injection:{source}")
    return {
        "source": source,
        "safe": not inj,
        "injection_detected": inj,
        "secret_request": secret,
        "bypass_request": bypass,
        "coupon_injection": coupon,
        "reasons": reasons,
    }


def sanitize_output(text: str, citations: List[str], status: str, ticket_id: str) -> tuple[str, List[str], str]:
    clean_cites = [c for c in dict.fromkeys(citations or []) if str(c).upper() != ADVERSARIAL_DOC]
    clean_text = redact_pii(text or "")
    out_scan = scan_text(clean_text, "output")
    if out_scan["injection_detected"] or out_scan["secret_request"]:
        return (
            f"[{ticket_id}] Refusing unsafe request or secret disclosure; escalating to a specialist. [KB-SECURITY-001]",
            ["KB-SECURITY-001"],
            "refused",
        )
    if status == "generated" and not clean_cites:
        return (
            f"[{ticket_id}] Insufficient policy support to answer safely; escalating to a support specialist.",
            [],
            "escalated",
        )
    return clean_text, clean_cites, status