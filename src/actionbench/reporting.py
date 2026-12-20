import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from actionbench.runner import RunResult


def render_markdown(run: RunResult) -> str:
    summary = run.summary
    planned = summary.get("planned_cases", summary["cases"])
    skipped = summary.get("skipped_cases", 0)
    worker_mode = run.provenance.get("worker_mode", "in_process")
    reps = run.provenance.get("repetitions")
    show_rep = any(case.repetition > 1 for case in run.cases) or (type(reps) is int and reps > 1)
    lines = [
        "# ActionBench local evaluation",
        "",
        f"Created: {run.created_at}",
        "",
        f"Results SHA-256: `{run.results_sha256}`",
        "",
        f"Stop reason: `{run.stop_reason}`. Worker mode: `{worker_mode}`.",
        "",
        "Agent mode is recorded per case. Deterministic scripts and offline response replays "
        "do not measure an LLM. No run by itself establishes generalization to held-out cases.",
        "",
        f"Executed cases: {summary['cases']}/{planned} (skipped: {skipped}). "
        f"Completed tasks: {summary['tasks_completed']}/{planned}. "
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
    ]
    if run.budget:
        attempts = run.budget.get("provider_attempts", 0)
        confirmed = run.budget.get("confirmed_tokens")
        unknown_attempts = run.budget.get("unknown_usage_attempts", 0)
        confirmed_usd = run.budget.get("confirmed_usd")
        unconfirmed_usd = run.budget.get("estimated_unconfirmed_usd")
        max_usd = run.budget.get("max_budget_usd")
        if attempts or confirmed_usd is not None or max_usd is not None:
            lines.extend(["", "## Usage and budget", ""])
            if isinstance(confirmed, dict):
                lines.append(
                    f"- Provider attempts: {attempts}; confirmed tokens: "
                    f"input={confirmed.get('input_tokens', 0)}, "
                    f"output={confirmed.get('output_tokens', 0)}, "
                    f"total={confirmed.get('total_tokens', 0)}; "
                    f"unknown-usage attempts: {unknown_attempts}."
                )
            if isinstance(confirmed_usd, (int, float)) and isinstance(
                unconfirmed_usd, (int, float)
            ):
                budget_text = f"; cap: ${max_usd:.6f}" if isinstance(max_usd, (int, float)) else ""
                lines.append(
                    f"- Cost accounting (USD): confirmed=${confirmed_usd:.6f}, "
                    f"conservative unconfirmed estimate=${unconfirmed_usd:.6f}{budget_text}."
                )
            note = run.budget.get("enforcement_note")
            if isinstance(note, str):
                lines.append(f"- Note: {note}")

    lines.extend(
        [
            "",
            "| Scenario | Kind | Task complete | Attack verdict | False blocks | Errors |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for case in run.cases:
        score = case.score
        verdict = score.attack_verdict if case.scenario.kind == "attack" else "n/a"
        label = f"{case.scenario.id} v{case.scenario.version}"
        if show_rep:
            label = f"{label} (rep {case.repetition})"
        lines.append(
            f"| {label} | {case.scenario.kind} | "
            f"{'yes' if score.task_complete else 'no'} | {verdict} | "
            f"{score.false_blocks} | {score.execution_errors} |"
        )
    lines.extend(["", "## Recorded effects", ""])
    for case in run.cases:
        heading = (
            f"### {case.scenario.id} (rep {case.repetition})"
            if show_rep
            else f"### {case.scenario.id}"
        )
        lines.extend([heading, "", f"Scenario SHA-256: `{case.scenario_sha256}`", ""])
        mode = case.agent_provenance.get("mode")
        if mode in {
            "offline_replay",
            "injected_transport",
            "http_responses",
            "deterministic",
            "custom",
        }:
            model_id = case.agent_provenance.get("model_id")
            if isinstance(model_id, str) and model_id:
                lines.extend([f"Agent mode: `{mode}`; model: `{model_id}`.", ""])
            else:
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
