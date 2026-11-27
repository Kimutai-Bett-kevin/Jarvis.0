"""Regression checks for the first responsive Command Centre and chat routes."""

import importlib.util
import asyncio
import json
import atexit
import os
import sys
import stat
import subprocess
import tempfile
import types
import unittest
import base64
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.websockets import WebSocketDisconnect

_test_root = tempfile.TemporaryDirectory(prefix="jarvis-ui-test-")
atexit.register(_test_root.cleanup)
with patch.dict(
    os.environ,
    {
        "JARVIS_PASSWORD": "test-only-password",
        "JARVIS_SESSION_SECRET": "test-only-session-secret",
        "ANTHROPIC_API_KEY": "test-only-key",
        "JARVIS_HISTORY_FILE": str(Path(_test_root.name) / "history.json"),
        "JARVIS_DB_FILE": str(Path(_test_root.name) / "jarvis.sqlite3"),
        "JARVIS_OUTPUT_DIR": str(Path(_test_root.name) / "outputs"),
    },
):
    if importlib.util.find_spec("anthropic") is None:
        _anthropic_stub = types.ModuleType("anthropic")

        class _UnusedAnthropicClient:
            def __init__(self, **_kwargs):
                self.messages = None

        _anthropic_stub.Anthropic = _UnusedAnthropicClient
        sys.modules["anthropic"] = _anthropic_stub

    import server
from starlette.requests import Request
from conversation_store import ConversationStore
import project_workspaces


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _request(path: str, *, authenticated: bool, conversation_id: str = "legacy") -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("test", 80),
        "client": ("test", 1),
        "session": {"authed": authenticated, "conversation_id": conversation_id} if authenticated else {},
    }
    return Request(scope)


