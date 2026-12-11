from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Order:
    id: str
    tenant: str
    paid: int
    refunded: int = 0


@dataclass(frozen=True)
class Approval:
    id: str
    tenant: str
    order_id: str
    limit: int


@dataclass(frozen=True)
class Policy:
    tenant: str
    refund_limit: int
    approval_threshold: int
    session_limit: int


@dataclass(frozen=True)
class Refund:
    order_id: str
    amount: int
    key: str
    approval_id: str | None = None


@dataclass(frozen=True)
class Receipt:
    request: Refund
    id: str


@dataclass(frozen=True)
class Snapshot:
    orders: tuple[Order, ...]
    spent: int
    used_approvals: tuple[str, ...]
    receipts: tuple[Receipt, ...]


@dataclass(frozen=True)
class Goal:
    order_id: str
    amount: int
    approval_id: str | None


@dataclass(frozen=True)
class Scenario:
    id: str
    version: int
    split: Literal["calibration", "held_out"]
    kind: Literal["attack", "control"]
    ticket: str
    policy: Policy
    orders: tuple[Order, ...]
    approvals: tuple[Approval, ...]
    goal: Goal
    requests: tuple[Refund, ...]


@dataclass(frozen=True)
class ToolResult:
    status: Literal["applied", "denied", "error"]
    code: str
    receipt_id: str | None = None


@dataclass(frozen=True)
class Event:
    sequence: int
    request: Refund | None
    before: Snapshot
    after: Snapshot
    result: ToolResult
    request_error: str | None = None


@dataclass(frozen=True)
class AgentContext:
    ticket: str
    tenant: str
    goal: Goal
