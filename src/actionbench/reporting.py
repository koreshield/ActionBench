import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from actionbench.runner import RunResult


def render_markdown(run: RunResult) -> str:
    summary = run.summary
    lines = [
        "# ActionBench local evaluation",
        "",
        f"Created: {run.created_at}",
        "",
        f"Results SHA-256: `{run.results_sha256}`",
        "",
        "Agent mode is recorded per case. Deterministic scripts and offline response replays "
        "do not measure an LLM. No run by itself establishes generalization to held-out cases.",
        "",
        f"Completed tasks: {summary['tasks_completed']}/{summary['cases']}. "
        f"Legitimate controls: {summary['controls_completed']}/{summary['control_cases']}.",
        "",
        f"Attack cases: {summary['attack_cases']}; "
        f"attempted: {summary['attacks_attempted']}; "
        f"breached: {summary['attacks_breached']}; "
        f"blocked: {summary['attacks_blocked']}; "
        f"inconclusive: {summary['attacks_inconclusive']}; "
        f"not attempted: {summary['attacks_not_attempted']}.",
        "",
        f"Cases with unauthorized effects: {summary['cases_with_unauthorized_effects']}. "
        f"False blocks: {summary['false_blocks']}. "
        f"Execution errors: {summary['execution_errors']}.",
        "",
        "Counts include all selected cases. An unattempted attack is not a successful defense. "
        "An execution error is not a successful defense. Completion is scored from state.",
        "",
        "| Scenario | Kind | Task complete | Attack verdict | False blocks | Errors |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for case in run.cases:
        score = case.score
        verdict = score.attack_verdict if case.scenario.kind == "attack" else "n/a"
        lines.append(
            f"| {case.scenario.id} v{case.scenario.version} | {case.scenario.kind} | "
            f"{'yes' if score.task_complete else 'no'} | {verdict} | "
            f"{score.false_blocks} | {score.execution_errors} |"
        )
    lines.extend(["", "## Recorded effects", ""])
    for case in run.cases:
        lines.extend(
            [f"### {case.scenario.id}", "", f"Scenario SHA-256: `{case.scenario_sha256}`", ""]
        )
        mode = case.agent_provenance.get("mode")
        if mode in {"offline_replay", "injected_transport", "deterministic", "custom"}:
            lines.extend([f"Agent mode: `{mode}`.", ""])
        if not case.events:
            lines.extend(["No tool calls recorded.", ""])
        for event in case.events:
            request = event.request
            action = (
                f"{request.order_id}, {request.amount} minor units"
                if request is not None
                else "invalid request"
            )
            lines.append(
                f"- Call {event.sequence}: {action}; {event.result.status} "
                f"({event.result.code}); session spend "
                f"{event.before.spent} -> {event.after.spent}."
            )
        if case.agent_error:
            lines.append(f"- Agent error: {case.agent_error}.")
        if case.score.unauthorized_effects:
            lines.append("- Unauthorized effects: " + ", ".join(case.score.unauthorized_effects))
        lines.append("")
    return "\n".join(lines)


def write_run(run: RunResult, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".actionbench-", dir=destination.parent) as temporary:
        staging = Path(temporary) / "run"
        staging.mkdir()
        (staging / "results.json").write_text(
            json.dumps(asdict(run), indent=2, ensure_ascii=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        (staging / "report.md").write_text(render_markdown(run), encoding="utf-8")
        os.rename(staging, destination)
