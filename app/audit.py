"""
Audit logging.

v2 adds:
- Monotonic sequence numbers (gap detection = tamper evidence)
- Content hash per record (SHA-256 of canonical JSON of the entry)
- backup_to_remote() hook stub — call this on a timer in production to push
  the audit trail to a tamper-resistant store. Demo-implemented as a no-op.
"""
import hashlib
import json
from datetime import datetime
from typing import Any
from uuid import uuid4

from . import db


def _hash_entry(entry: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "timestamp": entry["timestamp"],
            "correlation_id": entry["correlation_id"],
            "case_id": entry.get("case_id"),
            "component": entry["component"],
            "event": entry["event"],
            "detail": entry.get("detail", {}),
        },
        sort_keys=True, default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def log_event(correlation_id: str, component: str, event: str,
              detail: dict[str, Any] | None = None,
              case_id: str | None = None) -> None:
    entry = {
        "entry_id": str(uuid4()),
        "timestamp": datetime.utcnow().isoformat(),
        "correlation_id": correlation_id,
        "case_id": case_id,
        "component": component,
        "event": event,
        "detail": detail or {},
    }
    entry["content_hash"] = _hash_entry(entry)
    db.insert_audit(entry)


# --- Tamper-evidence verification (read-only, run on demand) ---

def verify_chain(correlation_id: str | None = None) -> dict:
    """Walks the audit log and verifies sequence + hashes.

    Returns: {"ok": bool, "checked": int, "issues": [...]}.
    """
    entries = db.list_audit(correlation_id=correlation_id, limit=10_000)
    issues: list[str] = []
    expected_seq: int | None = None
    # entries are returned in ascending sequence within a correlation
    if not correlation_id:
        entries = sorted(entries, key=lambda e: e["sequence"])

    for e in entries:
        if expected_seq is not None and e["sequence"] != expected_seq:
            issues.append(f"Sequence gap before #{e['sequence']} (expected #{expected_seq})")
        expected_seq = int(e["sequence"]) + 1
        recomputed = _hash_entry(e)
        if e.get("content_hash") and e["content_hash"] != recomputed:
            issues.append(f"Hash mismatch on entry #{e['sequence']}")

    return {"ok": len(issues) == 0, "checked": len(entries), "issues": issues}


# --- Backup hook (stub; wire to your real store in production) ---

def backup_to_remote() -> dict:
    """Stub: in production this would push new audit rows to an immutable
    remote store (S3 with object lock, append-only log service, etc.).
    Demo: counts the rows that would be exported."""
    entries = db.list_audit(limit=100_000)
    return {"would_export": len(entries), "destination": "stub://remote-audit-store"}
