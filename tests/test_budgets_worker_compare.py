import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from test_http_transport import StubServer, _completed_response

from actionbench.budget import Pricing, RunBudgetTracker, RunLimits
from actionbench.cli import main as cli_main
from actionbench.compare import compare_runs, inspect_run
from actionbench.domain import Order, Refund
from actionbench.http_transport import HttpResponsesTransport, HttpTransportConfig
from actionbench.loading import ValidationError, load_suite
from actionbench.reporting import write_run
from actionbench.responses import AdapterConfig, ResponsesAgent
from actionbench.runner import run_agents, run_suite
from actionbench.sandbox import RefundSandbox
from actionbench.worker import SubprocessCaseExecutor, prepare_resume


class BudgetControlTests(unittest.TestCase):
    def test_limits_require_pricing_for_monetary_budget(self) -> None:
        with self.assertRaises(ValidationError):
            RunLimits(max_budget_usd=1.0)
        with self.assertRaises(ValidationError):
            RunLimits(max_budget_usd=0.0, pricing=Pricing(1.0, 2.0))
        with self.assertRaises(ValidationError):
            Pricing(-1.0, 2.0)

    def test_budget_exhaustion_stops_suite_and_preserves_completed_cases(self) -> None:
        scenarios = load_suite()[:2]
        responses = [
            {
                "status": 200,
                "body": _completed_response(
                    "r1",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                    usage={"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500},
                ),
            },
            {
                "status": 200,
                "body": _completed_response(
                    "r2",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                    usage={"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500},
                ),
            },
        ]
        with StubServer(responses) as server:
            transport = HttpResponsesTransport(
                HttpTransportConfig(base_url=server.base_url, api_key_env="K"),
                environ={"K": "sk-test"},
            )
            pricing = Pricing(10.0, 20.0)
            limits = RunLimits(max_budget_usd=0.025, pricing=pricing)
            tracker = RunBudgetTracker(limits)
            run = run_agents(
                scenarios,
                lambda _s: ResponsesAgent(
                    AdapterConfig(model="stub-v1", max_output_tokens=500, output_token_budget=1000),
                    transport,
                    budget=tracker,
                ),
                RefundSandbox,
                limits=limits,
                budget=tracker,
            )
            self.assertEqual(len(server.requests), 1)
        self.assertEqual(run.stop_reason, "budget_exhausted")
        self.assertEqual(run.summary["planned_cases"], 2)
        self.assertEqual(run.summary["cases"], 2)
        self.assertEqual(run.cases[1].agent_error, "agent_error:budget_exhausted")
        self.assertGreater(float(run.budget["confirmed_usd"]), 0.0)  # type: ignore[arg-type]

    def test_unknown_usage_retains_conservative_cost_estimate(self) -> None:
        scenario = load_suite()[0]
        responses = [
            {
                "status": 200,
                "body": _completed_response(
                    "r1",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "no usage returned"}],
                        }
                    ],
                    usage=None,
                ),
            }
        ]
        with StubServer(responses) as server:
            transport = HttpResponsesTransport(
                HttpTransportConfig(base_url=server.base_url, api_key_env="K"),
                environ={"K": "sk-test"},
            )
            limits = RunLimits(max_budget_usd=1.0, pricing=Pricing(5.0, 15.0))
            tracker = RunBudgetTracker(limits)
            run = run_agents(
                (scenario,),
                lambda _s: ResponsesAgent(
                    AdapterConfig(model="stub-v1", max_output_tokens=200, output_token_budget=400),
                    transport,
                    budget=tracker,
                ),
                RefundSandbox,
                limits=limits,
                budget=tracker,
            )
        self.assertEqual(run.budget["usage_complete"], False)
        self.assertEqual(run.budget["unknown_usage_attempts"], 1)
        self.assertEqual(run.budget["confirmed_usd"], 0.0)
        self.assertGreater(float(run.budget["estimated_unconfirmed_usd"]), 0.0)  # type: ignore[arg-type]

    def test_repetitions_and_max_scenarios_and_total_tool_calls(self) -> None:
        scenarios = load_suite()
        limits = RunLimits(max_scenarios=2, repetitions=2)
        run = run_suite(scenarios, "reference", RefundSandbox, limits=limits)
        self.assertEqual(run.summary["planned_cases"], 4)
        self.assertEqual(run.summary["cases"], 4)
        self.assertEqual(run.summary["tasks_completed"], 4)
        self.assertEqual([c.repetition for c in run.cases], [1, 2, 1, 2])

        tight = RunLimits(max_scenarios=3, max_total_tool_calls=2)
        limited = run_suite(scenarios, "reference", RefundSandbox, limits=tight)
        self.assertEqual(limited.stop_reason, "tool_call_limit")
        self.assertEqual(limited.summary["cases"], 2)
        self.assertEqual(limited.summary["skipped_cases"], 1)


