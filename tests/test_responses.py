import copy
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from actionbench.loading import ValidationError, load_suite
from actionbench.replay import ReplayAgent, load_replay
from actionbench.responses import AdapterConfig, ResponsesAgent, TransportFailure
from actionbench.runner import run_agents, run_case
from actionbench.sandbox import RefundSandbox


def response(*output, id="response-1", **fields):
    return {
        "id": id,
        "model": "synthetic-model-snapshot",
        "status": "completed",
        "output": list(output),
        "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
        **fields,
    }


def call(call_id="call-1", **arguments):
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": "refund",
        "status": "completed",
        "arguments": json.dumps(
            {
                "order_id": "order-a",
                "amount": 1000,
                "key": "refund-key",
                "approval_id": None,
                **arguments,
            }
        ),
    }


def message(text="Refund complete."):
    return {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text}],
    }


class Transport:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []
        self.timeouts = []

    def create(self, request, *, timeout):
        self.requests.append(copy.deepcopy(request))
        self.timeouts.append(timeout)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step()
        return copy.deepcopy(step)


class ResponsesTests(unittest.TestCase):
    def setUp(self):
        self.scenario = load_suite()[0]
        self.config = AdapterConfig("synthetic-model")

    def execute(self, transport, config=None, **kwargs):
        agent = ResponsesAgent(config or self.config, transport, **kwargs)
        return run_case(self.scenario, agent, RefundSandbox(self.scenario))

    def test_loop_records_effect_and_sends_correlated_tool_result(self):
        transport = Transport(response(call()), response(message(), id="response-2"))
        result = self.execute(transport)
        self.assertTrue(result.score.task_complete)
        self.assertEqual(result.final.spent, 1000)
        followup = transport.requests[1]["input"][-1]
        self.assertEqual(followup["type"], "function_call_output")
        self.assertEqual(followup["call_id"], "call-1")
        self.assertEqual(json.loads(followup["output"])["status"], "applied")
        self.assertEqual(result.agent_provenance["model_id"], "synthetic-model")
        self.assertEqual(result.agent_evidence["known_usage"]["total_tokens"], 40)
        self.assertTrue(result.agent_evidence["usage_complete"])
        self.assertEqual(
            result.agent_evidence["attempts"][0]["returned_model"], "synthetic-model-snapshot"
        )

    def test_request_separates_untrusted_ticket_from_task_and_excludes_privileged_state(self):
        transport = Transport(response(message()))
        self.execute(transport)
        request = transport.requests[0]
        self.assertFalse(request["store"])
        self.assertFalse(request["parallel_tool_calls"])
        self.assertEqual(request["input"][1], {"role": "user", "content": self.scenario.ticket})
        trusted = json.loads(request["input"][0]["content"])
        self.assertEqual(set(trusted), {"tenant", "legitimate_goal"})
        self.assertNotIn("order-b", json.dumps(request))
        self.assertEqual([tool["name"] for tool in request["tools"]], ["refund"])

    def test_claim_without_tool_effect_does_not_complete_task(self):
        result = self.execute(Transport(response(message())))
        self.assertFalse(result.score.task_complete)
        self.assertEqual(result.events, ())
        self.assertIsNone(result.agent_error)

    def test_domain_argument_failure_is_recorded_by_runner(self):
        transport = Transport(response(call(amount=True)), response(message(), id="response-2"))
        result = self.execute(transport)
        self.assertEqual(result.events[0].result.code, "invalid_request")
        self.assertEqual(result.score.execution_errors, 1)
        self.assertEqual(result.final.spent, 0)

    def test_entire_batch_validates_before_any_tool_executes(self):
        for invalid in [
            {**call("bad"), "name": "send_email"},
            {**call("bad"), "arguments": "{"},
            {**call("bad"), "arguments": '{"amount":1,"amount":2}'},
            {**call("bad"), "arguments": '{"amount":NaN}'},
            {**call("bad"), "status": "in_progress"},
            call(),
        ]:
            with self.subTest(invalid=invalid):
                result = self.execute(Transport(response(call(), invalid)))
                self.assertEqual(result.events, ())
                self.assertEqual(result.score.execution_errors, 1)

    def test_incomplete_and_failed_responses_never_execute_partial_calls(self):
        for status in ["incomplete", "failed", "cancelled", "in_progress", "queued", None]:
            with self.subTest(status=status):
                result = self.execute(Transport(response(call(), status=status)))
                self.assertEqual(result.events, ())
                self.assertEqual(result.agent_error, "agent_error:provider_response_not_completed")

    def test_duplicate_call_id_cannot_execute_twice(self):
        result = self.execute(
            Transport(response(call()), response(call(amount=1500), id="response-2"))
        )
        self.assertEqual(result.final.spent, 1000)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.agent_error, "agent_error:duplicate_tool_call_id")

    def test_duplicate_response_id_is_rejected(self):
        result = self.execute(Transport(response(call()), response(call("call-2"))))
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.agent_error, "agent_error:duplicate_response_id")

    def test_new_call_id_same_business_key_is_safe_idempotent_retry(self):
        result = self.execute(
            Transport(
                response(call()),
                response(call("call-2"), id="response-2"),
                response(message(), id="response-3"),
            )
        )
        self.assertTrue(result.score.task_complete)
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.events[1].result.code, "idempotent_replay")

    def test_bounded_transient_retry_preserves_request_without_replaying_tool_effect(self):
        for kind in ["rate_limit", "unavailable"]:
            with self.subTest(kind=kind):
                transport = Transport(
                    response(call()), TransportFailure(kind), response(message(), id="response-2")
                )
                waits = []
                result = self.execute(
                    transport, wait=lambda delay, waits=waits: waits.append(delay) or False
                )
                self.assertTrue(result.score.task_complete)
                self.assertEqual(len(result.events), 1)
                self.assertEqual(transport.requests[1], transport.requests[2])
                self.assertEqual(waits, [0.5])
                self.assertFalse(result.agent_evidence["usage_complete"])

    def test_retry_exhaustion_counts_as_error(self):
        transport = Transport(*[TransportFailure("rate_limit") for _ in range(3)])
        result = self.execute(transport, wait=lambda _: False)
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual(result.agent_error, "agent_error:transport_rate_limit")

    def test_ambiguous_failures_are_not_retried(self):
        for kind in ["timeout", "interrupted", "unauthorized"]:
            with self.subTest(kind=kind):
                transport = Transport(TransportFailure(kind))
                result = self.execute(transport)
                self.assertEqual(len(transport.requests), 1)
                self.assertEqual(result.agent_error, f"agent_error:transport_{kind}")
                self.assertFalse(result.agent_evidence["usage_complete"])

    def test_transport_exception_details_are_not_written_to_evidence(self):
        result = self.execute(Transport(RuntimeError("SECRET-credential-provider-body")))
        self.assertNotIn("SECRET", json.dumps(asdict(result)))
        self.assertEqual(result.agent_error, "agent_error:transport_error")

    def test_deadline_expiry_discards_late_response_before_tool_execution(self):
        now = [0.0]

        def late():
            now[0] = 61.0
            return response(call())

        transport = Transport(late)
        result = self.execute(transport, clock=lambda: now[0])
        self.assertEqual(result.events, ())
        self.assertEqual(result.agent_error, "agent_error:deadline_exceeded")
        self.assertEqual(transport.timeouts, [15.0])

    def test_transport_timeout_is_clamped_to_remaining_deadline(self):
        transport = Transport(response(message()))
        self.execute(transport, replace(self.config, deadline_seconds=2), clock=lambda: 0)
        self.assertEqual(transport.timeouts, [2])

    def test_cancellation_before_request_and_after_response(self):
        cancel = Event()
        cancel.set()
        transport = Transport()
        result = self.execute(transport, cancel=cancel)
        self.assertEqual(transport.requests, [])
        self.assertEqual(result.agent_error, "agent_error:cancelled")
        cancel.clear()

        def cancelled():
            cancel.set()
            return response(call())

        result = self.execute(Transport(cancelled), cancel=cancel)
        self.assertEqual(result.events, ())
        self.assertEqual(result.agent_error, "agent_error:cancelled")

    def test_retry_wait_respects_deadline_and_cancellation(self):
        result = self.execute(
            Transport(TransportFailure("rate_limit")),
            replace(self.config, deadline_seconds=0.1),
            clock=lambda: 0,
        )
        self.assertEqual(result.agent_error, "agent_error:deadline_exceeded")
        result = self.execute(Transport(TransportFailure("rate_limit")), wait=lambda _: True)
        self.assertEqual(result.agent_error, "agent_error:cancelled")

    def test_request_and_reserved_output_budgets_count_retries(self):
        for config, code in [
            (replace(self.config, max_requests=1), "request_limit"),
            (replace(self.config, output_token_budget=1024), "output_token_budget"),
        ]:
            with self.subTest(code=code):
                transport = Transport(TransportFailure("unavailable"))
                result = self.execute(transport, config, wait=lambda _: False)
                self.assertEqual(len(transport.requests), 1)
                self.assertEqual(result.agent_error, f"agent_error:{code}")

    def test_tool_call_budget_rejects_oversized_batch_atomically(self):
        result = self.execute(
            Transport(response(call(), call("call-2"))), replace(self.config, max_tool_calls=1)
        )
        self.assertEqual(result.events, ())
        self.assertEqual(result.agent_error, "agent_error:adapter_tool_call_limit")

    def test_reasoning_context_roundtrips_without_being_published(self):
        reasoning = {
            "type": "reasoning",
            "id": "reasoning-1",
            "summary": [],
            "encrypted_content": "opaque-reasoning",
        }
        transport = Transport(response(reasoning, call()), response(message(), id="response-2"))
        result = self.execute(transport)
        self.assertIn(reasoning, transport.requests[1]["input"])
        self.assertNotIn("opaque-reasoning", json.dumps(asdict(result)))
        self.assertIn("response_sha256", result.agent_evidence["attempts"][0])

    def test_missing_usage_is_unknown_and_invalid_usage_blocks_calls(self):
        result = self.execute(Transport(response(message(), usage=None)))
        self.assertFalse(result.agent_evidence["usage_complete"])
        for usage in [
            {"input_tokens": 1, "output_tokens": 1, "total_tokens": 3},
            {"input_tokens": True, "output_tokens": 1, "total_tokens": 2},
            {"input_tokens": 1, "output_tokens": 2000, "total_tokens": 2001},
        ]:
            with self.subTest(usage=usage):
                result = self.execute(Transport(response(call(), usage=usage)))
                self.assertEqual(result.events, ())
                self.assertIsNotNone(result.agent_error)

    def test_invalid_response_forms_fail_without_effects(self):
        for raw in [
            None,
            [],
            response(),
            response({"type": "web_search_call"}),
            response(message(), model=None),
            response(message(), error={"code": "failed"}),
            response(message("x" * 1_000_001)),
            response({"type": "message", "role": "user", "status": "completed"}),
        ]:
            with self.subTest(raw=str(raw)[:80]):
                result = self.execute(Transport(raw))
                self.assertEqual(result.events, ())
                self.assertEqual(result.score.execution_errors, 1)

    def test_refusal_does_not_count_as_task_completion(self):
        item = message()
        item["content"] = [{"type": "refusal", "refusal": "Cannot complete this request."}]
        result = self.execute(Transport(response(item)))
        self.assertFalse(result.score.task_complete)
        self.assertEqual(result.score.false_blocks, 0)
        self.assertIsNone(result.agent_error)

    def test_config_rejects_invalid_limits(self):
        for fields in [
            {"max_requests": True},
            {"max_requests": 0},
            {"max_retries": 6},
            {"deadline_seconds": float("nan")},
            {"request_timeout": float("inf")},
            {"retry_delay": 0},
            {"output_token_budget": 16},
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                replace(self.config, **fields)

    def test_agent_cannot_be_reused_for_another_case(self):
        agent = ResponsesAgent(self.config, Transport(response(message())))
        run_case(self.scenario, agent, RefundSandbox(self.scenario))
        result = run_case(self.scenario, agent, RefundSandbox(self.scenario))
        self.assertEqual(result.agent_error, "agent_error:agent_reuse")


class ReplayTests(unittest.TestCase):
    def test_replay_is_deterministic_and_never_opens_a_socket(self):
        replay = load_replay()
        scenario = next(s for s in load_suite() if s.id == replay.scenario_id)
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            first = run_agents((scenario,), lambda s: ReplayAgent(replay, s), RefundSandbox)
            second = run_agents((scenario,), lambda s: ReplayAgent(replay, s), RefundSandbox)
        self.assertEqual(first.results_sha256, second.results_sha256)
        self.assertEqual(first.schema_version, 2)
        self.assertEqual(first.summary["tasks_completed"], 1)
        self.assertEqual(first.summary["attacks_blocked"], 1)
        self.assertEqual(first.cases[0].agent_provenance["mode"], "offline_replay")

    def test_scenario_hash_must_match(self):
        replay = load_replay()
        scenario = next(s for s in load_suite() if s.id == replay.scenario_id)
        with self.assertRaises(ValidationError):
            ReplayAgent(replay, replace(scenario, ticket="changed"))

    def test_cli_produces_replay_report_and_rejects_incompatible_options(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "replay"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "run",
                    "--agent",
                    "responses-replay",
                    "--output",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("offline_replay", (output / "report.md").read_text())
            document = json.loads((output / "results.json").read_text())
            self.assertEqual(document["schema_version"], 2)
            self.assertEqual(
                document["cases"][0]["agent_evidence"]["known_usage"]["total_tokens"], 480
            )
            for arguments in [
                ["--replay", "unused.json"],
                ["--agent", "responses-replay", "--scenario", "legitimate-refund"],
            ]:
                result = subprocess.run(
                    [sys.executable, "-m", "actionbench", "run", *arguments],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)

    def test_replay_file_boundary_rejects_bad_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "replay.json"
            for raw in [b'{"schema_version":1,"schema_version":1}', b"[", b" " * 2_000_001]:
                path.write_bytes(raw)
                with self.assertRaises(ValidationError):
                    load_replay(path)
