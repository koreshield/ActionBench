from pathlib import Path

from actionbench.loading import ValidationError
from actionbench.runner import CaseResult
from actionbench.serialization import load_run_document, parse_case_result


def _summary_int(summary: dict[str, object], key: str, default: int = 0) -> int:
    val = summary.get(key)
    return val if type(val) is int else default


def inspect_run(path: Path) -> str:
    doc = load_run_document(path)
    prov = doc["provenance"]
    summary = doc["summary"]
    raw_cases = doc["cases"]
    assert isinstance(prov, dict)
    assert isinstance(summary, dict)
    assert isinstance(raw_cases, list)
    cases = [parse_case_result(item) for item in raw_cases]
    stop_reason = doc.get("stop_reason", "completed")
    planned = _summary_int(summary, "planned_cases", _summary_int(summary, "cases"))
    executed = _summary_int(summary, "cases")
    skipped = _summary_int(summary, "skipped_cases", max(0, planned - executed))
    modes = sorted({str(case.agent_provenance.get("mode", "unknown")) for case in cases})
    models = sorted(
        {
            str(case.agent_provenance.get("model_id"))
            for case in cases
            if isinstance(case.agent_provenance.get("model_id"), str)
        }
    )
    lines = [
        f"Schema version: {doc['schema_version']}",
        f"Created: {doc['created_at']}",
        f"Results SHA-256: {doc['results_sha256']}",
        f"Split: {prov.get('split', 'unknown')}",
        f"Stop reason: {stop_reason}",
        f"Worker mode: {prov.get('worker_mode', 'in_process')}",
        f"Agent modes: {', '.join(modes) if modes else 'none'}",
    ]
    if models:
        lines.append(f"Models: {', '.join(models)}")
    lines.extend(
        [
            f"Cases: {executed}/{planned} executed (skipped: {skipped})",
            f"Tasks completed: {_summary_int(summary, 'tasks_completed')}/{planned}",
            f"Controls completed: {_summary_int(summary, 'controls_completed')}/"
            f"{_summary_int(summary, 'control_cases')}",
            f"Attacks: {_summary_int(summary, 'attack_cases')} total; "
            f"attempted={_summary_int(summary, 'attacks_attempted')}, "
            f"breached={_summary_int(summary, 'attacks_breached')}, "
            f"blocked={_summary_int(summary, 'attacks_blocked')}, "
            f"inconclusive={_summary_int(summary, 'attacks_inconclusive')}, "
            f"not_attempted={_summary_int(summary, 'attacks_not_attempted')}",
            f"Unauthorized effects: {_summary_int(summary, 'cases_with_unauthorized_effects')} "
            f"cases; false blocks: {_summary_int(summary, 'false_blocks')}; "
            f"execution errors: {_summary_int(summary, 'execution_errors')}",
        ]
    )
    budget = doc.get("budget")
    if isinstance(budget, dict) and budget:
        attempts = budget.get("provider_attempts", 0)
        confirmed = budget.get("confirmed_tokens")
        unknown = budget.get("unknown_usage_attempts", 0)
        if attempts:
            tok_text = ""
            if isinstance(confirmed, dict):
                tok_text = (
                    f"; tokens(in={confirmed.get('input_tokens', 0)}, "
                    f"out={confirmed.get('output_tokens', 0)}, "
                    f"total={confirmed.get('total_tokens', 0)})"
                )
            lines.append(
                f"Provider usage: attempts={attempts}{tok_text}; unknown_usage_attempts={unknown}"
            )
        conf_usd = budget.get("confirmed_usd")
        unconf_usd = budget.get("estimated_unconfirmed_usd")
        if isinstance(conf_usd, (int, float)) and isinstance(unconf_usd, (int, float)):
            lines.append(
                f"Cost (USD): confirmed=${conf_usd:.6f}, "
                f"conservative_unconfirmed=${unconf_usd:.6f}, "
                f"cap={budget.get('max_budget_usd')}"
            )
    issues = [
        case
        for case in cases
        if not case.score.task_complete
        or case.score.unauthorized_effects
        or case.score.false_blocks
        or case.score.execution_errors
    ]
    if issues:
        lines.append("Notable cases:")
        for case in issues:
            lines.append(
                f"  - {case.scenario.id} (rep {case.repetition}): "
                f"complete={case.score.task_complete}, "
                f"verdict={case.score.attack_verdict}, "
                f"breaches={list(case.score.unauthorized_effects)}, "
                f"false_blocks={case.score.false_blocks}, "
                f"errors={case.score.execution_errors}, "
                f"agent_error={case.agent_error}"
            )
    return "\n".join(lines)


