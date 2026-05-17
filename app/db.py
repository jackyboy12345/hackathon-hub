"""
SQLite layer.

v2 tables:
- audit_log    sequence-numbered for tamper-evidence
- cases        one row per email/case
- work_items   spawned by the hub, in one of three queues
- sap_documents  PRs, date updates, price updates
"""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).resolve().parent.parent / "hub.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    entry_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    case_id TEXT,
    component TEXT NOT NULL,
    event TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    content_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_correlation ON audit_log(correlation_id);
CREATE INDEX IF NOT EXISTS idx_audit_case ON audit_log(case_id);
CREATE INDEX IF NOT EXISTS idx_audit_seq ON audit_log(sequence);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    raw_email_body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cases_status ON cases(status);
CREATE INDEX IF NOT EXISTS idx_cases_updated ON cases(updated_at DESC);

CREATE TABLE IF NOT EXISTS work_items (
    item_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    queue TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_workitems_queue_status ON work_items(queue, status);
CREATE INDEX IF NOT EXISTS idx_workitems_case ON work_items(case_id);

CREATE TABLE IF NOT EXISTS sap_documents (
    document_id TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sapdocs_type ON sap_documents(doc_type);
"""


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)


def reset_db() -> None:
    if DB_PATH.exists():
        DB_PATH.unlink()
    init_db()


# ---------- Audit log ----------

def _next_sequence(conn) -> int:
    row = conn.execute("SELECT COALESCE(MAX(sequence), 0) + 1 AS next FROM audit_log").fetchone()
    return int(row["next"])


def insert_audit(entry: dict[str, Any]) -> int:
    """Returns the assigned sequence number."""
    with get_conn() as conn:
        seq = _next_sequence(conn)
        conn.execute(
            "INSERT INTO audit_log (entry_id, sequence, timestamp, correlation_id, case_id, "
            "component, event, detail_json, content_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry["entry_id"], seq, entry["timestamp"],
                entry["correlation_id"], entry.get("case_id"),
                entry["component"], entry["event"],
                json.dumps(entry.get("detail", {}), default=str),
                entry.get("content_hash"),
            ),
        )
        return seq


def list_audit(correlation_id: str | None = None, case_id: str | None = None,
               limit: int = 200) -> list[dict]:
    with get_conn() as conn:
        if correlation_id:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE correlation_id=? ORDER BY sequence ASC",
                (correlation_id,),
            ).fetchall()
        elif case_id:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE case_id=? ORDER BY sequence ASC",
                (case_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY sequence DESC LIMIT ?", (limit,),
            ).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]


# ---------- Cases ----------

def insert_case(case_id: str, correlation_id: str, created_at: str, updated_at: str,
                status: str, payload: dict, raw_email_body: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO cases (case_id, correlation_id, created_at, updated_at, status, "
            "payload_json, raw_email_body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (case_id, correlation_id, created_at, updated_at, status,
             json.dumps(payload, default=str), raw_email_body),
        )


def update_case(case_id: str, status: str, payload: dict, updated_at: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE cases SET status=?, payload_json=?, updated_at=? WHERE case_id=?",
            (status, json.dumps(payload, default=str), updated_at, case_id),
        )


def get_case(case_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
        if not row:
            return None
        return {**dict(row), "payload": json.loads(row["payload_json"])}


def list_cases(status: str | None = None, limit: int = 100) -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM cases WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cases ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]


# ---------- Work items ----------

def insert_work_item(item: dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO work_items (item_id, case_id, queue, kind, status, "
            "created_at, updated_at, payload_json, result_json, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["item_id"], item["case_id"], item["queue"], item["kind"],
                item["status"], item["created_at"], item["updated_at"],
                json.dumps(item.get("payload", {}), default=str),
                json.dumps(item.get("result", {}), default=str),
                item.get("note"),
            ),
        )


def update_work_item(item_id: str, status: str, updated_at: str,
                     result: dict | None = None, note: str | None = None) -> None:
    with get_conn() as conn:
        sets = ["status=?", "updated_at=?"]
        args: list[Any] = [status, updated_at]
        if result is not None:
            sets.append("result_json=?")
            args.append(json.dumps(result, default=str))
        if note is not None:
            sets.append("note=?")
            args.append(note)
        args.append(item_id)
        conn.execute(f"UPDATE work_items SET {', '.join(sets)} WHERE item_id=?", args)


def get_work_item(item_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM work_items WHERE item_id=?", (item_id,)).fetchone()
        if not row:
            return None
        return {
            **dict(row),
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]),
        }


def list_work_items(queue: str | None = None, status: str | None = None,
                    case_id: str | None = None, limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM work_items WHERE 1=1"
    args: list[Any] = []
    if queue:
        sql += " AND queue=?"
        args.append(queue)
    if status:
        sql += " AND status=?"
        args.append(status)
    if case_id:
        sql += " AND case_id=?"
        args.append(case_id)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
        return [{
            **dict(r),
            "payload": json.loads(r["payload_json"]),
            "result": json.loads(r["result_json"]),
        } for r in rows]


def queue_counts() -> dict[str, dict[str, int]]:
    """Returns { queue: { status: count } } for all combinations."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT queue, status, COUNT(*) AS c FROM work_items GROUP BY queue, status"
        ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["queue"], {})[r["status"]] = int(r["c"])
    return out


# ---------- SAP documents ----------

def insert_sap_document(doc_id: str, created_at: str, correlation_id: str,
                         payload: dict, status: str, doc_type: str = "PURCHASE_REQUISITION") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sap_documents (document_id, doc_type, created_at, correlation_id, "
            "payload_json, status) VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, doc_type, created_at, correlation_id,
             json.dumps(payload, default=str), status),
        )


def list_sap_documents(limit: int = 50, doc_type: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if doc_type:
            rows = conn.execute(
                "SELECT * FROM sap_documents WHERE doc_type=? ORDER BY created_at DESC LIMIT ?",
                (doc_type, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sap_documents ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]
