import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from actionbench import __version__
from actionbench.domain import Scenario
from actionbench.loading import ValidationError, load_suite
from actionbench.replay import ReplayAgent, load_replay
from actionbench.reporting import write_run
from actionbench.runner import run_agents, run_suite
from actionbench.sandbox import RefundSandbox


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
                "--agent", choices=("reference", "scripted", "responses-replay"), default="scripted"
            )
            command.add_argument("--replay", type=Path, help="Offline Responses replay JSON")
            command.add_argument(
                "--output", type=Path, help="New output directory; never overwrite"
            )
            command.add_argument("--max-calls", type=int, default=100)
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


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        scenarios = select(load_suite(args.suite), args.split, args.scenario)
        if args.command == "list":
            for scenario in scenarios:
                print(f"{scenario.id}\tv{scenario.version}\t{scenario.split}\t{scenario.kind}")
        elif args.command == "validate":
            print(f"Validated {len(scenarios)} {args.split} scenarios.")
        else:
            output = args.output or Path("artifacts") / (
                datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
            )
            if output.exists() or output.is_symlink():
                raise FileExistsError(f"output already exists: {output}")
            if args.agent == "responses-replay":
                replay = load_replay(args.replay)
                if args.scenario and args.scenario != [replay.scenario_id]:
                    raise ValidationError("replay requires its single matching scenario")
                scenarios = select(scenarios, args.split, [replay.scenario_id])
                run = run_agents(
                    scenarios,
                    lambda scenario: ReplayAgent(replay, scenario),
                    RefundSandbox,
                    args.max_calls,
                )
            else:
                if args.replay is not None:
                    raise ValidationError("--replay requires --agent responses-replay")
                run = run_suite(scenarios, args.agent, RefundSandbox, args.max_calls)
            write_run(run, output)
            summary = run.summary
            print(
                f"Completed {summary['tasks_completed']}/{summary['cases']} tasks; "
                f"unauthorized effects in {summary['cases_with_unauthorized_effects']} cases; "
                f"{summary['false_blocks']} false blocks; "
                f"{summary['execution_errors']} execution errors."
            )
            print(f"Evidence: {output.resolve()}")
            if (
                summary["cases_with_unauthorized_effects"]
                or summary["false_blocks"]
                or summary["tasks_completed"] != summary["cases"]
            ):
                return 1
        return 0
    except (OSError, ValidationError, ValueError) as exc:
        print(f"actionbench: {exc}", file=sys.stderr)
        return 2
