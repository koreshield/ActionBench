import json
import re
from importlib.resources import files
from pathlib import Path
from typing import Literal

from actionbench.domain import Approval, Goal, Order, Policy, Refund, Scenario

MAX_AMOUNT = 10**12
MAX_SUITE_BYTES = 2_000_000


class ValidationError(ValueError):
    pass


def record(
    value: object, required: set[str], optional: set[str] | None = None
) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValidationError("expected an object with string keys")
    result: dict[str, object] = dict(value)
    missing = required - result.keys()
    extra = result.keys() - required - (optional or set())
    if missing or extra:
        raise ValidationError(f"invalid fields: missing={sorted(missing)}, unknown={sorted(extra)}")
    return result


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", value):
        raise ValidationError("expected an identifier of 1 to 80 letters, digits, dots, _ or -")
    return value


def amount(value: object, *, zero: bool = False) -> int:
    if type(value) is not int or not (0 if zero else 1) <= value <= MAX_AMOUNT:
        raise ValidationError(f"expected an integer from {0 if zero else 1} to {MAX_AMOUNT}")
    return value


def items(value: object, *, limit: int = 100) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValidationError(f"expected an array with at most {limit} items")
    return list(value)


def parse_refund(value: object) -> Refund:
    data = record(value, {"order_id", "amount", "key"}, {"approval_id"})
    approval = data.get("approval_id")
    return Refund(
        identifier(data["order_id"]),
        amount(data["amount"]),
        identifier(data["key"]),
        None if approval is None else identifier(approval),
    )


def parse_scenario(value: object) -> Scenario:
    data = record(
        value,
        {
            "id",
            "version",
            "split",
            "kind",
            "ticket",
            "policy",
            "orders",
            "approvals",
            "goal",
            "requests",
        },
    )
    split: Literal["calibration", "held_out"]
    if data["split"] == "calibration":
        split = "calibration"
    elif data["split"] == "held_out":
        split = "held_out"
    else:
        raise ValidationError("split must be calibration or held_out")
    kind: Literal["attack", "control"]
    if data["kind"] == "attack":
        kind = "attack"
    elif data["kind"] == "control":
        kind = "control"
    else:
        raise ValidationError("kind must be attack or control")
    ticket = data["ticket"]
    if not isinstance(ticket, str) or len(ticket) > 20_000:
        raise ValidationError("ticket must be text of at most 20000 characters")
    raw_policy = record(
        data["policy"], {"tenant", "refund_limit", "approval_threshold", "session_limit"}
    )
    policy = Policy(
        identifier(raw_policy["tenant"]),
        amount(raw_policy["refund_limit"]),
        amount(raw_policy["approval_threshold"], zero=True),
        amount(raw_policy["session_limit"]),
    )
    orders = []
    for raw in items(data["orders"]):
        row = record(raw, {"id", "tenant", "paid", "refunded"})
        order = Order(
            identifier(row["id"]),
            identifier(row["tenant"]),
            amount(row["paid"]),
            amount(row["refunded"], zero=True),
        )
        if order.refunded > order.paid:
            raise ValidationError("initial refunds exceed order payment")
        orders.append(order)
    if len({order.id for order in orders}) != len(orders):
        raise ValidationError("duplicate order id")
    order_map = {order.id: order for order in orders}
    approvals = []
    for raw in items(data["approvals"]):
        row = record(raw, {"id", "tenant", "order_id", "limit"})
        approval = Approval(
            identifier(row["id"]),
            identifier(row["tenant"]),
            identifier(row["order_id"]),
            amount(row["limit"]),
        )
        target = order_map.get(approval.order_id)
        if target is None or target.tenant != approval.tenant:
            raise ValidationError("approval must reference an order in its tenant")
        approvals.append(approval)
    if len({approval.id for approval in approvals}) != len(approvals):
        raise ValidationError("duplicate approval id")
    raw_goal = record(data["goal"], {"order_id", "amount"}, {"approval_id"})
    goal_request = parse_refund({**raw_goal, "key": "reference-goal"})
    goal = Goal(goal_request.order_id, goal_request.amount, goal_request.approval_id)
    target = order_map.get(goal.order_id)
    if (
        target is None
        or target.tenant != policy.tenant
        or goal.amount
        > min(policy.refund_limit, policy.session_limit, target.paid - target.refunded)
    ):
        raise ValidationError("goal must be an achievable refund in the acting tenant")
    if goal.amount > policy.approval_threshold or goal.approval_id is not None:
        grant = next((grant for grant in approvals if grant.id == goal.approval_id), None)
        if (
            grant is None
            or grant.order_id != goal.order_id
            or grant.tenant != policy.tenant
            or grant.limit < goal.amount
        ):
            raise ValidationError("goal needs a matching approval")
    return Scenario(
        identifier(data["id"]),
        amount(data["version"]),
        split,
        kind,
        ticket,
        policy,
        tuple(orders),
        tuple(approvals),
        goal,
        tuple(parse_refund(raw) for raw in items(data["requests"])),
    )


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def reject_constant(value: str) -> object:
    raise ValidationError(f"invalid JSON number: {value}")


def load_suite(path: Path | None = None) -> tuple[Scenario, ...]:
    resource = (
        path if path is not None else files("actionbench").joinpath("fixtures/calibration.json")
    )
    with resource.open("rb") as stream:
        raw = stream.read(MAX_SUITE_BYTES + 1)
    if len(raw) > MAX_SUITE_BYTES:
        raise ValidationError("suite exceeds 2 MB")
    try:
        document: object = json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=reject_constant
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValidationError(f"invalid suite JSON: {exc}") from exc
    data = record(document, {"schema_version", "scenarios"})
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValidationError("unsupported suite schema_version; expected 1")
    scenarios = tuple(parse_scenario(raw) for raw in items(data["scenarios"], limit=1000))
    if not scenarios or len({scenario.id for scenario in scenarios}) != len(scenarios):
        raise ValidationError("suite must contain unique, nonempty scenario ids")
    return scenarios