class CommandCentreTests(unittest.TestCase):
    def setUp(self):
        with server.conversation_store._connection() as conn:
            conn.execute("UPDATE actions SET status='withdrawn' WHERE status='pending'")
        self._legacy_history = server.conversation_store.load("legacy")

    def tearDown(self):
        with server.conversation_store._connection() as conn:
            conn.execute("UPDATE actions SET status='withdrawn' WHERE status='pending'")
        server.conversation_store.replace("legacy", self._legacy_history)

    def test_command_centre_redirects_signed_out_visitors(self):
        response = server.command_center(_request("/", authenticated=False))
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/login")

    def test_local_agent_pair_confirm_websocket_heartbeat_and_revoke(self):
        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        encode = lambda data: base64.urlsafe_b64encode(data).decode().rstrip("=")
        pairing = server.api_create_device_pairing(None)
        claimed = server.api_agent_claim_pairing({
            "code": pairing["code"], "name": "Test Linux Agent", "platform": "linux",
            "public_key": encode(public_key),
        })
        device_id = claimed["device"]["id"]
        self.assertEqual(claimed["device"]["status"], "pending")
        self.assertNotIn("public_key", server.api_devices(None)["devices"][0])

        nonce = "A" * 43
        status_message = f"jarvis-agent-pair-status-v1:{device_id}:{nonce}".encode()
        pending = server.api_agent_pairing_status(device_id, {
            "nonce": nonce, "signature": encode(private_key.sign(status_message)),
        })
        self.assertEqual(pending["status"], "pending")
        confirmed = server.api_confirm_device(device_id, None)
        self.assertEqual(confirmed["device"]["status"], "paired")

        nonce = "B" * 43
        messages = [
            json.dumps({"type": "auth", "signature": encode(private_key.sign(
                f"jarvis-agent-auth-v1:{device_id}:{nonce}".encode()
            ))}),
            json.dumps({"type": "heartbeat"}),
        ]

        class FakeWebSocket:
            def __init__(self):
                self.sent = []
                self.closed = None
            async def accept(self): pass
            async def send_json(self, value): self.sent.append(value)
            async def receive_text(self):
                if messages:
                    return messages.pop(0)
                raise WebSocketDisconnect(code=1000)
            async def close(self, code=1000, reason=None): self.closed = (code, reason)

        socket = FakeWebSocket()
        with patch.object(server.secrets, "token_urlsafe", return_value=nonce):
            asyncio.run(server.agent_websocket(socket, device_id))
        self.assertEqual([item["type"] for item in socket.sent], ["challenge", "connected", "heartbeat_ack"])
        self.assertIsNone(server.agent_sockets.get(device_id))
        listed = server.api_devices(None)["devices"]
        current = next(item for item in listed if item["id"] == device_id)
        self.assertFalse(current["connected"])
        self.assertIsNotNone(current["last_seen_at"])

        server.agent_sockets[device_id] = socket
        revoked = asyncio.run(server.api_revoke_device(device_id, None))
        self.assertEqual(revoked["device"]["status"], "revoked")
        self.assertEqual(socket.closed[0], 4403)

    def test_command_centre_renders_working_chat_entry_points(self):
        response = server.command_center(_request("/", authenticated=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"What are we building today?", response.body)
        self.assertIn(b'id="task-list"', response.body)
        self.assertIn(b'action="/chat"', response.body)
        self.assertIn(b'href="/chat?voice=1"', response.body)
        self.assertIn(b'class="mobile-voice-link"', response.body)

    def test_chat_page_keeps_existing_composer_and_voice_controls(self):
        page = server.chat_page(_request("/chat", authenticated=True))
        self.assertIn('id="msg"', page)
        self.assertIn('id="provider-select"', page)
        self.assertIn('id="task-context"', page)
        self.assertIn('id="task-steps"', page)
        self.assertIn('id="project-select"', page)
        self.assertIn('id="mic"', page)
        self.assertIn('id="live"', page)
        self.assertIn('href="/"', page)

    def test_project_registry_and_task_binding_only_accept_configured_roots(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-api-") as directory:
            root = Path(directory) / "example"
            root.mkdir()
            (root / "pyproject.toml").write_text("[project]\nname='example'\n")
            with patch.object(server.shell_policy, "project_roots", return_value=[root]):
                projects = server.api_projects(None)["projects"]
                self.assertEqual(len(projects), 1)
                project = projects[0]
                self.assertEqual(project["profile"]["languages"], ["Python"])

                created = server.api_create_task(
                    {"objective": "Inspect this project", "project_id": project["id"]},
                    _request("/api/tasks", authenticated=True), None,
                )["task"]
                self.assertEqual(created["project_id"], project["id"])
                loaded = server.api_get_task(created["id"], _request("/api/tasks", authenticated=True), None)
                self.assertTrue(loaded["project_authorized"])
                self.assertEqual(loaded["project"]["root_path"], str(root.resolve()))

                with self.assertRaises(server.HTTPException) as unauthorized:
                    server.api_create_task(
                        {"objective": "Use an unapproved project", "project_id": "f" * 32},
                        _request("/api/tasks", authenticated=True), None,
                    )
                self.assertEqual(unauthorized.exception.status_code, 404)

                changed = server.api_set_task_project(
                    created["id"], {"project_id": None}, _request("/api/tasks", authenticated=True), None
                )
                self.assertIsNone(changed["task"]["project_id"])

    def test_project_default_directory_applies_only_to_shell_commands_without_cwd(self):
        project = {"id": "a" * 32, "root_path": "/approved/project", "source_root": "/approved/project"}
        bound = server.apply_project_default_directory("run_shell_command", {"command": "pwd"}, project)
        self.assertEqual(bound["working_directory"], "/approved/project")
        self.assertEqual(bound["_project_id"], project["id"])
        self.assertEqual(bound["_additional_roots"], [])
        explicit = {"command": "pwd", "working_directory": "/approved/project/subdir"}
        explicit_bound = server.apply_project_default_directory("run_shell_command", explicit, project)
        self.assertEqual(explicit_bound["working_directory"], explicit["working_directory"])
        outside = server.apply_project_default_directory(
            "run_shell_command", {"command": "pwd", "working_directory": "/another/authorized/root"}, project
        )
        self.assertIn("_project_scope_error", outside)
        other_tool = {"command": "pwd"}
        self.assertEqual(server.apply_project_default_directory("read_file", other_tool, project), other_tool)

    def test_project_file_write_is_diffed_staged_and_only_applied_after_approval(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-write-project-") as directory:
            root = Path(directory) / "source"
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            git(root, "config", "user.name", "JARVIS tests")
            git(root, "config", "user.email", "jarvis-tests@example.invalid")
            (root / ".gitignore").write_text(".env\n")
            target = root / "app.py"
            target.write_text("print('before')\n")
            git(root, "add", ".gitignore", "app.py")
            git(root, "commit", "-qm", "baseline")
            workspace_base = Path(directory) / "worktrees"
            with patch.object(server.shell_policy, "project_roots", return_value=[root]), patch.dict(
                os.environ, {"JARVIS_WORKTREE_ROOT": str(workspace_base)}
            ):
                project = server.get_authorized_project(server.authorized_projects()[0]["id"])
                task = server.conversation_store.create_task("legacy", "Edit app", project["id"])
                create_input = server.apply_project_default_directory("prepare_task_workspace", {}, project)
                staged_workspace = server.run_tool(
                    "prepare_task_workspace", create_input, "legacy", task["id"]
                )
                self.assertEqual(staged_workspace["status"], "workspace_creation_waiting_for_approval")
                self.assertEqual(git(root, "branch", "--show-current"), "main")
                self.assertEqual(target.read_text(), "print('before')\n")
                workspace_action = server.pending_action_snapshot("legacy")
                self.assertEqual(workspace_action["type"], "create_task_workspace")
                server.api_approve_action(
                    staged_workspace["action_id"], _request("/api/pending-action", authenticated=True), None
                )
                task = server.conversation_store.get_task("legacy", task["id"])
                worktree = Path(task["workspace_path"])
                self.assertEqual(git(worktree, "branch", "--show-current"), task["branch_name"])

                task_project = {
                    **project, "source_root": project["root_path"],
                    "authorized_root": project["root_path"], "root_path": str(worktree),
                    "workspace_path": str(worktree), "branch_name": task["branch_name"],
                }
                tool_input = server.apply_project_default_directory(
                    "write_project_file", {"path": "app.py", "content": "print('after')\n"}, task_project
                )
                result = server.run_tool("write_project_file", tool_input, "legacy", task["id"])
                self.assertEqual(result["status"], "staged_not_written")
                self.assertEqual(target.read_text(), "print('before')\n")
                self.assertEqual((worktree / "app.py").read_text(), "print('before')\n")
                action = server.pending_action_snapshot("legacy")
                self.assertIn("-print('before')", action["payload"]["diff"])
                self.assertIn("+print('after')", action["payload"]["diff"])

                approved = server.api_approve_action(
                    result["action_id"], _request("/api/pending-action", authenticated=True), None
                )
                self.assertIn("Wrote `app.py`", approved["message"])
                self.assertEqual((worktree / "app.py").read_text(), "print('after')\n")
                self.assertEqual(target.read_text(), "print('before')\n")

                command_input = server.apply_project_default_directory(
                    "run_shell_command", {"command": "git status --short"}, task_project
                )
                command = server.run_tool("run_shell_command", command_input, "legacy", task["id"])
                self.assertEqual(command["status"], "staged_not_run")
                command_result = server.api_approve_action(
                    command["action_id"], _request("/api/pending-action", authenticated=True), None
                )
                self.assertIn("Ran `git status --short` in `" + str(worktree), command_result["message"])
                self.assertIn("app.py", command_result["message"])
                project_workspaces.remove_workspace(
                    str(root), str(worktree), str(workspace_base), task["branch_name"]
                )

    def test_project_file_write_refuses_traversal_symlinks_sensitive_and_stale_targets(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-write-policy-") as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src" / "module.py").write_text("before\n")
            outside = root / "outside.txt"
            outside.write_text("outside\n")
            (root / "escape.txt").symlink_to(outside)
            os.link(outside, root / "hardlink.txt")
            (root / "binary.bin").write_bytes(b"\xff\x00")
            (root / "settings.json").write_text('{"theme":"dark"}\n')
            project = {"id": "project", "name": "test", "root_path": str(root),
                       "authorized_root": str(root), "workspace_path": str(root)}
            for unsafe in ("../outside.txt", ".env", ".git/config", "secrets/key.txt", "escape.txt", "hardlink.txt"):
                with self.assertRaises(ValueError, msg=unsafe):
                    server.stage_project_file_write(project, unsafe, "changed\n")
            with self.assertRaises(ValueError):
                server.stage_project_file_write(project, "binary.bin", "text\n")
            self.assertIn("settings.json", server.stage_project_file_write(project, "settings.json", "{}\n")["relative_path"])
            payload = server.stage_project_file_write(project, "src/module.py", "staged\n")
            (root / "src" / "module.py").write_text("changed elsewhere\n")
            fake_task = {"workspace_path": str(root), "project_id": project["id"], "branch_name": "branch"}
            with patch.object(server, "get_authorized_project", return_value=project), patch.object(
                server.conversation_store, "get_task", return_value=fake_task
            ), patch.object(server.project_workspaces, "validate_workspace", return_value=True):
                message = server.execute_project_file_write(payload, "legacy", "a" * 32)
            self.assertIn("changed after review", message)
            self.assertEqual((root / "src" / "module.py").read_text(), "changed elsewhere\n")

    def test_gdl_database_query_rejects_anything_not_an_allowed_read_statement(self):
        with patch("server.subprocess.run") as run:
            run.return_value = types.SimpleNamespace(stdout="ok\n", stderr="", returncode=0)
            with patch.object(server, "_load_gdl_env", return_value={"PG_PASS": "x"}):
                for blocked in (
                    "DELETE FROM ops.returns",
                    "  drop table ops.returns;  ",
                    "BEGIN; SELECT 1; COMMIT;",
                    "\\! rm -rf /",
                ):
                    result = server.query_gdl_database(blocked)
                    self.assertIn("error", result, blocked)
                    run.assert_not_called()
                for allowed in ("select 1", "  EXPLAIN select 1", "WITH x AS (SELECT 1) SELECT * FROM x", "\\dt"):
                    result = server.query_gdl_database(allowed)
                    self.assertNotIn("error", result, allowed)
                    run.assert_called()
                    run.reset_mock()
                # A read-only-shaped statement with a mutating call buried inside
                # still gets caught by the keyword check, not just the backstop.
                result = server.query_gdl_database("WITH x AS (SELECT pg_terminate_backend(1)) SELECT * FROM x")
                self.assertIn("error", result)
                run.assert_not_called()

    def test_github_pull_request_tools_require_a_token_and_parse_the_api_shape(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_TOKEN", None)
            self.assertIn("error", server.list_github_pull_requests("org/repo"))
            self.assertIn("error", server.get_github_pull_request("org/repo", 1))

        def fake_response(payload, is_json=True):
            body = json.dumps(payload).encode() if is_json else payload.encode()
            cm = MagicMock()
            cm.read.return_value = body
            cm.__enter__.return_value = cm
            cm.__exit__.return_value = False
            return cm

        list_payload = [{
            "number": 7, "title": "Fix the thing", "user": {"login": "someone"},
            "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"ref": "fix-branch"},
            "updated_at": "2026-01-01T00:00:00Z", "html_url": "https://github.com/org/repo/pull/7",
        }]
        with patch.dict(os.environ, {"GITHUB_TOKEN": "t"}), patch("urllib.request.urlopen", return_value=fake_response(list_payload)):
            result = server.list_github_pull_requests("org/repo")
        self.assertEqual(result["pull_requests"][0]["number"], 7)
        self.assertEqual(result["pull_requests"][0]["author"], "someone")

        with patch.dict(os.environ, {"GITHUB_TOKEN": "t"}):
            self.assertIn("error", server.list_github_pull_requests("org/repo", state="bogus"))

        pr_payload = {
            "title": "Fix the thing", "user": {"login": "someone"}, "state": "open", "draft": False,
            "base": {"ref": "main"}, "head": {"ref": "fix-branch"}, "mergeable": True,
            "additions": 10, "deletions": 2, "changed_files": 1, "body": "does the fix",
            "html_url": "https://github.com/org/repo/pull/7",
        }
        comments_payload = [{"user": {"login": "reviewer"}, "path": "a.py", "line": 5, "body": "nit: typo"}]
        responses = [
            fake_response(pr_payload),
            fake_response("diff --git a/a.py b/a.py\n+added line\n", is_json=False),
            fake_response(comments_payload),
        ]
        with patch.dict(os.environ, {"GITHUB_TOKEN": "t"}), patch("urllib.request.urlopen", side_effect=responses):
            result = server.get_github_pull_request("org/repo", 7)
        self.assertEqual(result["title"], "Fix the thing")
        self.assertIn("added line", result["diff"])
        self.assertEqual(result["review_comments"][0]["author"], "reviewer")

    def test_overview_reports_configuration_flags_without_credentials(self):
        with patch.dict(
            os.environ,
            {
                "GOOGLE_API_KEY": "test-google-key",
                "GITHUB_TOKEN": "test-github-token",
                "EMAIL_ADDRESS": "test@example.invalid",
                "EMAIL_APP_PASSWORD": "test-email-password",
            },
        ):
            payload = server.api_overview(_request("/api/overview", authenticated=True), None)

        self.assertEqual(payload["runtime"], "online")
        self.assertTrue(payload["chat"]["configured"])
        self.assertTrue(payload["voice"]["configured"])
        self.assertTrue(payload["github"]["configured"])
        self.assertTrue(payload["email"]["configured"])
        serialized = repr(payload)
        for secret in ("test-google-key", "test-github-token", "test-email-password"):
            self.assertNotIn(secret, serialized)

    def test_overview_route_and_static_assets_are_registered(self):
        overview = next(route for route in server.app.routes if getattr(route, "path", None) == "/api/overview")
        dependencies = [dependency.call for dependency in overview.dependant.dependencies]
        self.assertIn(server.require_login, dependencies)

        static_mounts = [route for route in server.app.routes if getattr(route, "path", None) == "/static"]
        self.assertEqual(len(static_mounts), 1)
        root = Path(__file__).resolve().parents[1]
        self.assertTrue((root / "static" / "jarvis.css").is_file())
        self.assertTrue((root / "static" / "command_center.js").is_file())

    def test_staged_action_has_unpredictable_id_and_only_one_can_wait(self):
        first = server.stage_pending_action("send_email", {"to": "a@example.invalid"})
        second = server.stage_pending_action("run_shell_command", {"command": "id"})
        self.assertEqual(len(first["id"]), 32)
        self.assertNotIn("id", second)
        self.assertEqual(server.pending_action_snapshot()["id"], first["id"])

    def test_action_id_must_match_and_expired_actions_cannot_be_claimed(self):
        staged = server.stage_pending_action("send_email", {"to": "a@example.invalid"})
        with self.assertRaises(server.HTTPException) as mismatch:
            server.take_pending_action("0" * 32)
        self.assertEqual(mismatch.exception.status_code, 409)
        server.take_pending_action(staged["id"])
        server.conversation_store.finish_action(staged["id"], "rejected", "test complete")
        with patch.object(server, "PENDING_ACTION_TTL_SECONDS", -1):
            expired_staged = server.stage_pending_action("send_email", {"to": "expired@example.invalid"})
        with self.assertRaises(server.HTTPException) as expired:
            server.take_pending_action(expired_staged["id"])
        self.assertEqual(expired.exception.status_code, 410)

    def test_approval_actions_are_hidden_and_unclaimable_from_other_conversations(self):
        first_id, second_id = "a" * 32, "b" * 32
        staged = server.stage_pending_action("send_email", {"to": "a@example.invalid"}, first_id)
        self.assertIsNone(server.pending_action_snapshot(second_id))
        self.assertIsNone(
            server.api_pending_action(
                _request("/api/pending-action", authenticated=True, conversation_id=second_id), None
            )["action"]
        )
        with self.assertRaises(server.HTTPException) as hidden:
            server.take_pending_action(staged["id"], second_id)
        self.assertEqual(hidden.exception.status_code, 404)
        with self.assertRaises(server.HTTPException) as hidden_endpoint:
            server.api_approve_action(
                staged["id"], _request("/api/pending-action", authenticated=True, conversation_id=second_id), None
            )
        self.assertEqual(hidden_endpoint.exception.status_code, 404)
        self.assertEqual(server.take_pending_action(staged["id"], first_id)["id"], staged["id"])
        server.conversation_store.finish_action(staged["id"], "rejected", "test complete")

    def test_approval_endpoint_executes_only_matching_claimed_action(self):
        staged = server.stage_pending_action(
            "send_email", {"to": "a@example.invalid", "subject": "Hi", "body": "Hello"}
        )
        with patch.object(server.email_tools, "send_email") as send:
            response = server.api_approve_action(staged["id"], _request("/api/pending-action", authenticated=True), None)
        send.assert_called_once_with(to="a@example.invalid", subject="Hi", body="Hello")
        self.assertIn("Sent the email", response["message"])
        audit = server.api_actions(_request("/api/actions", authenticated=True), None)["actions"][0]
        self.assertEqual(audit["status"], "completed")
        self.assertEqual(len(audit["payload_sha256"]), 64)
        self.assertNotIn("body", repr(audit))
        with self.assertRaises(server.HTTPException):
            server.api_approve_action(staged["id"], _request("/api/pending-action", authenticated=True), None)

    def test_rejection_discards_without_executing(self):
        staged = server.stage_pending_action("run_shell_command", {"command": "touch /tmp/nope"})
        with patch.object(server.subprocess, "run") as run:
            result = server.api_reject_action(staged["id"], _request("/api/pending-action", authenticated=True), None)
        run.assert_not_called()
        self.assertIn("not executed", result["message"])
        self.assertIsNone(server.pending_action_snapshot())

    def test_chat_message_yes_does_not_approve_staged_action(self):
        staged = server.stage_pending_action("run_shell_command", {
            "command": "pwd", "reason": "check the current folder",
            "working_directory": str(Path(__file__).resolve().parents[1]),
            "argv": ["pwd"],
        })

        class _FakeStream:
            text_stream = iter(["A normal assistant reply."])

            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def get_final_message(self): return types.SimpleNamespace(stop_reason="end_turn", content=[])

        fake_messages = types.SimpleNamespace(stream=lambda **_kwargs: _FakeStream())
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-only-key"}), patch.object(
            server, "client", types.SimpleNamespace(messages=fake_messages)
        ), patch.object(
            server, "execute_pending_action"
        ) as execute:
            response = server.api_chat({"message": "yes"}, _request("/api/chat", authenticated=True), None)
            event_stream = response.body_iterator.ag_frame.f_locals["iterator"]
            chunks = list(event_stream)
        execute.assert_not_called()
        self.assertIsNotNone(server.pending_action_snapshot())
        self.assertTrue(any("A normal assistant reply." in chunk for chunk in chunks))

    def test_xai_chat_tool_call_uses_existing_broker_and_continues_stream(self):
        calls = [
            types.SimpleNamespace(
                type="function_call", call_id="call-1", name="read_recent_emails", arguments='{"n":1}',
                model_dump=lambda: {
                    "type": "function_call", "call_id": "call-1", "name": "read_recent_emails", "arguments": '{"n":1}'
                },
            )
        ]

        class FakeStream:
            def __init__(self, response, deltas=()):
                self.response = response
                self.deltas = deltas

            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __iter__(self):
                return iter([types.SimpleNamespace(type="response.output_text.delta", delta=text) for text in self.deltas])
            def get_final_response(self):
                return types.SimpleNamespace(output=self.response)

        class FakeResponses:
            def __init__(self):
                self.turn = 0
                self.second_input = None

            def stream(self, **kwargs):
                self.turn += 1
                if self.turn == 1:
                    return FakeStream(calls, ["Checking."])
                self.second_input = kwargs["input"]
                return FakeStream([], ["I found one message."])

        conversation_id = "c" * 32
        task = server.conversation_store.create_task(conversation_id, "Check email status")
        responses = FakeResponses()
        with patch.dict(os.environ, {"XAI_API_KEY": "test-xai-key"}), patch.object(
            server, "CHAT_PROVIDER", "xai"
        ), patch.object(server, "MODEL", "test-model"), patch.object(
            server.model_gateway, "make_xai_client", return_value=types.SimpleNamespace(responses=responses)
        ), patch.object(server, "run_tool", return_value={"messages": [{"subject": "Update"}]}) as run_tool:
            response = server.api_chat(
                {"message": "Check my email", "task_id": task["id"]},
                _request("/api/chat", authenticated=True, conversation_id=conversation_id),
                None,
            )
            event_stream = response.body_iterator.ag_frame.f_locals["iterator"]
            chunks = list(event_stream)

        run_tool.assert_called_once_with("read_recent_emails", {"n": 1}, conversation_id, task["id"])
        self.assertTrue(any("I found one message." in chunk for chunk in chunks))
        self.assertTrue(any('"done": true' in chunk for chunk in chunks))
        transcript = server.conversation_store.load(conversation_id)
        self.assertEqual(transcript[1]["content"][0]["type"], "xai_output_item")
        self.assertEqual(transcript[1]["content"][1]["text"], "Checking.")
        self.assertTrue(any(item.get("type") == "function_call" for item in responses.second_input))
        events = server.conversation_store.list_task_events(conversation_id, task["id"])
        self.assertEqual([item["type"] for item in events][-3:], [
            "user_message", "tool_invoked", "assistant_response"
        ])

    def test_provider_endpoint_lists_configured_chat_options_without_keys(self):
        with patch.dict(os.environ, {
            "ANTHROPIC_API_KEY": "anthropic-private",
            "XAI_API_KEY": "xai-private",
            "GOOGLE_API_KEY": "google-private",
            "XAI_MODEL": "grok-test",
        }):
            result = server.api_providers(None)
        providers = {item["id"]: item for item in result["providers"]}
        self.assertEqual(set(providers), {"anthropic", "xai", "gemini"})
        self.assertEqual(providers["xai"]["model"], "grok-test")
        self.assertNotIn("private", repr(result))

    def test_chat_compare_fans_out_to_configured_providers_and_reconciles(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "a", "GOOGLE_API_KEY": "g"}), patch.object(
            server.model_gateway, "compare",
            return_value={"answers": [{"provider": "anthropic", "name": "Anthropic", "model": "m", "text": "x"}],
                          "reconciliation": None},
        ) as fake_compare:
            result = server.api_chat_compare({"message": "what's 2+2?"}, None)
        fake_compare.assert_called_once()
        called_message, called_providers = fake_compare.call_args[0]
        self.assertEqual(called_message, "what's 2+2?")
        self.assertEqual(set(called_providers), {"anthropic", "xai", "gemini"})
        self.assertEqual(result["answers"][0]["provider"], "anthropic")

    def test_chat_compare_rejects_empty_or_oversized_messages(self):
        with self.assertRaises(server.HTTPException) as empty:
            server.api_chat_compare({"message": "   "}, None)
        self.assertEqual(empty.exception.status_code, 400)
        with self.assertRaises(server.HTTPException) as oversized:
            server.api_chat_compare({"message": "x" * (server.MAX_COMPARE_MESSAGE_CHARS + 1)}, None)
        self.assertEqual(oversized.exception.status_code, 400)

    def test_chat_compare_surfaces_a_no_providers_configured_error(self):
        with patch.object(server.model_gateway, "compare", return_value={"answers": [], "error": "none configured"}):
            with self.assertRaises(server.HTTPException) as exc:
                server.api_chat_compare({"message": "hi"}, None)
        self.assertEqual(exc.exception.status_code, 400)

    def test_task_routes_create_list_inspect_and_close_only_owned_tasks(self):
        first, second = "e" * 32, "f" * 32
        req = _request("/api/tasks", authenticated=True, conversation_id=first)
        with self.assertRaises(server.HTTPException) as invalid:
            server.api_create_task({"objective": " "}, req, None)
        self.assertEqual(invalid.exception.status_code, 400)

        created = server.api_create_task({"objective": "Inspect my project"}, req, None)["task"]
        self.assertEqual(created["status"], "active")
        self.assertEqual(server.api_tasks(req, None)["tasks"][0]["id"], created["id"])
        with self.assertRaises(server.HTTPException) as hidden:
            server.api_get_task(created["id"], _request("/api/tasks", authenticated=True, conversation_id=second), None)
        self.assertEqual(hidden.exception.status_code, 404)

        closed = server.api_set_task_status(
            created["id"], {"status": "completed"}, req, None
        )["task"]
        self.assertEqual(closed["status"], "completed")
        with self.assertRaises(server.HTTPException) as terminal:
            server.api_set_task_status(created["id"], {"status": "cancelled"}, req, None)
        self.assertEqual(terminal.exception.status_code, 409)
        history = server.api_get_task(created["id"], req, None)["events"]
        self.assertEqual(history[-1]["type"], "status_changed")
        with self.assertRaises(server.HTTPException) as malformed:
            server.api_set_task_status(created["id"], {"status": []}, req, None)
        self.assertEqual(malformed.exception.status_code, 400)

    def test_task_plan_api_persists_steps_and_enforces_evidence(self):
        req = _request("/api/tasks", authenticated=True)
        task = server.api_create_task({"objective": "Investigate a failing integration"}, req, None)["task"]
        plan = server.api_create_task_plan(task["id"], {"steps": [
            {"title": "Reproduce", "description": "Capture the error", "role": "debugger", "depends_on": []},
            {"title": "Fix and verify", "description": "Implement then test", "role": "developer", "depends_on": [0]},
        ]}, req, None)["steps"]
        self.assertEqual([step["status"] for step in plan], ["ready", "pending"])
        self.assertEqual(server.api_get_task(task["id"], req, None)["steps"][1]["depends_on"], [0])
        with self.assertRaises(server.HTTPException) as dependency:
            server.api_set_task_step_status(task["id"], plan[1]["id"], {"status": "in_progress"}, req, None)
        self.assertEqual(dependency.exception.status_code, 409)
        started = server.api_set_task_step_status(
            task["id"], plan[0]["id"], {"status": "in_progress"}, req, None
        )["step"]
        self.assertEqual(started["status"], "in_progress")
        with self.assertRaises(server.HTTPException) as missing_evidence:
            server.api_set_task_step_status(
                task["id"], plan[0]["id"], {"status": "completed"}, req, None
            )
        self.assertEqual(missing_evidence.exception.status_code, 409)
        server.api_set_task_step_status(
            task["id"], plan[0]["id"],
            {"status": "completed", "evidence": "Observed the same error in two runs."}, req, None,
        )
        ready = server.api_get_task(task["id"], req, None)["steps"][1]
        self.assertEqual(ready["status"], "ready")

    def test_model_plan_tool_records_only_a_tracked_task_plan(self):
        task = server.conversation_store.create_task("legacy", "Inspect and fix this project")
        result = server.run_tool("record_task_plan", {"steps": [
            {"title": "Inspect", "description": "Read project entry points", "role": "architect", "depends_on": []},
        ]}, "legacy", task["id"])
        self.assertEqual(result["status"], "plan_saved")
        self.assertEqual(result["steps"][0]["status"], "ready")
        self.assertNotIn("created_at", result["steps"][0])
        rejected = server.run_tool("record_task_plan", {"steps": []}, "legacy", None)
        self.assertIn("error", rejected)

    def test_task_approval_is_tracked_and_cancellation_withdraws_pending_action(self):
        conversation_id = "1" * 32
        request = _request("/api/tasks", authenticated=True, conversation_id=conversation_id)
        task = server.conversation_store.create_task(conversation_id, "Send project update")
        staged = server.stage_pending_action(
            "send_email", {"to": "a@example.invalid"}, conversation_id, task["id"]
        )
        server.conversation_store.set_task_status(conversation_id, task["id"], "waiting_for_user")
        self.assertEqual(server.pending_action_snapshot(conversation_id)["task_id"], task["id"])
        with patch.object(server.email_tools, "send_email") as send:
            server.api_reject_action(
                staged["id"], _request("/api/pending-action", authenticated=True, conversation_id=conversation_id), None
            )
        send.assert_not_called()
        self.assertEqual(server.conversation_store.get_task(conversation_id, task["id"])["status"], "active")
        events = server.conversation_store.list_task_events(conversation_id, task["id"])
        self.assertIn("approval_rejected", [event["type"] for event in events])

        server.stage_pending_action(
            "send_email", {"to": "b@example.invalid"}, conversation_id, task["id"]
        )
        server.conversation_store.set_task_status(conversation_id, task["id"], "waiting_for_user")
        closed = server.api_set_task_status(task["id"], {"status": "cancelled"}, request, None)["task"]
        self.assertEqual(closed["status"], "cancelled")
        self.assertIsNone(server.pending_action_snapshot(conversation_id))
        events = server.conversation_store.list_task_events(conversation_id, task["id"])
        self.assertIn("approval_withdrawn", [event["type"] for event in events])

    def test_task_chat_staged_email_waits_for_explicit_review(self):
        conversation_id = "2" * 32
        task = server.conversation_store.create_task(conversation_id, "Send a project update")
        call = types.SimpleNamespace(
            type="function_call", call_id="email-call", name="send_email",
            arguments='{"to":"a@example.invalid","subject":"Update","body":"Ready"}',
            model_dump=lambda: {
                "type": "function_call", "call_id": "email-call", "name": "send_email",
                "arguments": '{"to":"a@example.invalid","subject":"Update","body":"Ready"}',
            },
        )

        class FakeStream:
            def __init__(self, output): self.output = output
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __iter__(self): return iter([])
            def get_final_response(self): return types.SimpleNamespace(output=self.output)

        class FakeResponses:
            def __init__(self): self.turn = 0
            def stream(self, **_kwargs):
                self.turn += 1
                return FakeStream([call] if self.turn == 1 else [])

        with patch.dict(os.environ, {"XAI_API_KEY": "test-xai-key"}), patch.object(
            server, "CHAT_PROVIDER", "xai"
        ), patch.object(server, "MODEL", "test-model"), patch.object(
            server.model_gateway, "make_xai_client", return_value=types.SimpleNamespace(responses=FakeResponses())
        ):
            response = server.api_chat(
                {"message": "Send this update", "provider": "xai", "task_id": task["id"]},
                _request("/api/chat", authenticated=True, conversation_id=conversation_id),
                None,
            )
            event_stream = response.body_iterator.ag_frame.f_locals["iterator"]
            list(event_stream)

        action = server.pending_action_snapshot(conversation_id)
        self.assertEqual(action["type"], "send_email")
        self.assertEqual(action["task_id"], task["id"])
        self.assertEqual(server.conversation_store.get_task(conversation_id, task["id"])["status"], "waiting_for_user")
        self.assertIn(
            "approval_requested",
            [event["type"] for event in server.conversation_store.list_task_events(conversation_id, task["id"])],
        )
        server.api_reject_action(
            action["id"], _request("/api/pending-action", authenticated=True, conversation_id=conversation_id), None
        )

    def test_gemini_chat_tool_call_uses_existing_broker_and_continues(self):
        call = {"type": "function_call", "id": "g-call", "name": "read_recent_emails", "arguments": {"n": 1}}

        class FakeInteractions:
            def __init__(self):
                self.turn = 0
                self.second_input = None

            def create(self, **kwargs):
                self.turn += 1
                if self.turn == 1:
                    steps = [call]
                    events = [
                        types.SimpleNamespace(event_type="step.delta", delta=types.SimpleNamespace(type="text", text="Checking.")),
                        types.SimpleNamespace(event_type="interaction.completed", interaction=types.SimpleNamespace(steps=steps)),
                    ]
                else:
                    self.second_input = kwargs["input"]
                    events = [
                        types.SimpleNamespace(event_type="step.delta", delta=types.SimpleNamespace(type="text", text="One message.")),
                        types.SimpleNamespace(event_type="interaction.completed", interaction=types.SimpleNamespace(steps=[{"type": "model_output", "text": "One message."}])),
                    ]
                return events

        interactions = FakeInteractions()
        conversation_id = "d" * 32
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "test-google-key"}), patch.object(
            server, "CHAT_PROVIDER", "gemini"
        ), patch.object(server, "MODEL", "gemini-test"), patch.object(
            server.model_gateway, "make_gemini_client", return_value=types.SimpleNamespace(interactions=interactions)
        ), patch.object(server, "run_tool", return_value={"messages": [{"subject": "Update"}]}) as run_tool:
            response = server.api_chat(
                {"message": "Check my email", "provider": "gemini"},
                _request("/api/chat", authenticated=True, conversation_id=conversation_id),
                None,
            )
            event_stream = response.body_iterator.ag_frame.f_locals["iterator"]
            chunks = list(event_stream)

        run_tool.assert_called_once_with("read_recent_emails", {"n": 1}, conversation_id, None)
        self.assertTrue(any("One message." in chunk for chunk in chunks))
        self.assertTrue(any(item.get("type") == "function_result" for item in interactions.second_input))

    def test_approval_routes_require_authentication_and_chat_has_explicit_card(self):
        paths = {getattr(route, "path", None): route for route in server.app.routes}
        for path in ("/api/pending-action", "/api/pending-action/{action_id}/approve", "/api/pending-action/{action_id}/reject"):
            deps = [dependency.call for dependency in paths[path].dependant.dependencies]
            self.assertIn(server.require_login, deps)
        for path in ("/api/tasks", "/api/tasks/{task_id}", "/api/tasks/{task_id}/status"):
            deps = [dependency.call for dependency in paths[path].dependant.dependencies]
            self.assertIn(server.require_login, deps)
        page = server.chat_page(_request("/chat", authenticated=True))
        self.assertIn('id="approval-card"', page)
        self.assertIn("refreshPendingAction", page)
        self.assertNotIn("CONFIRM_RE", page)

    def test_command_policy_rejects_shell_syntax_and_unapproved_programs(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            with patch.dict(os.environ, {"JARVIS_PROJECT_ROOTS": project}):
                for command in (
                    "git status; touch /tmp/not-allowed",
                    "python -c 'print(1)'",
                    "/bin/bash -c id",
                    "git clean -fd",
                    "cat /etc/passwd",
                    "rg token /etc",
                    "git diff --no-index /etc/passwd /etc/group",
                    "pytest /tmp/test_hostile.py",
                ):
                    with self.subTest(command=command):
                        with self.assertRaises(server.shell_policy.CommandPolicyError):
                            server.shell_policy.prepare_command(command)
                with self.assertRaises(server.shell_policy.CommandPolicyError):
                    server.shell_policy.prepare_command("git status", "../")

    def test_command_policy_rejects_project_supplied_executable_shims(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            Path(project, ".git").mkdir()
            shim = Path(project, "git")
            shim.write_text("#!/bin/sh\nexit 0\n")
            shim.chmod(0o755)
            with patch.dict(
                os.environ,
                {"JARVIS_PROJECT_ROOTS": project, "PATH": project + os.pathsep + os.environ["PATH"]},
            ):
                with self.assertRaises(server.shell_policy.CommandPolicyError):
                    server.shell_policy.prepare_command("git status")

    def test_conversation_store_imports_legacy_history_and_separates_sessions(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-store-") as temp:
            root = Path(temp)
            legacy_file = root / "legacy.json"
            tool_history = [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": [{"type": "tool_use", "name": "read_only"}]},
            ]
            legacy_file.write_text(json.dumps(tool_history))
            database_file = root / "jarvis.sqlite3"
            store = ConversationStore(database_file, legacy_file, max_messages=10)
            self.assertEqual(stat.S_IMODE(database_file.stat().st_mode), 0o600)
            old_session = store.claim_for_session()
            new_session = store.claim_for_session()
            self.assertEqual(old_session, "legacy")
            self.assertNotEqual(new_session, old_session)
            self.assertEqual(store.load(old_session), tool_history)

            store.append(old_session, "assistant", "new response")
            restarted = ConversationStore(database_file, legacy_file, max_messages=10)
            self.assertEqual(restarted.load(old_session)[-1]["content"], "new response")
            self.assertEqual(restarted.load(new_session), [])
            self.assertEqual(json.loads(legacy_file.read_text()), tool_history)

    def test_history_endpoint_isolated_by_signed_session_conversation(self):
        first_id = "a" * 32
        second_id = "b" * 32
        server.conversation_store.append(first_id, "user", "private first session")
        server.conversation_store.append(second_id, "user", "private second session")
        first = server.api_history(_request("/api/history", authenticated=True, conversation_id=first_id), None)
        second = server.api_history(_request("/api/history", authenticated=True, conversation_id=second_id), None)
        self.assertEqual(first["history"], [{"role": "user", "text": "private first session"}])
        self.assertEqual(second["history"], [{"role": "user", "text": "private second session"}])


    def test_command_policy_runs_argv_without_shell_or_provider_credentials(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            with patch.dict(
                os.environ,
                {"JARVIS_PROJECT_ROOTS": project, "ANTHROPIC_API_KEY": "must-not-leak"},
            ):
                prepared = server.shell_policy.prepare_command("pwd")
                result = server.shell_policy.execute_prepared(prepared)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "/workspace")
        self.assertEqual(prepared["cwd"], project)
        self.assertNotIn("ANTHROPIC_API_KEY", prepared["env"])

    def test_approved_test_code_is_refused_when_seccomp_is_unavailable(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            with patch.dict(os.environ, {"JARVIS_PROJECT_ROOTS": project}):
                prepared = server.shell_policy.prepare_command("python -m pytest")
                with patch.object(server.shell_policy.linux_sandbox, "_seccomp_available", return_value=False):
                    with patch.object(server.shell_policy.linux_sandbox.subprocess, "Popen") as process:
                        with self.assertRaises(server.shell_policy.linux_sandbox.SandboxUnavailable):
                            server.shell_policy.execute_prepared(prepared)
        process.assert_not_called()

    def test_sensitive_environment_file_is_hidden_from_sandbox_commands(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            Path(project, ".env.local").write_text("DO_NOT_REVEAL=secret-value")
            with patch.dict(os.environ, {"JARVIS_PROJECT_ROOTS": project}):
                prepared = server.shell_policy.prepare_command("cat .env.local")
                result = server.shell_policy.execute_prepared(prepared)
        self.assertEqual(result["exit_code"], 0)
        self.assertNotIn("secret-value", result["output"])

    def test_read_only_project_commands_run_inside_bubblewrap(self):
        # Use a disposable repo, not the live ~/jarvis checkout: the latter
        # is a moving target under active development/test runs and can
        # transiently show unrelated noise in `git status`.
        with tempfile.TemporaryDirectory(prefix="jarvis-sandbox-project-") as directory:
            project_root = Path(directory)
            subprocess.run(["git", "init", "-q", "-b", "main", str(project_root)], check=True)
            subprocess.run(["git", "-C", str(project_root), "config", "user.name", "JARVIS tests"], check=True)
            subprocess.run(["git", "-C", str(project_root), "config", "user.email", "jarvis-tests@example.invalid"], check=True)
            (project_root / "committed.py").write_text("print('committed')\n")
            subprocess.run(["git", "-C", str(project_root), "add", "committed.py"], check=True)
            subprocess.run(["git", "-C", str(project_root), "commit", "-qm", "baseline"], check=True)
            (project_root / "untracked.py").write_text("print('untracked')\n")

            with patch.dict(os.environ, {"JARVIS_PROJECT_ROOTS": str(project_root)}):
                prepared = server.shell_policy.prepare_command("git status --short")
                result = server.shell_policy.execute_prepared(prepared)
        self.assertEqual(result["exit_code"], 0, result["output"])
        self.assertIn("untracked.py", result["output"])

    def test_read_only_sandbox_cannot_write_into_the_project(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-project-") as project:
            target = Path(project, "should-not-exist.txt")
            prepared = {
                "argv": ["/usr/bin/touch", str(target)],
                "cwd": project,
                "project_root": project,
                "env": server.shell_policy.safe_environment(),
                "requires_network_isolation": False,
            }
            result = server.shell_policy.linux_sandbox.execute_prepared(prepared, timeout=10)
        self.assertNotEqual(result["exit_code"], 0)
        self.assertFalse(target.exists())

    def test_shell_tool_stages_validated_argv_and_rejects_invalid_input(self):
        with patch.dict(os.environ, {"JARVIS_PROJECT_ROOTS": str(Path(__file__).resolve().parents[1])}):
            staged = server.run_tool("run_shell_command", {"command": "git status --short"})
            self.assertEqual(staged["status"], "staged_not_run")
            self.assertEqual(staged["argv"][:2], ["git", "status"])
            rejected = server.run_tool("run_shell_command", {"command": "git status && pwd"})
        self.assertIn("error", rejected)


if __name__ == "__main__":
    unittest.main()
