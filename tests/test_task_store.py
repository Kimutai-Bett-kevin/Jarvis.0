"""Durable task lifecycle and event-log tests."""

import tempfile
import time
import unittest
from pathlib import Path

from conversation_store import ConversationStore


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-task-test-")
        root = Path(self.temp.name)
        self.database = root / "jarvis.sqlite3"
        self.legacy = root / "legacy.json"
        self.store = ConversationStore(self.database, self.legacy)
        self.owner = "a" * 32
        self.other = "b" * 32
        self.store.ensure_conversation(self.owner)
        self.store.ensure_conversation(self.other)

    def tearDown(self):
        self.temp.cleanup()

    def test_task_and_event_history_persist_and_are_conversation_scoped(self):
        task = self.store.create_task(self.owner, "Inspect the repository")
        self.store.append_task_event(self.owner, task["id"], "user_message", {"provider": "xai"})
        loaded = self.store.get_task(self.owner, task["id"])
        self.assertEqual(loaded["objective"], "Inspect the repository")
        self.assertEqual(loaded["status"], "active")
        self.assertEqual(len(self.store.list_tasks(self.owner)), 1)
        self.assertEqual(self.store.list_tasks(self.other), [])
        self.assertIsNone(self.store.get_task(self.other, task["id"]))
        events = self.store.list_task_events(self.owner, task["id"])
        self.assertEqual([event["type"] for event in events], ["task_created", "user_message"])
        self.assertEqual(events[1]["payload"], {"provider": "xai"})
        self.assertIsNone(self.store.list_task_events(self.other, task["id"]))
        reopened = ConversationStore(self.database, self.legacy)
        self.assertEqual(reopened.get_task(self.owner, task["id"])["objective"], "Inspect the repository")
        self.assertEqual(len(reopened.list_task_events(self.owner, task["id"])), 2)

    def test_status_transitions_are_recorded_and_terminal_states_cannot_reopen(self):
        task = self.store.create_task(self.owner, "Prepare a change")
        waiting = self.store.set_task_status(self.owner, task["id"], "waiting_for_user")
        self.assertEqual(waiting["status"], "waiting_for_user")
        active = self.store.set_task_status(self.owner, task["id"], "active")
        self.assertEqual(active["status"], "active")
        completed = self.store.set_task_status(self.owner, task["id"], "completed")
        self.assertEqual(completed["status"], "completed")
        with self.assertRaises(ValueError):
            self.store.set_task_status(self.owner, task["id"], "active")
        self.assertEqual(self.store.list_task_events(self.owner, task["id"])[-1]["payload"], {
            "from": "active", "to": "completed"
        })

    def test_invalid_objectives_and_cross_conversation_mutations_fail(self):
        with self.assertRaises(ValueError):
            self.store.create_task(self.owner, "  ")
        task = self.store.create_task(self.owner, "A task")
        self.assertFalse(self.store.append_task_event(self.other, task["id"], "nope", {}))
        self.assertIsNone(self.store.set_task_status(self.other, task["id"], "completed"))

    def test_project_registry_and_task_binding_are_durable_and_audited(self):
        project_root = Path(self.temp.name) / "project"
        project_root.mkdir()
        project = self.store.upsert_project("Example", project_root, {"languages": ["Python"]})
        same_project = self.store.upsert_project("Example", project_root, {"languages": ["Python"]})
        self.assertEqual(project["id"], same_project["id"])
        task = self.store.create_task(self.owner, "Review project", project["id"])
        self.assertEqual(task["project_id"], project["id"])
        self.assertEqual(self.store.get_project(project["id"])["root_path"], str(project_root.resolve()))

        another_root = Path(self.temp.name) / "another"
        another_root.mkdir()
        another = self.store.upsert_project("Another", another_root, {})
        changed = self.store.set_task_project(self.owner, task["id"], another["id"])
        self.assertEqual(changed["project_id"], another["id"])
        event = self.store.list_task_events(self.owner, task["id"])[-1]
        self.assertEqual(event["type"], "project_changed")
        self.assertEqual(event["payload"], {"from": project["id"], "to": another["id"]})
        self.assertIsNone(self.store.set_task_project(self.other, task["id"], None))
        self.store.set_task_status(self.owner, task["id"], "completed")
        with self.assertRaises(ValueError):
            self.store.set_task_project(self.owner, task["id"], None)

    def test_task_cannot_bind_to_unknown_project(self):
        with self.assertRaises(ValueError):
            self.store.create_task(self.owner, "Untrusted project", "f" * 32)

    def test_approval_actions_survive_restart_and_are_claimed_once(self):
        task = self.store.create_task(self.owner, "Send approved update")
        action_id = "c" * 32
        payload = {"to": "person@example.invalid", "subject": "Status", "body": "Ready"}
        action = self.store.stage_action(action_id, self.owner, task["id"], "send_email", payload, time.time() + 60)
        self.assertEqual(action["status"], "pending")
        self.assertEqual(len(action["payload_sha256"]), 64)

        reopened = ConversationStore(self.database, self.legacy)
        pending = reopened.current_action(self.owner)
        self.assertEqual(pending["id"], action_id)
        self.assertEqual(pending["payload"], payload)
        state, claimed = reopened.claim_action(action_id, self.owner)
        self.assertEqual(state, "claimed")
        self.assertEqual(claimed["status"], "executing")
        state, second_claim = reopened.claim_action(action_id, self.owner)
        self.assertEqual((state, second_claim), ("stale", None))

        restarted = ConversationStore(self.database, self.legacy)
        interrupted = restarted.current_action(self.owner)
        self.assertEqual(interrupted["status"], "indeterminate")
        self.assertIn("restarted", interrupted["result_summary"])
        self.assertEqual(restarted.list_task_events(self.owner, task["id"])[-1]["type"], "approval_indeterminate")
        self.assertEqual(restarted.claim_action(action_id, self.owner)[0], "stale")

    def test_only_one_pending_action_exists_and_withdrawal_is_auditable(self):
        task = self.store.create_task(self.owner, "Review draft")
        first = self.store.stage_action("d" * 32, self.owner, task["id"], "send_email", {"body": "one"}, time.time() + 60)
        second = self.store.stage_action("e" * 32, self.other, None, "send_email", {"body": "two"}, time.time() + 60)
        self.assertIsNone(second)
        withdrawn = self.store.withdraw_actions_for_task(self.owner, task["id"])
        self.assertEqual(withdrawn, [first["id"]])
        self.assertIsNone(self.store.current_action(self.owner))
        self.assertEqual(self.store.list_actions(self.owner)[0]["status"], "withdrawn")

    def test_action_payload_integrity_failure_prevents_claim(self):
        action_id = "9" * 32
        self.store.stage_action(action_id, self.owner, None, "send_email", {"body": "approved"}, time.time() + 60)
        with self.store._connection() as conn:
            conn.execute("UPDATE actions SET payload_json=? WHERE id=?", ('{"body":"changed"}', action_id))
        state, action = self.store.claim_action(action_id, self.owner)
        self.assertEqual((state, action), ("tampered", None))
        self.assertEqual(self.store.list_actions(self.owner)[0]["status"], "failed")

    def test_task_plan_dependencies_gate_progress_and_require_completion_evidence(self):
        task = self.store.create_task(self.owner, "Investigate and fix a bug")
        steps = self.store.create_task_plan(self.owner, task["id"], [
            {"title": "Reproduce the failure", "description": "Capture a repeatable case", "role": "debugger", "depends_on": []},
            {"title": "Implement the fix", "description": "Change the responsible code", "role": "developer", "depends_on": [0]},
            {"title": "Run regression checks", "description": "Verify behavior", "role": "tester", "depends_on": [0, 1]},
        ])
        self.assertEqual([step["status"] for step in steps], ["ready", "pending", "pending"])
        with self.assertRaises(ValueError):
            self.store.transition_task_step(self.owner, task["id"], steps[1]["id"], "in_progress")
        with self.assertRaises(ValueError):
            self.store.set_task_status(self.owner, task["id"], "completed")

        self.store.transition_task_step(self.owner, task["id"], steps[0]["id"], "in_progress")
        with self.assertRaises(ValueError):
            self.store.transition_task_step(self.owner, task["id"], steps[0]["id"], "completed")
        completed_first = self.store.transition_task_step(
            self.owner, task["id"], steps[0]["id"], "completed", "Reproduced twice with the same stack trace."
        )
        self.assertEqual(completed_first["status"], "completed")
        steps = self.store.list_task_steps(self.owner, task["id"])
        self.assertEqual(steps[1]["status"], "ready")
        self.store.transition_task_step(self.owner, task["id"], steps[1]["id"], "in_progress")
        self.store.transition_task_step(self.owner, task["id"], steps[1]["id"], "completed", "Fixed the identified branch.")
        steps = self.store.list_task_steps(self.owner, task["id"])
        self.assertEqual(steps[2]["status"], "ready")
        self.store.transition_task_step(self.owner, task["id"], steps[2]["id"], "in_progress")
        with self.assertRaises(ValueError):
            self.store.create_task_plan(self.owner, task["id"], [
                {"title": "Replace active plan", "description": "No", "role": "architect", "depends_on": []},
            ])
        self.store.transition_task_step(self.owner, task["id"], steps[2]["id"], "completed", "Regression test passed.")
        self.assertEqual(self.store.set_task_status(self.owner, task["id"], "completed")["status"], "completed")
        event_types = [event["type"] for event in self.store.list_task_events(self.owner, task["id"])]
        self.assertIn("plan_created", event_types)
        self.assertEqual(event_types.count("step_ready"), 2)

    def test_invalid_and_cross_conversation_task_plans_are_rejected(self):
        task = self.store.create_task(self.owner, "A plan")
        with self.assertRaises(ValueError):
            self.store.create_task_plan(self.other, task["id"], [])
        with self.assertRaises(ValueError):
            self.store.create_task_plan(self.owner, task["id"], [
                {"title": "Cycle", "description": "bad edge", "role": "architect", "depends_on": [0]},
            ])
        with self.assertRaises(ValueError):
            self.store.create_task_plan(self.owner, task["id"], [
                {"title": "Malformed dependency", "description": "bad type", "role": "architect", "depends_on": [[0]]},
            ])


if __name__ == "__main__":
    unittest.main()
