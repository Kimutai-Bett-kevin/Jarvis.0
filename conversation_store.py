"""SQLite-backed conversation history and conversation-scoped task records."""

from __future__ import annotations

import json
import hashlib
import os
import pathlib
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager


class ConversationStore:
    def __init__(self, database_path: str | pathlib.Path, legacy_history_path: str | pathlib.Path, max_messages: int = 200):
        self.database_path = pathlib.Path(database_path).expanduser()
        self.legacy_history_path = pathlib.Path(legacy_history_path).expanduser()
        self.max_messages = max_messages
        self._lock = threading.RLock()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.database_path.exists():
            try:
                descriptor = os.open(self.database_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(descriptor)
            except FileExistsError:
                pass
        try:
            os.chmod(self.database_path, 0o600)
        except OSError as exc:
            print(f"[conversation database permission warning] {exc}")
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @contextmanager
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
        with self._lock, self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_by_conversation
                    ON messages(conversation_id, id);
                CREATE TABLE IF NOT EXISTS store_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    root_path TEXT NOT NULL UNIQUE,
                    profile_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('active','waiting_for_user','completed','cancelled','failed')),
                    execution_mode TEXT NOT NULL DEFAULT 'assistant',
                    workspace_path TEXT,
                    branch_name TEXT,
                    base_commit TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tasks_by_conversation
                    ON tasks(conversation_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS task_events_by_task
                    ON task_events(task_id, id);
                CREATE TABLE IF NOT EXISTS task_steps (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    role TEXT NOT NULL,
                    depends_on_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','ready','in_progress','waiting_for_user','completed','failed','cancelled')),
                    evidence TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(task_id,position)
                );
                CREATE INDEX IF NOT EXISTS task_steps_by_task
                    ON task_steps(task_id,position);
                CREATE TABLE IF NOT EXISTS actions (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','executing','completed','failed','rejected','withdrawn','expired','indeterminate')),
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    result_summary TEXT
                );
                CREATE INDEX IF NOT EXISTS actions_by_conversation
                    ON actions(conversation_id, created_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_action
                    ON actions(status) WHERE status='pending';
                """
            )
            task_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            if "project_id" not in task_columns:
                conn.execute("ALTER TABLE tasks ADD COLUMN project_id TEXT REFERENCES projects(id) ON DELETE SET NULL")
            for column in ("workspace_path", "branch_name", "base_commit"):
                if column not in task_columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
            imported = conn.execute(
                "SELECT value FROM store_settings WHERE key='legacy_history_imported'"
            ).fetchone()
            if imported is None:
                legacy = []
                if self.legacy_history_path.is_file():
                    try:
                        decoded = json.loads(self.legacy_history_path.read_text())
                        legacy = [
                            item for item in decoded
                            if isinstance(item, dict)
                            and item.get("role") in {"user", "assistant"}
                            and "content" in item
                        ] if isinstance(decoded, list) else []
                    except (OSError, json.JSONDecodeError) as exc:
                        print(f"[legacy history import error; starting with empty conversation] {exc}")
                if legacy:
                    self._ensure_conversation(conn, "legacy")
                    self._append_many(conn, "legacy", legacy[-self.max_messages :])
                conn.execute(
                    "INSERT INTO store_settings(key,value) VALUES('legacy_history_imported','1')"
                )
            interrupted = conn.execute(
                "SELECT id,task_id FROM actions WHERE status='executing'"
            ).fetchall()
            now = time.time()
            conn.execute(
                "UPDATE actions SET status='indeterminate',updated_at=?,"
                "result_summary='Server restarted while the approved action was executing; outcome requires review.' "
                "WHERE status='executing'", (now,)
            )
            for action in interrupted:
                if action["task_id"]:
                    conn.execute(
                        "INSERT INTO task_events(task_id,event_type,payload_json,created_at) "
                        "VALUES(?,?,?,?)",
                        (action["task_id"], "approval_indeterminate",
                         json.dumps({"action_id": action["id"], "reason": "server_restart_during_execution"}), now),
                    )

    @staticmethod
    def _ensure_conversation(conn: sqlite3.Connection, conversation_id: str) -> None:
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO conversations(id,created_at,updated_at) VALUES(?,?,?)",
            (conversation_id, now, now),
        )

    @staticmethod
    def _append_many(conn: sqlite3.Connection, conversation_id: str, messages: list[dict]) -> None:
        now = time.time()
        conn.executemany(
            "INSERT INTO messages(conversation_id,role,content_json,created_at) VALUES(?,?,?,?)",
            [
                (conversation_id, item["role"], json.dumps(item["content"], ensure_ascii=False), now)
                for item in messages
            ],
        )
        conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))

    def claim_for_session(self) -> str:
        """Give the first signed-in browser the imported history, later sessions a fresh conversation."""
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            legacy_exists = conn.execute(
                "SELECT 1 FROM conversations WHERE id='legacy'"
            ).fetchone()
            claimed = conn.execute(
                "SELECT value FROM store_settings WHERE key='legacy_history_claimed'"
            ).fetchone()
            if legacy_exists and claimed is None:
                conn.execute(
                    "INSERT INTO store_settings(key,value) VALUES('legacy_history_claimed','1')"
                )
                return "legacy"
            conversation_id = uuid.uuid4().hex
            self._ensure_conversation(conn, conversation_id)
            return conversation_id

    def ensure_conversation(self, conversation_id: str) -> None:
        with self._lock, self._connection() as conn:
            self._ensure_conversation(conn, conversation_id)

    def load(self, conversation_id: str) -> list[dict]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT role,content_json FROM messages WHERE conversation_id=? ORDER BY id",
                (conversation_id,),
            ).fetchall()
        result = []
        for row in rows:
            try:
                content = json.loads(row["content_json"])
            except json.JSONDecodeError:
                content = "[unreadable stored message]"
            result.append({"role": row["role"], "content": content})
        return result

    def append(self, conversation_id: str, role: str, content, *, trim: bool = True) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_conversation(conn, conversation_id)
            self._append_many(conn, conversation_id, [{"role": role, "content": content}])
            if trim:
                conn.execute(
                    "DELETE FROM messages WHERE conversation_id=? AND id NOT IN "
                    "(SELECT id FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?)",
                    (conversation_id, conversation_id, self.max_messages),
                )

    def replace(self, conversation_id: str, messages: list[dict]) -> None:
        messages = messages[-self.max_messages :]
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_conversation(conn, conversation_id)
            conn.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
            self._append_many(conn, conversation_id, messages)

    def count(self, conversation_id: str) -> int:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
            return row["n"]

    @staticmethod
    def _task_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "project_id": row["project_id"],
            "objective": row["objective"],
            "status": row["status"],
            "execution_mode": row["execution_mode"],
            "workspace_path": row["workspace_path"],
            "branch_name": row["branch_name"],
            "base_commit": row["base_commit"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _step_dict(row: sqlite3.Row) -> dict:
        try:
            dependencies = json.loads(row["depends_on_json"])
        except json.JSONDecodeError:
            dependencies = []
        return {
            "id": row["id"], "task_id": row["task_id"], "position": row["position"],
            "title": row["title"], "description": row["description"], "role": row["role"],
            "depends_on": dependencies, "status": row["status"], "evidence": row["evidence"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def list_task_steps(self, conversation_id: str, task_id: str) -> list[dict] | None:
        with self._lock, self._connection() as conn:
            owned = conn.execute(
                "SELECT 1 FROM tasks WHERE id=? AND conversation_id=?", (task_id, conversation_id)
            ).fetchone()
            if not owned:
                return None
            rows = conn.execute("SELECT * FROM task_steps WHERE task_id=? ORDER BY position", (task_id,)).fetchall()
        return [self._step_dict(row) for row in rows]

    def create_task_plan(self, conversation_id: str, task_id: str, steps: list[dict]) -> list[dict]:
        if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
            raise ValueError("a plan must contain between 1 and 20 steps")
        roles = {"architect", "developer", "reviewer", "debugger", "designer", "devops", "tester", "research", "automation"}
        normalized = []
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ValueError("each plan step must be an object")
            title = step.get("title", "")
            description = step.get("description", "")
            role = step.get("role", "developer")
            dependencies = step.get("depends_on", [])
            if not isinstance(title, str) or not title.strip() or len(title.strip()) > 160:
                raise ValueError("step titles must be between 1 and 160 characters")
            if not isinstance(description, str) or len(description) > 2000:
                raise ValueError("step descriptions must be at most 2000 characters")
            if not isinstance(role, str) or role not in roles:
                raise ValueError("step role is not supported")
            if not isinstance(dependencies, list) or any(
                not isinstance(dep, int) or isinstance(dep, bool) or dep < 0 or dep >= index
                for dep in dependencies
            ) or len(dependencies) != len(set(dependencies)):
                raise ValueError("dependencies must refer to distinct earlier step positions")
            normalized.append({
                "title": title.strip(), "description": description.strip(), "role": role,
                "depends_on": dependencies,
            })
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute(
                "SELECT status FROM tasks WHERE id=? AND conversation_id=?", (task_id, conversation_id)
            ).fetchone()
            if not task:
                raise ValueError("task not found")
            if task["status"] != "active":
                raise ValueError("plan can only be changed on an active task")
            existing = conn.execute("SELECT * FROM task_steps WHERE task_id=? ORDER BY position", (task_id,)).fetchall()
            if any(step["status"] not in {"pending", "ready"} for step in existing):
                raise ValueError("a plan cannot be replaced after a step has started")
            if existing:
                conn.execute("DELETE FROM task_steps WHERE task_id=?", (task_id,))
            created = []
            for index, step in enumerate(normalized):
                step_id = uuid.uuid4().hex
                status = "pending" if step["depends_on"] else "ready"
                conn.execute(
                    "INSERT INTO task_steps(id,task_id,position,title,description,role,depends_on_json,status,evidence,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?, ?,NULL,?,?)",
                    (step_id, task_id, index, step["title"], step["description"], step["role"],
                     json.dumps(step["depends_on"]), status, now, now),
                )
                created.append({"id": step_id, **step, "position": index, "status": status, "evidence": None,
                                "task_id": task_id, "created_at": now, "updated_at": now})
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, "plan_created", json.dumps({"step_count": len(created)}), now),
            )
            conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
        return created

    def transition_task_step(self, conversation_id: str, task_id: str, step_id: str,
                             new_status: str, evidence: str | None = None) -> dict | None:
        transitions = {
            "ready": {"in_progress", "cancelled"},
            "in_progress": {"waiting_for_user", "completed", "failed", "cancelled"},
            "waiting_for_user": {"in_progress", "completed", "failed", "cancelled"},
            "failed": {"in_progress", "cancelled"},
            "pending": {"cancelled"},
            "completed": set(), "cancelled": set(),
        }
        if new_status == "completed" and (not isinstance(evidence, str) or not evidence.strip() or len(evidence.strip()) > 2000):
            raise ValueError("completion requires an evidence note of 1 to 2000 characters")
        if evidence is not None and (not isinstance(evidence, str) or len(evidence) > 2000):
            raise ValueError("evidence must be at most 2000 characters")
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT s.* FROM task_steps s JOIN tasks t ON t.id=s.task_id "
                "WHERE s.id=? AND s.task_id=? AND t.conversation_id=?",
                (step_id, task_id, conversation_id),
            ).fetchone()
            if not row:
                return None
            old_status = row["status"]
            if new_status not in transitions.get(old_status, set()):
                raise ValueError(f"cannot change step status from {old_status} to {new_status}")
            dependencies = json.loads(row["depends_on_json"])
            if new_status == "in_progress" and dependencies:
                placeholders = ",".join("?" for _ in dependencies)
                unfinished = conn.execute(
                    f"SELECT COUNT(*) AS n FROM task_steps WHERE task_id=? AND position IN ({placeholders}) AND status!='completed'",
                    (task_id, *dependencies),
                ).fetchone()["n"]
                if unfinished:
                    raise ValueError("all prerequisite steps must be completed first")
            conn.execute(
                "UPDATE task_steps SET status=?,evidence=COALESCE(?,evidence),updated_at=? WHERE id=?",
                (new_status, evidence.strip() if isinstance(evidence, str) else None, now, step_id),
            )
            event_payload = {"step_id": step_id, "position": row["position"], "from": old_status, "to": new_status}
            if evidence and new_status == "completed":
                event_payload["evidence"] = evidence.strip()
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, f"step_{new_status}", json.dumps(event_payload, ensure_ascii=False), now),
            )
            if new_status == "completed":
                rows = conn.execute("SELECT * FROM task_steps WHERE task_id=? AND status='pending'", (task_id,)).fetchall()
                for dependent in rows:
                    deps = json.loads(dependent["depends_on_json"])
                    placeholders = ",".join("?" for _ in deps)
                    unfinished = conn.execute(
                        f"SELECT COUNT(*) AS n FROM task_steps WHERE task_id=? AND position IN ({placeholders}) AND status!='completed'",
                        (task_id, *deps),
                    ).fetchone()["n"] if deps else 0
                    if not unfinished:
                        conn.execute("UPDATE task_steps SET status='ready',updated_at=? WHERE id=?", (now, dependent["id"]))
                        conn.execute(
                            "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                            (task_id, "step_ready", json.dumps({"step_id": dependent["id"], "position": dependent["position"]}), now),
                        )
            updated = conn.execute("SELECT * FROM task_steps WHERE id=?", (step_id,)).fetchone()
            conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
        return self._step_dict(updated)

    @staticmethod
    def _project_dict(row: sqlite3.Row) -> dict:
        try:
            profile = json.loads(row["profile_json"])
        except json.JSONDecodeError:
            profile = {}
        return {
            "id": row["id"],
            "name": row["name"],
            "root_path": row["root_path"],
            "profile": profile,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_project(self, name: str, root_path: str | pathlib.Path, profile: dict) -> dict:
        root = pathlib.Path(root_path).expanduser().resolve()
        name = name.strip() or root.name
        now = time.time()
        encoded_profile = json.dumps(profile, ensure_ascii=False)
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM projects WHERE root_path=?", (str(root),)).fetchone()
            project_id = existing["id"] if existing else uuid.uuid4().hex
            created_at = existing["created_at"] if existing else now
            if existing:
                try:
                    old_profile = json.loads(existing["profile_json"])
                except json.JSONDecodeError:
                    old_profile = None
                if existing["name"] == name and old_profile == profile:
                    return self._project_dict(existing)
            conn.execute(
                "INSERT INTO projects(id,name,root_path,profile_json,created_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(root_path) DO UPDATE SET name=excluded.name,profile_json=excluded.profile_json,updated_at=excluded.updated_at",
                (project_id, name, str(root), encoded_profile, created_at, now),
            )
            row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._project_dict(row)

    def list_projects(self) -> list[dict]:
        with self._lock, self._connection() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY name COLLATE NOCASE,root_path").fetchall()
        return [self._project_dict(row) for row in rows]

    def get_project(self, project_id: str) -> dict | None:
        with self._lock, self._connection() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._project_dict(row) if row else None

    def set_task_workspace(self, conversation_id: str, task_id: str, workspace_path: str,
                           branch_name: str, base_commit: str) -> dict | None:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND conversation_id=?", (task_id, conversation_id)
            ).fetchone()
            if not row:
                return None
            if row["status"] != "active":
                raise ValueError("a workspace can only be attached to an active task")
            if not row["project_id"]:
                raise ValueError("a task needs an authorized project before creating a workspace")
            if row["workspace_path"]:
                raise ValueError("this task already has an isolated workspace")
            conn.execute(
                "UPDATE tasks SET workspace_path=?,branch_name=?,base_commit=?,updated_at=? WHERE id=?",
                (workspace_path, branch_name, base_commit, now, task_id),
            )
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, "workspace_created", json.dumps({
                    "workspace_path": workspace_path, "branch_name": branch_name,
                    "base_commit": base_commit,
                }), now),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._task_dict(updated)

    @staticmethod
    def _action_dict(row: sqlite3.Row) -> dict:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {"error": "unreadable action payload"}
        return {
            "id": row["id"], "conversation_id": row["conversation_id"],
            "task_id": row["task_id"], "type": row["kind"], "payload": payload,
            "payload_sha256": row["payload_sha256"], "status": row["status"],
            "created_at": row["created_at"], "expires_at": row["expires_at"],
            "updated_at": row["updated_at"], "result_summary": row["result_summary"],
        }

    def stage_action(self, action_id: str, conversation_id: str, task_id: str | None,
                     kind: str, payload: dict, expires_at: float) -> dict | None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE actions SET status='expired',updated_at=? WHERE status='pending' AND expires_at<=?", (now, now))
            self._ensure_conversation(conn, conversation_id)
            if task_id and not conn.execute(
                "SELECT 1 FROM tasks WHERE id=? AND conversation_id=?", (task_id, conversation_id)
            ).fetchone():
                raise ValueError("task not found")
            try:
                conn.execute(
                    "INSERT INTO actions(id,conversation_id,task_id,kind,payload_json,payload_sha256,status,created_at,expires_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,'pending',?,?,?)",
                    (action_id, conversation_id, task_id, kind, encoded, digest, now, expires_at, now),
                )
            except sqlite3.IntegrityError:
                return None
            row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_dict(row)

    def pending_action(self, conversation_id: str | None = None) -> dict | None:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE actions SET status='expired',updated_at=? WHERE status='pending' AND expires_at<=?", (now, now))
            if conversation_id is None:
                row = conn.execute("SELECT * FROM actions WHERE status='pending' ORDER BY created_at LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT * FROM actions WHERE status='pending' AND conversation_id=? ORDER BY created_at LIMIT 1", (conversation_id,)).fetchone()
        return self._action_dict(row) if row else None

    def current_action(self, conversation_id: str | None = None) -> dict | None:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE actions SET status='expired',updated_at=? WHERE status='pending' AND expires_at<=?", (now, now))
            active = ("pending", "executing", "indeterminate")
            placeholders = ",".join("?" for _ in active)
            if conversation_id is None:
                row = conn.execute(
                    f"SELECT * FROM actions WHERE status IN ({placeholders}) ORDER BY updated_at DESC LIMIT 1", active
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT * FROM actions WHERE conversation_id=? AND status IN ({placeholders}) ORDER BY updated_at DESC LIMIT 1",
                    (conversation_id, *active),
                ).fetchone()
        return self._action_dict(row) if row else None

    def list_actions(self, conversation_id: str, limit: int = 50) -> list[dict]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM actions WHERE conversation_id=? ORDER BY created_at DESC LIMIT ?",
                (conversation_id, max(1, min(int(limit), 100))),
            ).fetchall()
        return [self._action_dict(row) for row in rows]

    def claim_action(self, action_id: str, conversation_id: str) -> tuple[str, dict | None]:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE actions SET status='expired',updated_at=? WHERE status='pending' AND expires_at<=?", (now, now))
            row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None or row["conversation_id"] != conversation_id:
                return "missing", None
            if row["status"] == "expired":
                return "expired", None
            if row["status"] != "pending":
                return "stale", None
            actual_digest = hashlib.sha256(row["payload_json"].encode("utf-8")).hexdigest()
            if actual_digest != row["payload_sha256"]:
                conn.execute(
                    "UPDATE actions SET status='failed',updated_at=?,result_summary='Stored action payload failed its integrity check.' WHERE id=?",
                    (now, action_id),
                )
                return "tampered", None
            changed = conn.execute(
                "UPDATE actions SET status='executing',updated_at=? WHERE id=? AND status='pending'",
                (now, action_id),
            ).rowcount
            if changed != 1:
                return "stale", None
            claimed = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return "claimed", self._action_dict(claimed)

    def finish_action(self, action_id: str, status: str, result_summary: str) -> bool:
        if status not in {"completed", "failed", "rejected"}:
            raise ValueError("invalid final action status")
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            action = conn.execute("SELECT task_id,kind FROM actions WHERE id=? AND status='executing'", (action_id,)).fetchone()
            if not action:
                return False
            changed = conn.execute(
                "UPDATE actions SET status=?,updated_at=?,result_summary=? WHERE id=? AND status='executing'",
                (status, now, result_summary[:2000], action_id),
            ).rowcount
            if changed != 1:
                return False
            if action["task_id"]:
                event_type = {
                    "completed": "approval_approved",
                    "failed": "approval_failed",
                    "rejected": "approval_rejected",
                }[status]
                conn.execute(
                    "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                    (action["task_id"], event_type,
                     json.dumps({"action": action["kind"], "action_id": action_id}), now),
                )
                conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, action["task_id"]))
            return True

    def withdraw_actions_for_task(self, conversation_id: str, task_id: str) -> list[str]:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id FROM actions WHERE conversation_id=? AND task_id=? AND status='pending'",
                (conversation_id, task_id),
            ).fetchall()
            conn.execute(
                "UPDATE actions SET status='withdrawn',updated_at=?,result_summary='Withdrawn because the task was closed.' "
                "WHERE conversation_id=? AND task_id=? AND status='pending'",
                (now, conversation_id, task_id),
            )
        return [row["id"] for row in rows]

    def create_task(self, conversation_id: str, objective: str, project_id: str | None = None) -> dict:
        objective = objective.strip()
        if not objective or len(objective) > 4000:
            raise ValueError("objective must be between 1 and 4000 characters")
        task_id = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_conversation(conn, conversation_id)
            if project_id and not conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ValueError("project not found")
            conn.execute(
                "INSERT INTO tasks(id,conversation_id,project_id,objective,status,execution_mode,created_at,updated_at) "
                "VALUES(?,?,?,?,'active','assistant',?,?)",
                (task_id, conversation_id, project_id, objective, now, now),
            )
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, "task_created", json.dumps({"status": "active", "project_id": project_id}), now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._task_dict(row)

    def set_task_project(self, conversation_id: str, task_id: str, project_id: str | None) -> dict | None:
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND conversation_id=?", (task_id, conversation_id)
            ).fetchone()
            if not row:
                return None
            if row["status"] != "active":
                raise ValueError("project can only be changed on an open task")
            if project_id and not conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ValueError("project not found")
            old_project_id = row["project_id"]
            if old_project_id == project_id:
                return self._task_dict(row)
            conn.execute("UPDATE tasks SET project_id=?,updated_at=? WHERE id=?", (project_id, now, task_id))
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, "project_changed", json.dumps({"from": old_project_id, "to": project_id}), now),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._task_dict(updated)

    def list_tasks(self, conversation_id: str, limit: int = 50) -> list[dict]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE conversation_id=? ORDER BY updated_at DESC LIMIT ?",
                (conversation_id, max(1, min(int(limit), 100))),
            ).fetchall()
        return [self._task_dict(row) for row in rows]

    def get_task(self, conversation_id: str, task_id: str) -> dict | None:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND conversation_id=?",
                (task_id, conversation_id),
            ).fetchone()
        return self._task_dict(row) if row else None

    def list_task_events(self, conversation_id: str, task_id: str) -> list[dict] | None:
        with self._lock, self._connection() as conn:
            owned = conn.execute(
                "SELECT 1 FROM tasks WHERE id=? AND conversation_id=?",
                (task_id, conversation_id),
            ).fetchone()
            if not owned:
                return None
            rows = conn.execute(
                "SELECT id,event_type,payload_json,created_at FROM task_events "
                "WHERE task_id=? ORDER BY id",
                (task_id,),
            ).fetchall()
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                payload = {"error": "unreadable event payload"}
            events.append({
                "id": row["id"],
                "type": row["event_type"],
                "payload": payload,
                "created_at": row["created_at"],
            })
        return events

    def append_task_event(self, conversation_id: str, task_id: str, event_type: str, payload: dict) -> bool:
        if not event_type or len(event_type) > 64:
            raise ValueError("invalid task event type")
        now = time.time()
        encoded = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute(
                "SELECT status FROM tasks WHERE id=? AND conversation_id=?",
                (task_id, conversation_id),
            ).fetchone()
            if not task:
                return False
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, event_type, encoded, now),
            )
            conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
        return True

    def set_task_status(self, conversation_id: str, task_id: str, new_status: str) -> dict | None:
        transitions = {
            "active": {"waiting_for_user", "completed", "cancelled", "failed"},
            "waiting_for_user": {"active", "completed", "cancelled", "failed"},
            "failed": {"active", "cancelled"},
            "completed": set(),
            "cancelled": set(),
        }
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND conversation_id=?",
                (task_id, conversation_id),
            ).fetchone()
            if not row:
                return None
            old_status = row["status"]
            if new_status not in transitions.get(old_status, set()):
                raise ValueError(f"cannot change task status from {old_status} to {new_status}")
            if new_status == "completed":
                outstanding = conn.execute(
                    "SELECT COUNT(*) AS n FROM task_steps WHERE task_id=? AND status NOT IN ('completed','cancelled')",
                    (task_id,),
                ).fetchone()["n"]
                if outstanding:
                    raise ValueError("complete or cancel every planned step before completing the task")
            conn.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (new_status, now, task_id))
            conn.execute(
                "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                (task_id, "status_changed", json.dumps({"from": old_status, "to": new_status}), now),
            )
            if new_status == "cancelled":
                open_steps = conn.execute(
                    "SELECT id,position,status FROM task_steps WHERE task_id=? AND status NOT IN ('completed','cancelled')",
                    (task_id,),
                ).fetchall()
                conn.execute(
                    "UPDATE task_steps SET status='cancelled',updated_at=? WHERE task_id=? AND status NOT IN ('completed','cancelled')",
                    (now, task_id),
                )
                conn.executemany(
                    "INSERT INTO task_events(task_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                    [(task_id, "step_cancelled", json.dumps({"step_id": step["id"], "position": step["position"],
                                                              "from": step["status"], "to": "cancelled"}), now)
                     for step in open_steps],
                )
            updated = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._task_dict(updated)
