"""Persistent, owner-approved local agent pairing and device lifecycle."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import pathlib
import re
import secrets
import sqlite3
import time
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


PAIRING_TTL_SECONDS = 300
PAIRING_MAX_ATTEMPTS = 5
PAIRING_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


class DeviceError(ValueError):
    """A device or pairing operation was rejected by policy."""


class DeviceStore:
    def __init__(self, database_path: str | pathlib.Path):
        self.database_path = pathlib.Path(database_path).expanduser()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @contextlib.contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    public_key BLOB NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','paired','revoked')),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_seen_at REAL
                );
                CREATE TABLE IF NOT EXISTS device_pairings (
                    code_sha256 TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    device_id TEXT REFERENCES devices(id) ON DELETE SET NULL,
                    created_at REAL NOT NULL,
                    used_at REAL
                );
                CREATE INDEX IF NOT EXISTS devices_by_status ON devices(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS pairings_by_expiry ON device_pairings(expires_at);
                """
            )

    @staticmethod
    def _public_key(value: str | bytes) -> bytes:
        try:
            key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)) if isinstance(value, str) else value
        except (ValueError, TypeError) as exc:
            raise DeviceError("The device public key is invalid.") from exc
        if not isinstance(key, bytes) or len(key) != 32:
            raise DeviceError("The device public key must be a 32-byte Ed25519 key.")
        return key

    @staticmethod
    def _public_device(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"], "name": row["name"], "platform": row["platform"],
            "status": row["status"], "created_at": row["created_at"],
            "updated_at": row["updated_at"], "last_seen_at": row["last_seen_at"],
        }

    def create_pairing(self) -> dict:
        now = time.time()
        code = "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(12))
        digest = hashlib.sha256(code.encode("ascii")).hexdigest()
        with self._connection() as conn:
            conn.execute("DELETE FROM device_pairings WHERE expires_at < ? OR used_at IS NOT NULL", (now,))
            conn.execute(
                "INSERT INTO device_pairings(code_sha256, expires_at, created_at) VALUES(?,?,?)",
                (digest, now + PAIRING_TTL_SECONDS, now),
            )
        return {"code": code, "expires_at": now + PAIRING_TTL_SECONDS}

    def claim_pairing(self, code: str, name: str, platform_name: str, public_key: str | bytes) -> dict:
        if not isinstance(code, str) or not re.fullmatch(r"[2-9A-HJ-NP-Z]{12}", code.upper()):
            raise DeviceError("The pairing code is invalid or expired.")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(ord(ch) < 32 for ch in name):
            raise DeviceError("Device name must be 1 to 80 printable characters.")
        if not isinstance(platform_name, str) or not re.fullmatch(r"[A-Za-z0-9._ -]{1,32}", platform_name):
            raise DeviceError("Device platform must be 1 to 32 plain-text characters.")
        key = self._public_key(public_key)
        digest = hashlib.sha256(code.upper().encode("ascii")).hexdigest()
        now = time.time()
        device_id = uuid.uuid4().hex
        row = None
        rejected = False
        # Raising inside the `with` block below would roll back the whole
        # transaction, including a failed-attempt increment, so collect the
        # outcome here and raise only after that increment has committed.
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            pairing = conn.execute(
                "SELECT * FROM device_pairings WHERE code_sha256=?", (digest,)
            ).fetchone()
            if (pairing is None or pairing["used_at"] is not None or pairing["expires_at"] <= now
                    or pairing["failed_attempts"] >= PAIRING_MAX_ATTEMPTS):
                rejected = True
                if pairing is not None:
                    conn.execute(
                        "UPDATE device_pairings SET failed_attempts = failed_attempts + 1 WHERE code_sha256=?",
                        (digest,),
                    )
            else:
                conn.execute(
                    "INSERT INTO devices(id,name,platform,public_key,status,created_at,updated_at) "
                    "VALUES(?,?,?,?, 'pending', ?, ?)",
                    (device_id, name.strip(), platform_name.strip(), key, now, now),
                )
                conn.execute(
                    "UPDATE device_pairings SET device_id=?,used_at=? WHERE code_sha256=?",
                    (device_id, now, digest),
                )
                row = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        if rejected:
            raise DeviceError("The pairing code is invalid or expired.")
        return self._public_device(row)

    def list_devices(self) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM devices ORDER BY created_at DESC").fetchall()
        return [self._public_device(row) for row in rows]

    def get_device(self, device_id: str) -> dict | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        return self._public_device(row) if row else None

    def verify_signature(self, device_id: str, message: bytes, signature: str) -> bool:
        if not isinstance(signature, str) or len(signature) > 256:
            return False
        try:
            raw_signature = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        except (ValueError, TypeError):
            return False
        with self._connection() as conn:
            row = conn.execute("SELECT public_key,status FROM devices WHERE id=?", (device_id,)).fetchone()
        if row is None or row["status"] == "revoked":
            return False
        try:
            Ed25519PublicKey.from_public_bytes(row["public_key"]).verify(raw_signature, message)
            return True
        except (InvalidSignature, ValueError):
            return False

    def confirm_device(self, device_id: str) -> dict | None:
        now = time.time()
        with self._connection() as conn:
            conn.execute("UPDATE devices SET status='paired',updated_at=? WHERE id=? AND status='pending'", (now, device_id))
            row = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        return self._public_device(row) if row else None

    def revoke_device(self, device_id: str) -> dict | None:
        now = time.time()
        with self._connection() as conn:
            conn.execute("UPDATE devices SET status='revoked',updated_at=? WHERE id=? AND status!='revoked'", (now, device_id))
            row = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        return self._public_device(row) if row else None

    def set_last_seen(self, device_id: str) -> bool:
        now = time.time()
        with self._connection() as conn:
            cursor = conn.execute(
                "UPDATE devices SET last_seen_at=?,updated_at=? WHERE id=? AND status='paired'",
                (now, now, device_id),
            )
        return cursor.rowcount == 1

