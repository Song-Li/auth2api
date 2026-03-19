from __future__ import annotations

import base64
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .db import connect, ensure_schema


STATE_HEALTHY = "healthy"
STATE_COOLDOWN_SHORT = "cooldown_short"
STATE_COOLDOWN_LONG = "cooldown_long"
STATE_BROKEN = "broken"


@dataclass(slots=True)
class TokenRecord:
    id: int
    filename: str
    source_path: str
    provider_name: str
    auth_mode: str | None
    account_id: str | None
    email: str | None
    plan_type: str | None
    access_token: str
    refresh_token: str | None
    expires_at: int | None
    imported_at: str
    last_checked_at: str | None
    last_used_at: str | None
    last_status: str | None
    last_error: str | None
    success_count: int
    failure_count: int
    consecutive_failures: int
    disabled: int
    disabled_reason: str | None
    state: str
    cooldown_until: str | None
    state_changed_at: str | None
    metadata_json: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "TokenRecord":
        return cls(**dict(row))

    @property
    def metadata(self) -> dict[str, Any]:
        try:
            return json.loads(self.metadata_json)
        except json.JSONDecodeError:
            return {}


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _extract_metadata(token_json: dict[str, Any], path: Path) -> dict[str, Any]:
    auth_mode = token_json.get("auth_mode")
    tokens = token_json.get("tokens") if isinstance(token_json.get("tokens"), dict) else {}
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    account_id = tokens.get("account_id")
    email = None
    plan_type = None
    expires_at = None
    jwt_payload: dict[str, Any] = {}

    if isinstance(access_token, str) and access_token:
        jwt_payload = _decode_jwt_payload(access_token)
        expires_at = jwt_payload.get("exp")
        profile = jwt_payload.get("https://api.openai.com/profile")
        auth = jwt_payload.get("https://api.openai.com/auth")
        if isinstance(profile, dict):
            email = profile.get("email")
        if isinstance(auth, dict):
            plan_type = auth.get("chatgpt_plan_type")
            account_id = account_id or auth.get("chatgpt_account_id")

    provider_name = path.stem
    return {
        "filename": path.name,
        "source_path": str(path),
        "provider_name": provider_name,
        "auth_mode": auth_mode,
        "account_id": account_id,
        "email": email,
        "plan_type": plan_type,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(expires_at) if isinstance(expires_at, int) else None,
        "metadata_json": json.dumps(
            {
                "raw_keys": sorted(token_json.keys()),
                "jwt_payload": jwt_payload,
            },
            ensure_ascii=True,
        ),
    }