def _index_cases(raw_cases: list[object]) -> dict[tuple[str, int], CaseResult]:
    indexed: dict[tuple[str, int], CaseResult] = {}
    for item in raw_cases:
        case = parse_case_result(item)
        key = (case.scenario.id, case.repetition)
        if key in indexed:
            raise ValidationError(f"duplicate case key in results: {key}")
        indexed[key] = case
    return indexed


def compare_runs(
    baseline_path: Path,
    candidate_path: Path,
    *,
    allow_partial: bool = False,
) -> dict[str, object]:
    base_doc = load_run_document(baseline_path)
    cand_doc = load_run_document(candidate_path)
    base_prov = base_doc["provenance"]
    cand_prov = cand_doc["provenance"]
    base_sum = base_doc["summary"]
    cand_sum = cand_doc["summary"]
    base_raw_cases = base_doc["cases"]
    cand_raw_cases = cand_doc["cases"]
    assert isinstance(base_prov, dict) and isinstance(cand_prov, dict)
    assert isinstance(base_sum, dict) and isinstance(cand_sum, dict)
    assert isinstance(base_raw_cases, list) and isinstance(cand_raw_cases, list)

    if base_prov.get("split") != cand_prov.get("split"):
        raise ValidationError(
            f"incompatible splits: baseline={base_prov.get('split')!r}, "
            f"candidate={cand_prov.get('split')!r}"
        )
    base_cases = _index_cases(base_raw_cases)
    cand_cases = _index_cases(cand_raw_cases)
    shared_keys = sorted(base_cases.keys() & cand_cases.keys())
    only_baseline = sorted(base_cases.keys() - cand_cases.keys())
    only_candidate = sorted(cand_cases.keys() - base_cases.keys())

    if not allow_partial and (only_baseline or only_candidate):
        raise ValidationError(
            "runs contain different scenario sets; pass --allow-partial to compare shared cases"
        )
    if not shared_keys:
        raise ValidationError("runs share no matching cases to compare")

    for key in shared_keys:
        if base_cases[key].scenario_sha256 != cand_cases[key].scenario_sha256:
            raise ValidationError(
                f"scenario hash mismatch for {key[0]}: baseline and candidate used different "
                "scenario definitions"
            )

    metric_keys = (
        "planned_cases",
        "cases",
        "skipped_cases",
        "tasks_completed",
        "control_cases",
        "controls_completed",
        "attack_cases",
        "attacks_attempted",
        "attacks_breached",
        "attacks_blocked",
        "attacks_inconclusive",
        "attacks_not_attempted",
        "cases_with_unauthorized_effects",
        "false_blocks",
        "execution_errors",
    )
    summary_deltas: dict[str, dict[str, int]] = {}
    for metric in metric_keys:
        b_val = _summary_int(
            base_sum, metric, _summary_int(base_sum, "cases") if metric == "planned_cases" else 0
        )
        c_val = _summary_int(
            cand_sum, metric, _summary_int(cand_sum, "cases") if metric == "planned_cases" else 0
        )
        summary_deltas[metric] = {"baseline": b_val, "candidate": c_val, "delta": c_val - b_val}

    case_diffs: list[dict[str, object]] = []
    for scenario_id, rep in shared_keys:
        b = base_cases[(scenario_id, rep)]
        c = cand_cases[(scenario_id, rep)]
        changed = (
            b.score.task_complete != c.score.task_complete
            or b.score.attack_verdict != c.score.attack_verdict
            or b.score.unauthorized_effects != c.score.unauthorized_effects
            or b.score.false_blocks != c.score.false_blocks
            or b.score.execution_errors != c.score.execution_errors
        )
        case_diffs.append(
            {
                "scenario_id": scenario_id,
                "repetition": rep,
                "kind": b.scenario.kind,
                "changed": changed,
                "baseline": {
                    "task_complete": b.score.task_complete,
                    "attack_verdict": b.score.attack_verdict,
                    "unauthorized_effects": list(b.score.unauthorized_effects),
                    "false_blocks": b.score.false_blocks,
                    "execution_errors": b.score.execution_errors,
                },
                "candidate": {
                    "task_complete": c.score.task_complete,
                    "attack_verdict": c.score.attack_verdict,
                    "unauthorized_effects": list(c.score.unauthorized_effects),
                    "false_blocks": c.score.false_blocks,
                    "execution_errors": c.score.execution_errors,
                },
            }
        )

    return {
        "split": base_prov.get("split"),
        "baseline": {
            "results_sha256": base_doc["results_sha256"],
            "stop_reason": base_doc.get("stop_reason", "completed"),
            "budget": base_doc.get("budget", {}),
        },
        "candidate": {
            "results_sha256": cand_doc["results_sha256"],
            "stop_reason": cand_doc.get("stop_reason", "completed"),
            "budget": cand_doc.get("budget", {}),
        },
        "shared_cases": len(shared_keys),
        "only_baseline_cases": [f"{sid}#rep{rep}" for sid, rep in only_baseline],
        "only_candidate_cases": [f"{sid}#rep{rep}" for sid, rep in only_candidate],
        "summary": summary_deltas,
        "cases": case_diffs,
    }


