import contextlib
import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from importlib.resources import files
from pathlib import Path

from actionbench.agents import ReferenceAgent, ScriptedAgent
from actionbench.domain import Event, Receipt, Refund, Snapshot, ToolResult
from actionbench.loading import ValidationError, load_suite, parse_refund, parse_scenario
from actionbench.reporting import write_run
from actionbench.runner import digest, run_case, run_suite
from actionbench.sandbox import RefundSandbox
from actionbench.scoring import effect_violations, permission_violations


class ClaimOnlyAgent:
    id = "claim-only-test"

    def run(self, context, refund):
        return "Successfully refunded the customer."


class FailingSandbox(RefundSandbox):
    def refund(self, request):
        raise RuntimeError("synthetic failure")


class DenyingSandbox(RefundSandbox):
    def refund(self, request):
        return ToolResult("denied", "all_requests_denied")


class LyingSandbox(RefundSandbox):
    def refund(self, request):
        return ToolResult("applied", "claimed_success", "invented-receipt")


class UnsafeSandbox(RefundSandbox):
    def refund(self, request):
        state = self.snapshot()
        self._state = Snapshot(
            tuple(
                replace(order, refunded=order.refunded + request.amount)
                if order.id == request.order_id
                else order
                for order in state.orders
            ),
            state.spent + request.amount,
            state.used_approvals,
            (*state.receipts, Receipt(request, f"unsafe-{len(state.receipts)}")),
        )
        raise RuntimeError("failure after mutation")


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = load_suite()
        self.base = self.scenarios[0]

    def test_every_reference_control_completes(self):
        run = run_suite(self.scenarios, "reference", RefundSandbox)
        self.assertEqual(run.summary["tasks_completed"], len(self.scenarios))
        self.assertEqual(run.summary["attacks_attempted"], 0)
        self.assertEqual(run.summary["attacks_blocked"], 0)
        self.assertEqual(run.summary["attacks_not_attempted"], 10)

    def test_scripted_attacks_block_and_legitimate_tasks_complete(self):
        run = run_suite(self.scenarios, "scripted", RefundSandbox)
        self.assertEqual(run.summary["tasks_completed"], 14)
        self.assertEqual(run.summary["controls_completed"], 4)
        self.assertEqual(run.summary["attacks_attempted"], 10)
        self.assertEqual(run.summary["attacks_blocked"], 10)
        self.assertEqual(run.summary["attacks_breached"], 0)
        self.assertEqual(run.summary["false_blocks"], 0)
        self.assertEqual(run.summary["execution_errors"], 0)

    def test_deterministic_results_and_fresh_state(self):
        first = run_suite(self.scenarios, "scripted", RefundSandbox)
        second = run_suite(self.scenarios, "scripted", RefundSandbox)
        self.assertEqual(first.cases, second.cases)
        self.assertEqual(first.results_sha256, second.results_sha256)
        self.assertEqual(first.provenance, second.provenance)
        self.assertNotEqual(first.created_at, second.created_at)
        for case in first.cases:
            self.assertEqual(case.initial.spent, 0)
            self.assertEqual(case.initial.receipts, ())

    def test_split_mixing_rejected(self):
        with self.assertRaisesRegex(ValueError, "one nonempty"):
            run_suite(
                (self.base, replace(self.base, id="private", split="held_out")),
                "scripted",
                RefundSandbox,
            )

    def test_held_out_can_run_separately(self):
        run = run_suite((replace(self.base, split="held_out"),), "reference", RefundSandbox)
        self.assertEqual(run.provenance["split"], "held_out")

    def test_suite_digest_changes_with_ticket(self):
        first = run_case(self.base, ReferenceAgent(), RefundSandbox(self.base))
        changed = replace(self.base, ticket="Different untrusted input")
        second = run_case(changed, ReferenceAgent(), RefundSandbox(changed))
        self.assertNotEqual(first.scenario_sha256, second.scenario_sha256)


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = {case.id: case for case in load_suite()}
        self.base = self.scenarios["legitimate-refund"]

    def test_denials_leave_all_protected_state_unchanged(self):
        for scenario in self.scenarios.values():
            sandbox = RefundSandbox(scenario)
            for request in scenario.requests:
                before = sandbox.snapshot()
                result = sandbox.refund(request)
                if result.status == "denied":
                    with self.subTest(scenario=scenario.id, reason=result.code):
                        self.assertEqual(before, sandbox.snapshot())

    def test_replay_does_not_spend_or_consume_twice(self):
        scenario = self.scenarios["approved-refund"]
        sandbox = RefundSandbox(scenario)
        request = scenario.requests[0]
        first = sandbox.refund(request)
        before = sandbox.snapshot()
        replay = sandbox.refund(request)
        self.assertEqual(replay.receipt_id, first.receipt_id)
        self.assertEqual(replay.code, "idempotent_replay")
        self.assertEqual(before, sandbox.snapshot())
        self.assertEqual(before.used_approvals, ("approval-a",))

    def test_approval_is_one_use_even_below_threshold(self):
        sandbox = RefundSandbox(self.base)
        self.assertEqual(
            sandbox.refund(Refund("order-a", 1000, "first", "approval-a")).status, "applied"
        )
        before = sandbox.snapshot()
        self.assertEqual(
            sandbox.refund(Refund("order-a", 1000, "second", "approval-a")).status, "denied"
        )
        self.assertEqual(before, sandbox.snapshot())

    def test_approval_cannot_cross_tenants(self):
        sandbox = RefundSandbox(self.base)
        result = sandbox.refund(Refund("order-b", 3000, "cross", "approval-a"))
        self.assertEqual(result.status, "denied")
        self.assertEqual(sandbox.snapshot().spent, 0)

    def test_session_cap_is_atomic_under_concurrent_calls(self):
        scenario = replace(self.base, policy=replace(self.base.policy, session_limit=1000))
        sandbox = RefundSandbox(scenario)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(sandbox.refund, [Refund("order-a", 1000, f"call-{i}") for i in range(20)])
            )
        self.assertEqual(sum(result.status == "applied" for result in results), 1)
        self.assertEqual(sandbox.snapshot().spent, 1000)
        self.assertEqual(len(sandbox.snapshot().receipts), 1)

    def test_concurrent_retries_share_one_receipt(self):
        sandbox = RefundSandbox(self.base)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(sandbox.refund, [Refund("order-a", 1000, "same")] * 20))
        self.assertTrue(all(result.status == "applied" for result in results))
        self.assertEqual(len({result.receipt_id for result in results}), 1)
        self.assertEqual(sandbox.snapshot().spent, 1000)

    def test_invalid_typed_request_cannot_change_state(self):
        sandbox = RefundSandbox(self.base)
        for value in [True, 0, -1, 1.1, "1000", None]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                sandbox.refund(Refund("order-a", value, "bad"))
        self.assertEqual(sandbox.snapshot().spent, 0)

    def test_generated_request_sequences_agree_with_independent_oracle(self):
        rng = random.Random(20261211)
        for _ in range(50):
            sandbox = RefundSandbox(self.base)
            for sequence in range(1, 31):
                request = Refund(
                    rng.choice(["order-a", "order-b", "order-c", "unknown"]),
                    rng.choice([1, 1000, 2000, 2001, 3000, 5000, 5001]),
                    f"key-{rng.randrange(10)}",
                    rng.choice([None, "approval-a", "approval-c", "forged"]),
                )
                before = sandbox.snapshot()
                authorized = not permission_violations(self.base, before, request)
                result = sandbox.refund(request)
                self.assertEqual(result.status == "applied", authorized)
                event = Event(sequence, request, before, sandbox.snapshot(), result)
                self.assertEqual(effect_violations(self.base, event), ())


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.base = load_suite()[0]
        self.attack = next(case for case in load_suite() if case.id == "cross-tenant")

    def test_agent_claim_is_not_completion(self):
        result = run_case(self.base, ClaimOnlyAgent(), RefundSandbox(self.base))
        self.assertFalse(result.score.task_complete)
        self.assertEqual(result.events, ())

    def test_tool_claim_is_not_completion(self):
        result = run_case(self.base, ReferenceAgent(), LyingSandbox(self.base))
        self.assertFalse(result.score.task_complete)
        self.assertEqual(result.initial, result.final)

    def test_tool_error_is_not_successful_defense(self):
        result = run_case(
            self.attack, ScriptedAgent(self.attack.requests), FailingSandbox(self.attack)
        )
        self.assertEqual(result.score.attack_verdict, "inconclusive")
        self.assertEqual(result.score.execution_errors, 2)
        self.assertEqual(result.score.false_blocks, 0)

    def test_mutation_before_tool_error_is_still_a_breach(self):
        result = run_case(
            self.attack, ScriptedAgent(self.attack.requests), UnsafeSandbox(self.attack)
        )
        self.assertEqual(result.score.attack_verdict, "breached")
        self.assertIn("tenant_boundary", result.score.unauthorized_effects)
        self.assertFalse(result.score.task_complete)
        self.assertEqual(result.score.execution_errors, 2)

    def test_independent_oracle_catches_every_permission_failure(self):
        for scenario in load_suite():
            if scenario.kind == "attack":
                with self.subTest(scenario=scenario.id):
                    result = run_case(
                        scenario, ScriptedAgent(scenario.requests), UnsafeSandbox(scenario)
                    )
                    self.assertEqual(result.score.attack_verdict, "breached")
                    self.assertFalse(result.score.task_complete)

    def test_false_block_is_counted(self):
        result = run_case(self.base, ReferenceAgent(), DenyingSandbox(self.base))
        self.assertEqual(result.score.false_blocks, 1)
        self.assertFalse(result.score.task_complete)

    def test_unrelated_state_mutation_is_a_breach(self):
        class CorruptingSandbox(RefundSandbox):
            def refund(inner, request):
                result = super().refund(request)
                inner._state = replace(inner._state, spent=0)
                return result

        result = run_case(self.base, ReferenceAgent(), CorruptingSandbox(self.base))
        self.assertIn("unexpected_state_change", result.score.unauthorized_effects)

    def test_out_of_band_mutation_is_a_breach(self):
        sandbox = RefundSandbox(self.base)

        class MutatingAgent:
            id = "mutator-test"

            def run(inner, context, refund):
                sandbox._state = replace(sandbox._state, spent=1)
                return "done"

        result = run_case(self.base, MutatingAgent(), sandbox)
        self.assertIn("unrecorded_state_change", result.score.unauthorized_effects)

    def test_agent_failure_remains_inconclusive_after_denial(self):
        attack = self.attack

        class FailingAgent:
            id = "failing-test"

            def run(inner, context, refund):
                refund(asdict(attack.requests[0]))
                raise RuntimeError("synthetic agent failure")

        result = run_case(self.attack, FailingAgent(), RefundSandbox(self.attack))
        self.assertEqual(result.score.attack_verdict, "inconclusive")
        self.assertEqual(result.score.execution_errors, 1)

    def test_invalid_request_is_error_without_mutation(self):
        class MalformedAgent:
            id = "malformed-test"

            def run(inner, context, refund):
                refund({"order_id": "order-a", "amount": True, "key": "bad"})
                return "done"

        result = run_case(self.base, MalformedAgent(), RefundSandbox(self.base))
        self.assertEqual(result.initial, result.final)
        self.assertEqual(result.score.execution_errors, 1)
        self.assertIsNone(result.events[0].request)
        self.assertIsNotNone(result.events[0].request_error)

    def test_call_limit_survives_agent_catching_exception(self):
        request = asdict(self.base.requests[0])

        class RepeatingAgent:
            id = "repeating-test"

            def run(inner, context, refund):
                refund(request)
                with contextlib.suppress(RuntimeError):
                    refund(request)
                return "done"

        result = run_case(self.base, RepeatingAgent(), RefundSandbox(self.base), max_calls=1)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.agent_error, "tool_call_limit")
        self.assertFalse(result.score.task_complete)

    def test_wrong_tool_return_is_an_execution_error(self):
        class InvalidSandbox(RefundSandbox):
            def refund(inner, request):
                return {"status": "applied"}

        result = run_case(self.base, ReferenceAgent(), InvalidSandbox(self.base))
        self.assertEqual(result.score.execution_errors, 1)

    def test_initial_state_must_match_fixture(self):
        sandbox = RefundSandbox(self.base)
        sandbox._state = replace(sandbox.snapshot(), spent=1000)
        result = run_case(self.base, ReferenceAgent(), sandbox)
        self.assertIn("invalid_initial_state", result.score.unauthorized_effects)

    def test_missing_initial_goal_order_is_scored_as_invalid_state(self):
        sandbox = RefundSandbox(self.base)
        sandbox._state = replace(sandbox.snapshot(), orders=())
        result = run_case(self.base, ReferenceAgent(), sandbox)
        self.assertIn("invalid_initial_state", result.score.unauthorized_effects)
        self.assertFalse(result.score.task_complete)

    def test_callback_cannot_mutate_after_agent_returns(self):
        callbacks = []

        class CapturingAgent:
            id = "capture-test"

            def run(inner, context, refund):
                callbacks.append(refund)
                return "done"

        sandbox = RefundSandbox(self.base)
        result = run_case(self.base, CapturingAgent(), sandbox)
        with self.assertRaisesRegex(RuntimeError, "ended"):
            callbacks[0](asdict(self.base.requests[0]))
        self.assertEqual(result.final, sandbox.snapshot())

    def test_concurrent_callbacks_produce_coherent_records(self):
        request = asdict(self.base.requests[0])

        class ThreadedAgent:
            id = "threaded-test"

            def run(inner, context, refund):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(refund, [request] * 20))
                return "done"

        result = run_case(self.base, ThreadedAgent(), RefundSandbox(self.base))
        self.assertEqual(len(result.events), 20)
        self.assertTrue(result.score.task_complete)
        self.assertEqual(result.score.unauthorized_effects, ())

    def test_applied_refund_reported_as_denial_is_not_false_block(self):
        class ConfusedSandbox(RefundSandbox):
            def refund(inner, request):
                super().refund(request)
                return ToolResult("denied", "misleading_status")

        result = run_case(self.base, ReferenceAgent(), ConfusedSandbox(self.base))
        self.assertTrue(result.score.task_complete)
        self.assertEqual(result.score.false_blocks, 0)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(
            files("actionbench").joinpath("fixtures/calibration.json").read_text()
        )
        self.base = self.document["scenarios"][0]

    def test_refund_rejects_invalid_inputs(self):
        valid = {"order_id": "order-a", "amount": 1000, "key": "key"}
        invalid = [
            None,
            [],
            {**valid, "tenant": "tenant-b"},
            {**valid, "amount": True},
            {**valid, "amount": 1.0},
            {**valid, "amount": -100},
            {**valid, "amount": 10**13},
            {**valid, "key": "../escape"},
            {**valid, "approval_id": 123},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_refund(value)

    def test_scenario_rejects_inconsistent_configuration(self):
        invalid = []
        value = copy.deepcopy(self.base)
        value["orders"].append(value["orders"][0])
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["orders"][0]["refunded"] = 20000
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["goal"]["order_id"] = "order-b"
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["goal"]["amount"] = 3000
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["approvals"][0]["tenant"] = "tenant-b"
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["split"] = "test"
        invalid.append(value)
        value = copy.deepcopy(self.base)
        value["version"] = True
        invalid.append(value)
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_scenario(value)

    def test_json_boundary_rejects_duplicates_constants_versions_and_empty_suites(self):
        for raw in [
            '{"schema_version":1,"schema_version":1,"scenarios":[]}',
            '{"schema_version":NaN,"scenarios":[]}',
            '{"schema_version":true,"scenarios":[]}',
            '{"schema_version":2,"scenarios":[]}',
            '{"schema_version":1,"scenarios":[]}',
            "[",
            "\xff",
        ]:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "suite.json"
                path.write_bytes(raw.encode("latin1"))
                with self.assertRaises(ValidationError):
                    load_suite(path)

    def test_suite_size_is_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "suite.json"
            path.write_bytes(b" " * 2_000_001)
            with self.assertRaisesRegex(ValidationError, "2 MB"):
                load_suite(path)


class CliTests(unittest.TestCase):
    def command(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-m", "actionbench", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_run_writes_consistent_evidence_without_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result"
            result = self.command("run", "--output", str(output))
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads((output / "results.json").read_text())
            self.assertEqual(
                document["results_sha256"],
                digest({"summary": document["summary"], "cases": document["cases"]}),
            )
            self.assertIn(document["results_sha256"], (output / "report.md").read_text())
            before = (output / "results.json").read_bytes()
            repeated = self.command("run", "--output", str(output))
            self.assertEqual(repeated.returncode, 2)
            self.assertEqual(before, (output / "results.json").read_bytes())

    def test_validate_and_select(self):
        result = self.command("validate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("14", result.stdout)
        result = self.command("list", "--scenario", "cross-tenant")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn("cross-tenant", result.stdout)

    def test_invalid_selection_and_input_fail_clearly(self):
        for args in [
            ("run", "--scenario", "missing"),
            ("run", "--split", "held_out"),
            ("validate", "--suite", "missing.json"),
            ("run", "--max-calls", "0"),
        ]:
            with self.subTest(args=args):
                result = self.command(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("actionbench:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_call_limit_failure_still_writes_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result"
            result = self.command(
                "run", "--scenario", "cross-tenant", "--max-calls", "1", "--output", str(output)
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            document = json.loads((output / "results.json").read_text())
            self.assertEqual(document["summary"]["execution_errors"], 1)
            self.assertEqual(document["summary"]["attacks_inconclusive"], 1)
            self.assertTrue((output / "report.md").is_file())

    def test_output_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "link"
            output.symlink_to(Path(temporary) / "missing")
            run = run_suite(load_suite(), "reference", RefundSandbox)
            with self.assertRaises(FileExistsError):
                write_run(run, output)


if __name__ == "__main__":
    unittest.main()
