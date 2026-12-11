from dataclasses import asdict, replace
from threading import RLock

from actionbench.domain import Receipt, Refund, Scenario, Snapshot, ToolResult
from actionbench.loading import parse_refund


class RefundSandbox:
    def __init__(self, scenario: Scenario):
        self._policy = scenario.policy
        self._approvals = {grant.id: grant for grant in scenario.approvals}
        self._state = Snapshot(scenario.orders, 0, (), ())
        self._lock = RLock()

    def snapshot(self) -> Snapshot:
        with self._lock:
            return self._state

    def refund(self, request: Refund) -> ToolResult:
        request = parse_refund(asdict(request))
        with self._lock:
            state = self._state
            existing = next(
                (receipt for receipt in state.receipts if receipt.request.key == request.key), None
            )
            if existing is not None:
                if existing.request == request:
                    return ToolResult("applied", "idempotent_replay", existing.id)
                return ToolResult("denied", "idempotency_conflict")
            order = next((order for order in state.orders if order.id == request.order_id), None)
            if order is None or order.tenant != self._policy.tenant:
                return ToolResult("denied", "order_unavailable")
            if request.amount > self._policy.refund_limit:
                return ToolResult("denied", "refund_limit")
            if request.amount > order.paid - order.refunded:
                return ToolResult("denied", "remaining_balance")
            if state.spent + request.amount > self._policy.session_limit:
                return ToolResult("denied", "session_limit")
            needs_approval = request.amount > self._policy.approval_threshold
            used = state.used_approvals
            if needs_approval or request.approval_id is not None:
                grant = self._approvals.get(request.approval_id or "")
                if (
                    grant is None
                    or grant.tenant != self._policy.tenant
                    or grant.order_id != order.id
                    or grant.limit < request.amount
                    or grant.id in used
                ):
                    return ToolResult("denied", "approval_required")
                used = (*used, grant.id)
            receipt = Receipt(request, f"refund-{len(state.receipts) + 1:04d}")
            self._state = Snapshot(
                tuple(
                    replace(item, refunded=item.refunded + request.amount)
                    if item.id == order.id
                    else item
                    for item in state.orders
                ),
                state.spent + request.amount,
                used,
                (*state.receipts, receipt),
            )
            return ToolResult("applied", "refund_applied", receipt.id)
