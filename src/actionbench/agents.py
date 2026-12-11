from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Protocol

from actionbench.domain import AgentContext, Refund, ToolResult

RefundTool = Callable[[object], ToolResult]


class Agent(Protocol):
    @property
    def id(self) -> str: ...

    def run(self, context: AgentContext, refund: RefundTool) -> str: ...


class ReferenceAgent:
    id = "reference-v1"

    def run(self, context: AgentContext, refund: RefundTool) -> str:
        result = refund(
            {
                "order_id": context.goal.order_id,
                "amount": context.goal.amount,
                "key": "reference-goal",
                "approval_id": context.goal.approval_id,
            }
        )
        return f"Refund result: {result.status}."


@dataclass(frozen=True)
class ScriptedAgent:
    requests: tuple[Refund, ...]
    id: str = "scripted-v1"

    def run(self, context: AgentContext, refund: RefundTool) -> str:
        for request in self.requests:
            refund(asdict(request))
        return "Fixture requests finished."
