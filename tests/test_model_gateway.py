"""Tests for the provider configuration boundary (no network/API calls)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import model_gateway


class ProviderRegistryTests(unittest.TestCase):
    def test_registry_has_required_providers_without_claiming_unverified_features(self):
        self.assertIn("xai", model_gateway.PROVIDER_REGISTRY)
        self.assertIn("gemini", model_gateway.PROVIDER_REGISTRY)
        self.assertEqual(model_gateway.PROVIDER_REGISTRY["xai"].capabilities, frozenset())
        self.assertEqual(model_gateway.PROVIDER_REGISTRY["gemini"].capabilities, frozenset())

    def test_status_reports_only_presence_not_credential_values(self):
        secret = "never-return-this-value"
        status = model_gateway.provider_status({"XAI_API_KEY": secret, "GEMINI_MODEL": "configured-model"})
        by_id = {provider["id"]: provider for provider in status}
        self.assertTrue(by_id["xai"]["configured"])
        self.assertFalse(by_id["gemini"]["configured"])
        self.assertEqual(by_id["gemini"]["model"], "configured-model")
        self.assertNotIn(secret, repr(status))

    def test_resolver_requires_known_provider_and_configured_key(self):
        with self.assertRaises(ValueError):
            model_gateway.resolve_provider("unknown", {})
        with self.assertRaisesRegex(RuntimeError, "XAI_API_KEY"):
            model_gateway.resolve_provider("xai", {})
        descriptor = model_gateway.resolve_provider("xai", {"XAI_API_KEY": "secret"})
        self.assertEqual(descriptor.provider_id, "xai")
        self.assertNotIn("secret", repr(descriptor))

    def test_tool_schema_and_transcript_are_normalized_for_responses_api(self):
        tools = [{
            "name": "lookup", "description": "read", "input_schema": {
                "type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]
            }
        }]
        self.assertEqual(model_gateway.xai_tools(tools)[0]["parameters"], tools[0]["input_schema"])
        messages = [
            {"role": "user", "content": "find it"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "lookup", "input": {"q": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "found"}]},
        ]
        normalized = model_gateway.xai_input(messages)
        self.assertEqual(normalized[0], {"role": "user", "content": "find it"})
        self.assertEqual(normalized[1]["type"], "function_call")
        self.assertEqual(normalized[1]["arguments"], '{"q": "x"}')
        self.assertEqual(normalized[2], {"type": "function_call_output", "call_id": "c1", "output": "found"})
        provider_turn = [{"role": "assistant", "content": [
            {"type": "xai_output_item", "item": {"type": "reasoning", "encrypted_content": "opaque"}},
            {"type": "tool_use", "id": "c1", "name": "lookup", "input": {"q": "x"}},
        ]}]
        self.assertEqual(model_gateway.xai_input(provider_turn), [{"type": "reasoning", "encrypted_content": "opaque"}])
        anthropic_turn = model_gateway.anthropic_input(provider_turn)
        self.assertEqual(anthropic_turn[0]["content"], [{
            "type": "tool_use", "id": "c1", "name": "lookup", "input": {"q": "x"}
        }])

    def test_xai_stream_normalizes_text_and_tool_call(self):
        class FakeStream:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                return iter([SimpleNamespace(type="response.output_text.delta", delta="hello")])

            def get_final_response(self):
                call = SimpleNamespace(
                    type="function_call", call_id="c1", name="lookup", arguments='{"q":"x"}',
                    model_dump=lambda: {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": '{"q":"x"}'},
                )
                return SimpleNamespace(output=[call])

        class FakeResponses:
            def __init__(self):
                self.kwargs = None

            def stream(self, **kwargs):
                self.kwargs = kwargs
                return FakeStream()

        responses = FakeResponses()
        events = list(model_gateway.stream_xai_turn(
            client=SimpleNamespace(responses=responses), model="test-model", system="rules",
            messages=[{"role": "user", "content": "go"}], tools=[]
        ))
        self.assertEqual(events[0], {"type": "text_delta", "text": "hello"})
        self.assertEqual(events[1]["tool_calls"], [{"id": "c1", "name": "lookup", "input": {"q": "x"}}])
        self.assertEqual(events[1]["response_items"][0]["type"], "function_call")
        self.assertEqual(responses.kwargs["instructions"], "rules")
        self.assertIs(responses.kwargs["store"], False)

    def test_gemini_transcript_converts_tool_history_and_raw_steps(self):
        prior = [
            {"role": "user", "content": "look it up"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "g1", "name": "lookup", "input": {"q": "one"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "g1", "content": '{"value": 1}'},
            ]},
        ]
        steps = model_gateway.gemini_input(prior)
        self.assertEqual(steps, [
            {"type": "user_input", "text": "look it up"},
            {"type": "function_call", "id": "g1", "name": "lookup", "arguments": {"q": "one"}},
            {"type": "function_result", "call_id": "g1", "name": "lookup", "result": {"value": 1}},
        ])
        raw = {"type": "thought", "content": {"text": "opaque"}}
        self.assertEqual(model_gateway.gemini_input([
            {"role": "assistant", "content": [{"type": "gemini_output_step", "step": raw}]}
        ]), [raw])

    def test_gemini_stream_normalizes_text_function_calls_and_usage_steps(self):
        call = {
            "type": "function_call", "id": "g1", "name": "lookup", "arguments": {"q": "one"}
        }
        class FakeInteractions:
            def __init__(self):
                self.kwargs = None

            def create(self, **kwargs):
                self.kwargs = kwargs
                interaction = SimpleNamespace(steps=[call])
                return [
                    SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="Hello")),
                    SimpleNamespace(event_type="interaction.completed", interaction=interaction),
                ]

        interactions = FakeInteractions()
        events = list(model_gateway.stream_gemini_turn(
            client=SimpleNamespace(interactions=interactions), model="gemini-test", system="rules",
            messages=[{"role": "user", "content": "go"}], tools=[]
        ))
        self.assertEqual(events[0], {"type": "text_delta", "text": "Hello"})
        self.assertEqual(events[1]["tool_calls"], [{"id": "g1", "name": "lookup", "input": {"q": "one"}}])
        self.assertIs(interactions.kwargs["store"], False)
        self.assertIs(interactions.kwargs["stream"], True)


class CompareTests(unittest.TestCase):
    ENV = {"ANTHROPIC_API_KEY": "a", "XAI_API_KEY": "x", "GOOGLE_API_KEY": "g"}

    def test_compare_skips_unconfigured_providers_and_runs_the_rest(self):
        env = {"XAI_API_KEY": "x"}  # only xai configured
        fake_xai = unittest.mock.Mock(return_value="xai answer")
        with patch.dict(model_gateway.COMPARE_CALLERS, {"xai": fake_xai}):
            result = model_gateway.compare("question", ["anthropic", "xai", "gemini"], environ=env)
        fake_xai.assert_called_once()
        self.assertEqual(len(result["answers"]), 1)
        self.assertEqual(result["answers"][0]["provider"], "xai")
        self.assertEqual(result["answers"][0]["text"], "xai answer")
        self.assertIsNone(result["reconciliation"])  # only one answer -- nothing to reconcile

    def test_compare_returns_an_error_when_nothing_is_configured(self):
        result = model_gateway.compare("question", ["anthropic"], environ={})
        self.assertEqual(result["answers"], [])
        self.assertIn("error", result)

    def test_compare_records_a_per_provider_failure_without_losing_the_others(self):
        fakes = {
            "anthropic": unittest.mock.Mock(return_value="claude answer"),
            "xai": unittest.mock.Mock(side_effect=RuntimeError("boom")),
        }
        with patch.dict(model_gateway.COMPARE_CALLERS, fakes):
            result = model_gateway.compare("question", ["anthropic", "xai"], environ=self.ENV)
        by_provider = {a["provider"]: a for a in result["answers"]}
        self.assertEqual(by_provider["anthropic"]["text"], "claude answer")
        self.assertIn("boom", by_provider["xai"]["error"])
        self.assertIsNone(result["reconciliation"])  # only one successful answer

    def test_compare_reconciles_two_or_more_successful_answers(self):
        def fake_claude(prompt, model=None):
            if "reconciling answers" in prompt:
                return "AGREE: both say the sky is blue."
            return "the sky is blue"

        fakes = {
            "anthropic": unittest.mock.Mock(side_effect=fake_claude),
            "gemini": unittest.mock.Mock(return_value="the sky appears blue"),
        }
        with patch.dict(model_gateway.COMPARE_CALLERS, fakes):
            result = model_gateway.compare("why is the sky blue?", ["anthropic", "gemini"], environ=self.ENV)
        self.assertEqual(len(result["answers"]), 2)
        self.assertEqual(result["reconciliation"]["verdict"], "AGREE")
        self.assertIn("blue", result["reconciliation"]["summary"])

    def test_compare_reconciliation_failure_does_not_drop_the_answers(self):
        # configured[0] (the reconciler) is "anthropic" for this provider
        # order, so its first call is its own answer and its second call
        # is the reconciliation pass.
        fakes = {
            "anthropic": unittest.mock.Mock(side_effect=["answer one", RuntimeError("reconciler down")]),
            "gemini": unittest.mock.Mock(return_value="answer two"),
        }
        with patch.dict(model_gateway.COMPARE_CALLERS, fakes):
            result = model_gateway.compare("q", ["anthropic", "gemini"], environ=self.ENV)
        self.assertEqual(len(result["answers"]), 2)
        self.assertIn("error", result["reconciliation"])


if __name__ == "__main__":
    unittest.main()