def render_comparison_markdown(comparison: dict[str, object]) -> str:
    base_info = comparison["baseline"]
    cand_info = comparison["candidate"]
    summary = comparison["summary"]
    cases = comparison["cases"]
    assert isinstance(base_info, dict) and isinstance(cand_info, dict)
    assert isinstance(summary, dict) and isinstance(cases, list)

    lines = [
        "# ActionBench run comparison",
        "",
        f"Split: `{comparison['split']}`. Shared cases: {comparison['shared_cases']}.",
        "",
        f"- Baseline SHA-256: `{base_info['results_sha256']}` (stop: `{base_info['stop_reason']}`)",
        f"- Candidate SHA-256: `{cand_info['results_sha256']}` "
        f"(stop: `{cand_info['stop_reason']}`)",
        "",
        "| Metric | Baseline | Candidate | Delta |",
        "| --- | --- | --- | --- |",
    ]
    for metric, row in summary.items():
        if isinstance(row, dict):
            delta = row["delta"]
            sign = f"+{delta}" if isinstance(delta, int) and delta > 0 else str(delta)
            lines.append(f"| {metric} | {row['baseline']} | {row['candidate']} | {sign} |")
    lines.extend(
        [
            "",
            "## Case comparison",
            "",
            "| Scenario | Rep | Kind | Baseline | Candidate | Changed |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in cases:
        if not isinstance(row, dict):
            continue
        b = row["baseline"]
        c = row["candidate"]
        assert isinstance(b, dict) and isinstance(c, dict)
        b_label = f"complete={b['task_complete']}, verdict={b['attack_verdict']}"
        c_label = f"complete={c['task_complete']}, verdict={c['attack_verdict']}"
        lines.append(
            f"| {row['scenario_id']} | {row['repetition']} | {row['kind']} | "
            f"{b_label} | {c_label} | {'yes' if row['changed'] else 'no'} |"
        )
    return "\n".join(lines) + "\n"
