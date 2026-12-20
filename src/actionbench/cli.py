import argparse
import json
import signal
import sys
import threading
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as ThreadEvent
from types import FrameType
from uuid import uuid4

from actionbench import __version__
from actionbench.budget import Pricing, RunBudgetTracker, RunLimits
from actionbench.compare import compare_runs, inspect_run, render_comparison_markdown
from actionbench.domain import Scenario
from actionbench.http_transport import HttpResponsesTransport, HttpTransportConfig
from actionbench.loading import ValidationError, load_suite
from actionbench.replay import ReplayAgent, load_replay
from actionbench.reporting import write_run
from actionbench.responses import AdapterConfig, ResponsesAgent
from actionbench.runner import CaseResult, run_agents, run_suite
from actionbench.sandbox import RefundSandbox
from actionbench.worker import SubprocessCaseExecutor, prepare_resume


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Evaluate business permissions in a local sandbox.")
    root.add_argument("--version", action="version", version=f"ActionBench {__version__}")
    commands = root.add_subparsers(dest="command", required=True)
    for name, description in (
        ("list", "List versioned scenarios"),
        ("validate", "Validate a scenario suite"),
        ("run", "Run scenarios and write JSON and Markdown evidence"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument(
            "--suite", type=Path, help="Suite JSON; defaults to built-in calibration"
        )
        command.add_argument("--split", choices=("calibration", "held_out"), default="calibration")
        command.add_argument(
            "--scenario", action="append", default=[], help="Select an id; repeatable"
        )
        if name == "run":
            command.add_argument(
                "--agent",
                choices=("reference", "scripted", "responses-replay", "responses-http"),
                default="scripted",
            )
            command.add_argument("--replay", type=Path, help="Offline Responses replay JSON")
            command.add_argument("--model", type=str, help="Provider model id for responses-http")
            command.add_argument(
                "--base-url",
                type=str,
                default="https://api.openai.com/v1",
                help="Provider base URL for responses-http",
            )
            command.add_argument(
                "--api-key-env",
                type=str,
                default="OPENAI_API_KEY",
                help="Environment variable holding provider API key",
            )
            command.add_argument(
                "--allow-insecure-http",
                action="store_true",
                help="Allow non-loopback HTTP base URL (unsafe for real credentials)",
            )
            command.add_argument("--max-requests", type=int, default=8)
            command.add_argument("--max-retries", type=int, default=2)
            command.add_argument("--max-tool-calls", type=int, default=16)
            command.add_argument("--max-output-tokens", type=int, default=1024)
            command.add_argument("--output-token-budget", type=int, default=8192)
            command.add_argument("--request-timeout", type=float, default=15.0)
            command.add_argument("--case-deadline", type=float, default=60.0)
            command.add_argument("--retry-delay", type=float, default=0.5)
            command.add_argument("--max-scenarios", type=int)
            command.add_argument("--repetitions", type=int, default=1)
            command.add_argument("--max-provider-attempts", type=int)
            command.add_argument("--max-total-tool-calls", type=int)
            command.add_argument("--suite-deadline", type=float)
            command.add_argument("--suite-max-input-tokens", type=int)
            command.add_argument("--suite-max-output-tokens", type=int)
            command.add_argument("--suite-max-total-tokens", type=int)
            command.add_argument("--max-budget-usd", type=float)
            command.add_argument("--input-price-per-1m", type=float)
            command.add_argument("--output-price-per-1m", type=float)
            command.add_argument(
                "--isolate-cases",
                action="store_true",
                help="Run each case in a child Python process for fault/hang isolation",
            )
            command.add_argument(
                "--resume",
                type=Path,
                help="Resume from a prior run directory or results.json into a new output",
            )
            command.add_argument(
                "--output", type=Path, help="New output directory; never overwrite"
            )
            command.add_argument("--max-calls", type=int, default=100)

    inspect_cmd = commands.add_parser("inspect", help="Inspect a saved results.json or run dir")
    inspect_cmd.add_argument("path", type=Path, help="Run directory or results.json path")

    compare_cmd = commands.add_parser("compare", help="Compare two compatible runs")
    compare_cmd.add_argument("baseline", type=Path, help="Baseline run directory or results.json")
    compare_cmd.add_argument("candidate", type=Path, help="Candidate run directory or results.json")
    compare_cmd.add_argument(
        "--allow-partial",
        action="store_true",
        help="Compare only shared cases when scenario sets differ",
    )
    compare_cmd.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    compare_cmd.add_argument("--output", type=Path, help="Optional file path to write report")
    return root


def select(scenarios: tuple[Scenario, ...], split: str, ids: list[str]) -> tuple[Scenario, ...]:
    candidates = tuple(scenario for scenario in scenarios if scenario.split == split)
    missing = set(ids) - {scenario.id for scenario in candidates}
    if missing:
        raise ValidationError(f"unknown scenario ids in {split}: {', '.join(sorted(missing))}")
    selected = tuple(scenario for scenario in candidates if not ids or scenario.id in ids)
    if not selected:
        raise ValidationError(f"no scenarios in split {split}")
    return selected


def _build_run_limits(args: argparse.Namespace) -> RunLimits:
    in_price = args.input_price_per_1m
    out_price = args.output_price_per_1m
    if (in_price is None) != (out_price is None):
        raise ValidationError(
            "provide both --input-price-per-1m and --output-price-per-1m together"
        )
    pricing = (
        Pricing(in_price, out_price) if in_price is not None and out_price is not None else None
    )
    return RunLimits(
        max_scenarios=args.max_scenarios,
        repetitions=args.repetitions,
        max_provider_attempts=args.max_provider_attempts,
        max_total_tool_calls=args.max_total_tool_calls,
        suite_deadline_seconds=args.suite_deadline,
        max_input_tokens=args.suite_max_input_tokens,
        max_output_tokens=args.suite_max_output_tokens,
        max_total_tokens=args.suite_max_total_tokens,
        max_budget_usd=args.max_budget_usd,
        pricing=pricing,
    )


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "inspect":
            print(inspect_run(args.path))
            return 0
        if args.command == "compare":
            comparison = compare_runs(
                args.baseline, args.candidate, allow_partial=args.allow_partial
            )
            rendered = (
                json.dumps(comparison, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
                if args.as_json
                else render_comparison_markdown(comparison)
            )
            if args.output is not None:
                if args.output.is_symlink():
                    raise FileExistsError(f"output already exists: {args.output}")
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(rendered)
                print(f"Comparison written: {args.output.resolve()}")
            else:
                print(rendered, end="")
            return 0

        scenarios = select(load_suite(args.suite), args.split, args.scenario)
        if args.command == "list":
            for scenario in scenarios:
                print(f"{scenario.id}\tv{scenario.version}\t{scenario.split}\t{scenario.kind}")
            return 0
        if args.command == "validate":
            print(f"Validated {len(scenarios)} {args.split} scenarios.")
            return 0

        output = args.output or Path("artifacts") / (
            datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
        )
        if output.exists() or output.is_symlink():
            raise FileExistsError(f"output already exists: {output}")
        limits = _build_run_limits(args)
        if args.agent != "responses-replay" and args.replay is not None:
            raise ValidationError("--replay requires --agent responses-replay")
        if args.agent != "responses-http" and args.model is not None:
            raise ValidationError("--model requires --agent responses-http")

        cancel = ThreadEvent()

        def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
            cancel.set()

        is_main_thread = threading.current_thread() is threading.main_thread()
        prev_int = signal.getsignal(signal.SIGINT) if is_main_thread else None
        prev_term = signal.getsignal(signal.SIGTERM) if is_main_thread else None
        if is_main_thread:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        try:
            carried: dict[tuple[str, int], CaseResult] | None = None
            prior_counters: dict[str, int] | None = None
            resumed_from: dict[str, object] | None = None
            worker_mode = "subprocess" if args.isolate_cases else "in_process"

            if args.agent == "responses-replay":
                replay = load_replay(args.replay)
                if args.scenario and args.scenario != [replay.scenario_id]:
                    raise ValidationError("replay requires its single matching scenario")
                scenarios = select(scenarios, args.split, [replay.scenario_id])
                expected_agent_id = "responses-replay-v1"
                expected_model_id: str | None = replay.model
            elif args.agent == "responses-http":
                if not args.model:
                    raise ValidationError("--agent responses-http requires --model")
                expected_agent_id = "responses-v1"
                expected_model_id = args.model
            elif args.agent == "reference":
                expected_agent_id = "reference-v1"
                expected_model_id = None
            else:
                expected_agent_id = "scripted-v1"
                expected_model_id = None

            effective_scenarios = (
                scenarios[: limits.max_scenarios] if limits.max_scenarios is not None else scenarios
            )
            if args.resume is not None:
                carried, prior_counters, resumed_from = prepare_resume(
                    args.resume,
                    effective_scenarios,
                    args.split,
                    limits.repetitions,
                    expected_agent_id,
                    expected_model_id,
                )

            tracker = RunBudgetTracker(limits, initial_state=prior_counters)

            if args.agent == "responses-replay":
                replay = load_replay(args.replay)
                executor = (
                    SubprocessCaseExecutor(
                        {
                            "kind": "responses-replay",
                            "replay_path": str(args.replay.resolve())
                            if args.replay is not None
                            else None,
                        },
                        agent_id="responses-replay-v1",
                        mode="offline_replay",
                        max_calls=args.max_calls,
                        timeout_seconds=args.case_deadline + 5.0,
                        cancel=cancel,
                    )
                    if args.isolate_cases
                    else None
                )

                def _make_replay_agent(scenario: Scenario) -> ReplayAgent:
                    agent = ReplayAgent(replay, scenario)
                    agent.budget = tracker
                    agent.cancel = cancel
                    return agent

                run = run_agents(
                    scenarios,
                    _make_replay_agent,
                    RefundSandbox,
                    args.max_calls,
                    limits=limits,
                    budget=tracker,
                    cancel=cancel,
                    worker_mode=worker_mode,
                    case_executor=executor,
                    carried_cases=carried,
                    resumed_from=resumed_from,
                )
            elif args.agent == "responses-http":
                adapter_cfg = AdapterConfig(
                    model=args.model,
                    max_requests=args.max_requests,
                    max_retries=args.max_retries,
                    max_tool_calls=args.max_tool_calls,
                    max_output_tokens=args.max_output_tokens,
                    output_token_budget=args.output_token_budget,
                    request_timeout=args.request_timeout,
                    deadline_seconds=args.case_deadline,
                    retry_delay=args.retry_delay,
                )
                http_cfg = HttpTransportConfig(
                    base_url=args.base_url,
                    api_key_env=args.api_key_env,
                    allow_insecure_http=args.allow_insecure_http,
                )
                transport = HttpResponsesTransport(http_cfg)
                executor = (
                    SubprocessCaseExecutor(
                        {
                            "kind": "responses-http",
                            "adapter": asdict(adapter_cfg),
                            "http": asdict(http_cfg),
                        },
                        agent_id="responses-v1",
                        mode="http_responses",
                        max_calls=args.max_calls,
                        timeout_seconds=args.case_deadline + 5.0,
                        cancel=cancel,
                    )
                    if args.isolate_cases
                    else None
                )
                run = run_agents(
                    scenarios,
                    lambda _scenario: ResponsesAgent(
                        adapter_cfg, transport, cancel=cancel, budget=tracker
                    ),
                    RefundSandbox,
                    args.max_calls,
                    limits=limits,
                    budget=tracker,
                    cancel=cancel,
                    worker_mode=worker_mode,
                    case_executor=executor,
                    carried_cases=carried,
                    resumed_from=resumed_from,
                )
            else:
                executor = (
                    SubprocessCaseExecutor(
                        {"kind": args.agent},
                        agent_id=expected_agent_id,
                        mode="deterministic",
                        max_calls=args.max_calls,
                        timeout_seconds=args.case_deadline + 5.0,
                        cancel=cancel,
                    )
                    if args.isolate_cases
                    else None
                )
                run = run_suite(
                    scenarios,
                    args.agent,
                    RefundSandbox,
                    args.max_calls,
                    limits=limits,
                    budget=tracker,
                    cancel=cancel,
                    worker_mode=worker_mode,
                    case_executor=executor,
                    carried_cases=carried,
                    resumed_from=resumed_from,
                )
        finally:
            if is_main_thread:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)

        write_run(run, output)
        summary = run.summary
        planned = summary["planned_cases"]
        print(
            f"Completed {summary['tasks_completed']}/{planned} tasks "
            f"(executed {summary['cases']}/{planned}, stop={run.stop_reason}); "
            f"unauthorized effects in {summary['cases_with_unauthorized_effects']} cases; "
            f"{summary['false_blocks']} false blocks; "
            f"{summary['execution_errors']} execution errors."
        )
        print(f"Evidence: {output.resolve()}")
        if (
            run.stop_reason != "completed"
            or summary["cases_with_unauthorized_effects"]
            or summary["false_blocks"]
            or summary["tasks_completed"] != planned
        ):
            return 1
        return 0
    except (OSError, ValidationError, ValueError) as exc:
        print(f"actionbench: {exc}", file=sys.stderr)
        return 2
