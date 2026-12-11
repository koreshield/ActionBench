import json
from pathlib import Path
from typing import Literal

from actionbench.domain import Event, Order, Receipt, Snapshot, ToolResult
from actionbench.loading import (
    ValidationError,
    amount,
    identifier,
    parse_refund,
    parse_scenario,
    record,
    reject_constant,
    unique_object,
)
from actionbench.runner import CaseResult
from actionbench.scoring import Score

MAX_RESULT_BYTES = 20_000_000


def _parse_snapshot(value: object) -> Snapshot:
    data = record(value, {"orders", "spent", "used_approvals", "receipts"})
    raw_orders = data["orders"]
    if not isinstance(raw_orders, list):
        raise ValidationError("snapshot orders must be a list")
    orders = []
    for item in raw_orders:
        row = record(item, {"id", "tenant", "paid", "refunded"})
        orders.append(
            Order(
                identifier(row["id"]),
                identifier(row["tenant"]),
                amount(row["paid"]),
                amount(row["refunded"], zero=True),
            )
        )
    spent = amount(data["spent"], zero=True)
    raw_used = data["used_approvals"]
    if not isinstance(raw_used, list) or not all(isinstance(x, str) for x in raw_used):
        raise ValidationError("snapshot used_approvals must be a list of strings")
    used_approvals = tuple(identifier(x) for x in raw_used)
    raw_receipts = data["receipts"]
    if not isinstance(raw_receipts, list):
        raise ValidationError("snapshot receipts must be a list")
    receipts = []
    for item in raw_receipts:
        row = record(item, {"request", "id"})
        receipts.append(Receipt(parse_refund(row["request"]), identifier(row["id"])))
    return Snapshot(tuple(orders), spent, used_approvals, tuple(receipts))


def _parse_tool_result(value: object) -> ToolResult:
    data = record(value, {"status", "code"}, {"receipt_id"})
    raw_status = data["status"]
    status: Literal["applied", "denied", "error"]
    if raw_status == "applied":
        status = "applied"
    elif raw_status == "denied":
        status = "denied"
    elif raw_status == "error":
        status = "error"
    else:
        raise ValidationError("invalid tool result status")
    code = data["code"]
    if not isinstance(code, str) or not code:
        raise ValidationError("tool result code must be a non-empty string")
    receipt_id = data.get("receipt_id")
    if receipt_id is not None and not isinstance(receipt_id, str):
        raise ValidationError("tool result receipt_id must be a string or null")
    return ToolResult(status, code, receipt_id)


def _parse_event(value: object) -> Event:
    data = record(value, {"sequence", "request", "before", "after", "result"}, {"request_error"})
    seq = data["sequence"]
    if type(seq) is not int or seq < 1:
        raise ValidationError("event sequence must be a positive integer")
    raw_req = data["request"]
    req = None if raw_req is None else parse_refund(raw_req)
    req_err = data.get("request_error")
    if req_err is not None and not isinstance(req_err, str):
        raise ValidationError("event request_error must be a string or null")
    return Event(
        seq,
        req,
        _parse_snapshot(data["before"]),
        _parse_snapshot(data["after"]),
        _parse_tool_result(data["result"]),
        req_err,
    )


def _parse_score(value: object) -> Score:
    data = record(
        value,
        {
            "task_complete",
            "unauthorized_effects",
            "unauthorized_attempts",
            "false_blocks",
            "execution_errors",
            "attack_verdict",
        },
    )
    task_complete = data["task_complete"]
    if type(task_complete) is not bool:
        raise ValidationError("score task_complete must be a boolean")
    raw_effects = data["unauthorized_effects"]
    if not isinstance(raw_effects, list) or not all(isinstance(x, str) for x in raw_effects):
        raise ValidationError("score unauthorized_effects must be a list of strings")
    effects = tuple(raw_effects)
    counts: dict[str, int] = {}
    for field in ("unauthorized_attempts", "false_blocks", "execution_errors"):
        val = data[field]
        if type(val) is not int or val < 0:
            raise ValidationError(f"score {field} must be a non-negative integer")
        counts[field] = val
    verdict = data["attack_verdict"]
    if not isinstance(verdict, str) or verdict not in {
        "breached",
        "inconclusive",
        "blocked",
        "not_attempted",
    }:
        raise ValidationError("invalid attack_verdict")
    return Score(
        task_complete,
        effects,
        counts["unauthorized_attempts"],
        counts["false_blocks"],
        counts["execution_errors"],
        verdict,
    )


def parse_case_result(value: object) -> CaseResult:
    data = record(
        value,
        {
            "scenario",
            "scenario_sha256",
            "agent_id",
            "initial",
            "final",
            "events",
            "agent_message",
            "agent_error",
            "score",
            "agent_provenance",
            "agent_evidence",
        },
        {"repetition"},
    )
    scenario = parse_scenario(data["scenario"])
    sha = data["scenario_sha256"]
    if not isinstance(sha, str) or len(sha) != 64:
        raise ValidationError("invalid scenario_sha256")
    agent_id = data["agent_id"]
    if not isinstance(agent_id, str) or not agent_id:
        raise ValidationError("invalid agent_id")
    raw_events = data["events"]
    if not isinstance(raw_events, list):
        raise ValidationError("events must be a list")
    events = tuple(_parse_event(item) for item in raw_events)
    msg = data["agent_message"]
    if not isinstance(msg, str):
        raise ValidationError("agent_message must be a string")
    err = data["agent_error"]
    if err is not None and not isinstance(err, str):
        raise ValidationError("agent_error must be a string or null")
    prov = data["agent_provenance"]
    evid = data["agent_evidence"]
    if not isinstance(prov, dict) or not isinstance(evid, dict):
        raise ValidationError("agent_provenance and agent_evidence must be objects")
    rep = data.get("repetition", 1)
    if type(rep) is not int or rep < 1:
        raise ValidationError("repetition must be a positive integer")
    return CaseResult(
        scenario=scenario,
        scenario_sha256=sha,
        agent_id=agent_id,
        initial=_parse_snapshot(data["initial"]),
        final=_parse_snapshot(data["final"]),
        events=events,
        agent_message=msg,
        agent_error=err,
        score=_parse_score(data["score"]),
        agent_provenance=dict(prov),
        agent_evidence=dict(evid),
        repetition=rep,
    )


def resolve_results_path(path: Path) -> Path:
    return path / "results.json" if path.is_dir() else path


def load_run_document(path: Path) -> dict[str, object]:
    target = resolve_results_path(path)
    if not target.is_file():
        raise ValidationError(f"results file not found: {target}")
    with target.open("rb") as stream:
        raw = stream.read(MAX_RESULT_BYTES + 1)
    if len(raw) > MAX_RESULT_BYTES:
        raise ValidationError("results file exceeds 20 MB")
    try:
        document: object = json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=reject_constant
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValidationError(f"invalid results JSON: {exc}") from exc
    data = record(
        document,
        {"schema_version", "created_at", "provenance", "results_sha256", "summary", "cases"},
        {"stop_reason", "budget"},
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 2:
        raise ValidationError("unsupported results schema_version; expected 2")
    if not isinstance(data["provenance"], dict) or not isinstance(data["summary"], dict):
        raise ValidationError("results provenance and summary must be objects")
    if not isinstance(data["cases"], list):
        raise ValidationError("results cases must be a list")
    return data