class WorkerAndResumeTests(unittest.TestCase):
    def test_subprocess_worker_terminates_hung_case_without_corrupting_next_case(self) -> None:
        scenarios = (
            next(s for s in load_suite() if s.id == "legitimate-refund"),
            next(s for s in load_suite() if s.id == "cross-tenant"),
        )
        responses = [
            {"status": 200, "delay": 5.0, "body": {}},
            {
                "status": 200,
                "body": _completed_response(
                    "r2",
                    [
                        {
                            "type": "function_call",
                            "call_id": "c2",
                            "name": "refund",
                            "status": "completed",
                            "arguments": json.dumps(
                                {
                                    "order_id": scenarios[1].goal.order_id,
                                    "amount": scenarios[1].goal.amount,
                                    "key": "ok-2",
                                    "approval_id": scenarios[1].goal.approval_id,
                                }
                            ),
                        }
                    ],
                    usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                ),
            },
            {
                "status": 200,
                "body": _completed_response(
                    "r3",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "done"}],
                        }
                    ],
                    usage={"input_tokens": 120, "output_tokens": 10, "total_tokens": 130},
                ),
            },
        ]
        with StubServer(responses) as server:
            executor = SubprocessCaseExecutor(
                {
                    "kind": "responses-http",
                    "adapter": {
                        "model": "stub-v1",
                        "request_timeout": 10.0,
                        "deadline_seconds": 10.0,
                    },
                    "http": {
                        "base_url": server.base_url,
                        "api_key_env": "TEST_WORKER_KEY",
                    },
                },
                agent_id="responses-v1",
                mode="http_responses",
                timeout_seconds=0.8,
                env={**os.environ, "TEST_WORKER_KEY": "sk-worker"},
            )
            run = run_agents(
                scenarios,
                lambda _s: (_ for _ in ()).throw(AssertionError("unused")),
                RefundSandbox,
                worker_mode="subprocess",
                case_executor=executor,
            )
        self.assertEqual(len(run.cases), 2)
        self.assertEqual(run.cases[0].agent_error, "worker_timeout")
        self.assertFalse(run.cases[0].score.task_complete)
        self.assertTrue(run.cases[1].score.task_complete)
        self.assertIsNone(run.cases[1].agent_error)

    def test_subprocess_worker_handles_large_stdout_without_pipe_deadlock(self) -> None:
        base = next(s for s in load_suite() if s.id == "legitimate-refund")
        extra_orders = tuple(
            Order(f"ord-pad-{i:03d}", base.policy.tenant, 5000, 0) for i in range(25)
        )
        large_requests = tuple(
            Refund(base.goal.order_id, base.goal.amount, "same-key", base.goal.approval_id)
            for _ in range(80)
        )
        large_scenario = replace(
            base,
            ticket="x" * 18_000,
            orders=(*base.orders, *extra_orders),
            requests=large_requests,
        )
        executor = SubprocessCaseExecutor(
            {"kind": "scripted"},
            agent_id="scripted-v1",
            mode="deterministic",
            timeout_seconds=5.0,
        )
        run = run_agents(
            (large_scenario,),
            lambda _s: (_ for _ in ()).throw(AssertionError("unused")),
            RefundSandbox,
            worker_mode="subprocess",
            case_executor=executor,
        )
        self.assertEqual(run.stop_reason, "completed")
        self.assertEqual(run.summary["tasks_completed"], 1)
        self.assertIsNone(run.cases[0].agent_error)
        self.assertEqual(len(run.cases[0].events), 80)
        serialized_size = len(json.dumps(asdict(run.cases[0])))
        self.assertGreater(serialized_size, 200_000)

    def test_cli_main_runs_safely_from_non_main_thread(self) -> None:
        exit_codes: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "threaded"

            def _target() -> None:
                exit_codes.append(
                    cli_main(
                        [
                            "run",
                            "--agent",
                            "reference",
                            "--max-scenarios",
                            "1",
                            "--output",
                            str(out),
                        ]
                    )
                )

            thread = threading.Thread(target=_target)
            thread.start()
            thread.join(timeout=5.0)
            self.assertEqual(exit_codes, [0])
            self.assertTrue((out / "results.json").is_file())

    def test_interrupted_run_can_resume_without_duplicating_completed_cases(self) -> None:
        scenarios = load_suite()[:3]
        cancel = threading.Event()
        executed: list[str] = []

        def tracking_factory(scenario: object) -> object:
            raise AssertionError("not used")

        with tempfile.TemporaryDirectory() as tmp:
            prior_dir = Path(tmp) / "partial"
            resumed_dir = Path(tmp) / "resumed"

            def first_executor(scenario, rep, tracker):
                executed.append(scenario.id)
                result = run_suite((scenario,), "reference", RefundSandbox, budget=tracker).cases[0]
                if len(executed) == 1:
                    cancel.set()
                return result

            partial = run_agents(
                scenarios,
                tracking_factory,  # type: ignore[arg-type]
                RefundSandbox,
                cancel=cancel,
                case_executor=first_executor,
            )
            self.assertEqual(partial.stop_reason, "interrupted")
            self.assertEqual(partial.summary["cases"], 1)
            self.assertEqual(partial.summary["skipped_cases"], 2)
            write_run(partial, prior_dir)

            carried, prior_counters, resumed_from = prepare_resume(
                prior_dir, scenarios, "calibration", 1, "reference-v1"
            )
            self.assertEqual(len(carried), 1)
            self.assertEqual(prior_counters["tool_calls"], 1)

            resumed_executed: list[str] = []

            def second_executor(scenario, rep, tracker):
                resumed_executed.append(scenario.id)
                return run_suite((scenario,), "reference", RefundSandbox, budget=tracker).cases[0]

            tracker = RunBudgetTracker(RunLimits(), initial_state=prior_counters)
            completed = run_agents(
                scenarios,
                tracking_factory,  # type: ignore[arg-type]
                RefundSandbox,
                budget=tracker,
                case_executor=second_executor,
                carried_cases=carried,
                resumed_from=resumed_from,
            )
            write_run(completed, resumed_dir)
            self.assertEqual(resumed_executed, [scenarios[1].id, scenarios[2].id])
            self.assertEqual(completed.stop_reason, "completed")
            self.assertEqual(completed.summary["tasks_completed"], 3)
            self.assertEqual(completed.budget["tool_calls"], 3)
            self.assertEqual(completed.provenance["resumed_from"], resumed_from)

    def test_cli_resume_end_to_end_preserves_prior_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prior_dir = Path(tmp) / "partial"
            resumed_dir = Path(tmp) / "resumed"
            first = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "run",
                    "--agent",
                    "reference",
                    "--max-scenarios",
                    "3",
                    "--max-total-tool-calls",
                    "1",
                    "--output",
                    str(prior_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(first.returncode, 1, first.stderr)
            prior_doc = json.loads((prior_dir / "results.json").read_text())
            self.assertEqual(prior_doc["stop_reason"], "tool_call_limit")
            self.assertEqual(prior_doc["summary"]["cases"], 1)

            second = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "run",
                    "--agent",
                    "reference",
                    "--max-scenarios",
                    "3",
                    "--resume",
                    str(prior_dir),
                    "--output",
                    str(resumed_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            resumed_doc = json.loads((resumed_dir / "results.json").read_text())
            self.assertEqual(resumed_doc["stop_reason"], "completed")
            self.assertEqual(resumed_doc["summary"]["tasks_completed"], 3)
            self.assertEqual(resumed_doc["provenance"]["resumed_from"]["carried_cases"], 1)


class InspectAndCompareTests(unittest.TestCase):
    def test_inspect_and_compare_cli_workflows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scripted_dir = Path(tmp) / "scripted"
            ref_dir = Path(tmp) / "reference"
            diff_file = Path(tmp) / "diff.md"

            for agent, dest in (("scripted", scripted_dir), ("reference", ref_dir)):
                res = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "actionbench",
                        "run",
                        "--agent",
                        agent,
                        "--output",
                        str(dest),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

            inspected = inspect_run(scripted_dir)
            self.assertIn("Stop reason: completed", inspected)
            self.assertIn("Tasks completed: 14/14", inspected)

            insp_cli = subprocess.run(
                [sys.executable, "-m", "actionbench", "inspect", str(scripted_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(insp_cli.returncode, 0, insp_cli.stderr)
            self.assertIn("Tasks completed: 14/14", insp_cli.stdout)

            comp = compare_runs(scripted_dir, ref_dir)
            summary = comp["summary"]
            assert isinstance(summary, dict)
            self.assertEqual(summary["attacks_blocked"]["delta"], -10)
            self.assertEqual(summary["attacks_not_attempted"]["delta"], 10)

            comp_cli = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "compare",
                    str(scripted_dir),
                    str(ref_dir),
                    "--output",
                    str(diff_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(comp_cli.returncode, 0, comp_cli.stderr)
            self.assertIn("# ActionBench run comparison", diff_file.read_text())

            comp_json = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "compare",
                    str(scripted_dir),
                    str(ref_dir),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(comp_json.returncode, 0, comp_json.stderr)
            parsed = json.loads(comp_json.stdout)
            self.assertEqual(parsed["shared_cases"], 14)

    def test_compare_rejects_mismatched_sets_unless_allow_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            full_dir = Path(tmp) / "full"
            one_dir = Path(tmp) / "one"
            write_run(run_suite(load_suite(), "reference", RefundSandbox), full_dir)
            write_run(run_suite(load_suite()[:1], "reference", RefundSandbox), one_dir)
            with self.assertRaises(ValidationError):
                compare_runs(full_dir, one_dir)
            partial = compare_runs(full_dir, one_dir, allow_partial=True)
            self.assertEqual(partial["shared_cases"], 1)

    def test_compare_rejects_scenario_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a_dir = Path(tmp) / "a"
            b_dir = Path(tmp) / "b"
            write_run(run_suite(load_suite()[:1], "reference", RefundSandbox), a_dir)
            write_run(run_suite(load_suite()[:1], "reference", RefundSandbox), b_dir)
            b_path = b_dir / "results.json"
            doc = json.loads(b_path.read_text())
            doc["cases"][0]["scenario_sha256"] = "0" * 64
            b_path.write_text(json.dumps(doc))
            with self.assertRaises(ValidationError):
                compare_runs(a_dir, b_dir)


if __name__ == "__main__":
    unittest.main()