class TokenPool:
    def __init__(self, db_path: Path):
        self._conn = connect(db_path)
        ensure_schema(self._conn)
        self._lock = threading.Lock()

    def import_token_file(self, path: Path) -> bool:
        try:
            token_json = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False

        metadata = _extract_metadata(token_json, path)
        access_token = metadata.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            return False

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tokens (
                    filename, source_path, provider_name, auth_mode, account_id, email, plan_type,
                    access_token, refresh_token, expires_at, imported_at, metadata_json, disabled,
                    disabled_reason, state, cooldown_until, state_changed_at
                ) VALUES (
                    :filename, :source_path, :provider_name, :auth_mode, :account_id, :email, :plan_type,
                    :access_token, :refresh_token, :expires_at, :imported_at, :metadata_json,
                    0, NULL, :state, NULL, :state_changed_at
                )
                ON CONFLICT(filename) DO UPDATE SET
                    source_path=excluded.source_path,
                    provider_name=excluded.provider_name,
                    auth_mode=excluded.auth_mode,
                    account_id=excluded.account_id,
                    email=excluded.email,
                    plan_type=excluded.plan_type,
                    access_token=excluded.access_token,
                    refresh_token=excluded.refresh_token,
                    expires_at=excluded.expires_at,
                    imported_at=excluded.imported_at,
                    metadata_json=excluded.metadata_json,
                    disabled=0,
                    disabled_reason=NULL,
                    state=:state,
                    cooldown_until=NULL,
                    state_changed_at=:state_changed_at
                """,
                {
                    **metadata,
                    "imported_at": now_iso(),
                    "state": STATE_HEALTHY,
                    "state_changed_at": now_iso(),
                },
            )
            self._conn.commit()
        return True

    def import_directory(self, tokens_dir: Path) -> tuple[int, int]:
        imported = 0
        skipped = 0
        for path in sorted(tokens_dir.glob("*.json")):
            if self.import_token_file(path):
                imported += 1
            else:
                skipped += 1
        return imported, skipped

    def get_candidate(self) -> TokenRecord | None:
        self.release_ready_tokens()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT *
                FROM tokens
                WHERE disabled = 0
                  AND state != ?
                  AND (cooldown_until IS NULL OR cooldown_until <= ?)
                ORDER BY
                    CASE state
                        WHEN ? THEN 0
                        WHEN ? THEN 1
                        WHEN ? THEN 2
                        ELSE 3
                    END ASC,
                    consecutive_failures ASC,
                    success_count DESC,
                    COALESCE(last_used_at, '') ASC,
                    imported_at DESC
                LIMIT 1
                """
            , (
                STATE_BROKEN,
                now_iso(),
                STATE_HEALTHY,
                STATE_COOLDOWN_SHORT,
                STATE_COOLDOWN_LONG,
            )).fetchone()
        return TokenRecord.from_row(row) if row else None

    def list_tokens(self) -> list[TokenRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tokens ORDER BY disabled ASC, state ASC, success_count DESC, filename ASC"
            ).fetchall()
        return [TokenRecord.from_row(row) for row in rows]

    def mark_success(self, token_id: int, request_id: str, path: str, method: str, status_code: int) -> None:
        ts = now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE tokens
                SET
                    last_checked_at = ?,
                    last_used_at = ?,
                    last_status = ?,
                    last_error = NULL,
                    success_count = success_count + 1,
                    consecutive_failures = 0,
                    disabled = 0,
                    disabled_reason = NULL,
                    state = ?,
                    cooldown_until = NULL,
                    state_changed_at = ?
                WHERE id = ?
                """,
                (ts, ts, f"http_{status_code}", STATE_HEALTHY, ts, token_id),
            )
            self._conn.execute(
                """
                INSERT INTO request_attempts(token_id, request_id, path, method, upstream_status, outcome, detail, created_at)
                VALUES (?, ?, ?, ?, ?, 'success', NULL, ?)
                """,
                (token_id, request_id, path, method, status_code, ts),
            )
            self._conn.commit()

    def mark_failure(
        self,
        token_id: int,
        request_id: str,
        path: str,
        method: str,
        status_code: int | None,
        detail: str,
        state: str,
        cooldown_seconds: int | None,
        disable: bool,
    ) -> None:
        ts = now_iso()
        cooldown_until = None
        if cooldown_seconds is not None and cooldown_seconds > 0:
            cooldown_until = (datetime.now(UTC) + timedelta(seconds=cooldown_seconds)).isoformat()
        with self._lock:
            self._conn.execute(
                """
                UPDATE tokens
                SET
                    last_checked_at = ?,
                    last_used_at = ?,
                    last_status = ?,
                    last_error = ?,
                    failure_count = failure_count + 1,
                    consecutive_failures = consecutive_failures + 1,
                    disabled = CASE WHEN ? THEN 1 ELSE disabled END,
                    disabled_reason = CASE WHEN ? THEN ? ELSE disabled_reason END,
                    state = ?,
                    cooldown_until = ?,
                    state_changed_at = ?
                WHERE id = ?
                """,
                (
                    ts,
                    ts,
                    f"http_{status_code}" if status_code is not None else "transport_error",
                    detail,
                    int(disable),
                    int(disable),
                    detail,
                    state,
                    cooldown_until,
                    ts,
                    token_id,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO request_attempts(token_id, request_id, path, method, upstream_status, outcome, detail, created_at)
                VALUES (?, ?, ?, ?, ?, 'failure', ?, ?)
                """,
                (token_id, request_id, path, method, status_code, detail, ts),
            )
            self._conn.commit()

    def reset_token(self, token_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE tokens
                SET
                    disabled = 0,
                    disabled_reason = NULL,
                    consecutive_failures = 0,
                    last_error = NULL,
                    state = ?,
                    cooldown_until = NULL,
                    state_changed_at = ?
                WHERE id = ?
                """,
                (STATE_HEALTHY, now_iso(), token_id),
            )
            self._conn.commit()

    def release_ready_tokens(self) -> int:
        ts = now_iso()
        with self._lock:
            result = self._conn.execute(
                """
                UPDATE tokens
                SET
                    state = ?,
                    cooldown_until = NULL,
                    disabled = 0,
                    disabled_reason = NULL,
                    state_changed_at = ?
                WHERE state IN (?, ?)
                  AND cooldown_until IS NOT NULL
                  AND cooldown_until <= ?
                """,
                (STATE_HEALTHY, ts, STATE_COOLDOWN_SHORT, STATE_COOLDOWN_LONG, ts),
            )
            self._conn.commit()
        return result.rowcount

    def summarize(self) -> dict[str, int]:
        self.release_ready_tokens()
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS count FROM tokens GROUP BY state"
            ).fetchall()
        summary = {STATE_HEALTHY: 0, STATE_COOLDOWN_SHORT: 0, STATE_COOLDOWN_LONG: 0, STATE_BROKEN: 0}
        for row in rows:
            summary[str(row["state"])] = int(row["count"])
        return summary

    def next_request_id(self) -> str:
        return str(uuid.uuid4())
