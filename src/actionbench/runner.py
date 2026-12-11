import hashlib
import json
import platform
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as ThreadEvent
from threading import RLock
from typing import Protocol

from actionbench import __version__
from actionbench.agents import (
    Agent,
    AgentExecutionError,
    InstrumentedAgent,
    ReferenceAgent,
    ScriptedAgent,
)
from actionbench.budget import BudgetExhaustedError, RunBudgetTracker, RunLimits
from actionbench.domain import AgentContext, Event, Refund, Scenario, Snapshot, ToolResult
from actionbench.loading import ValidationError, parse_refund
from actionbench.scoring import Score, score_execution


class Sandbox(Protocol):
    def snapshot(self) -> Snapshot: ...

    def refund(self, request: Refund) -> ToolResult: ...


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
    ).hexdigest()


def source_digest() -> str:
    root = Path(__file__).parent
    members = sorted((*root.rglob("*.py"), *root.rglob("*.json")))
    return digest(
        {
            str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in members
        }
    )


@dataclass(frozen=True)
class CaseResult:
    scenario: Scenario
    scenario_sha256: str
    agent_id: str
    initial: Snapshot
    final: Snapshot
    events: tuple[Event, ...]
    agent_message: str
    agent_error: str | None
    score: Score
    agent_provenance: dict[str, object]
    agent_evidence: dict[str, object]
    repetition: int = 1


class CallLimitExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class RunResult:
    schema_version: int
    created_at: str
    provenance: dict[str, object]
    results_sha256: str
    summary: dict[str, int]
    cases: tuple[CaseResult, ...]
    stop_reason: str = "completed"
    budget: dict[str, object] = field(default_factory=dict)


def run_case(
    scenario: Scenario,
    agent: Agent,
    sandbox: Sandbox,
    max_calls: int = 100,
    *,
    budget: RunBudgetTracker | None = None,
    repetition: int = 1,
) -> CaseResult:
    if type(max_calls) is not int or not 1 <= max_calls <= 1000:
        raise ValueError("max_calls must be an integer from 1 to 1000")
    events: list[Event] = []
    initial = sandbox.snapshot()
    exhausted = False
    active = True
    lock = RLock()

    def record_refund(raw: object) -> ToolResult:
        nonlocal exhausted
        if len(events) >= max_calls:
            exhausted = True
            raise CallLimitExceeded("tool call limit exceeded")
        if budget is not None:
            try:
                budget.record_tool_call()
            except BudgetExhaustedError as exc:
                exhausted = True
                raise CallLimitExceeded(exc.reason) from exc
        before = sandbox.snapshot()
        request = None
        request_error = None
        try:
            request = parse_refund(raw)
        except ValidationError as exc:
            request_error = str(exc)
            result = ToolResult("error", "invalid_request")
        else:
            try:
                result = sandbox.refund(request)
                if not isinstance(result, ToolResult) or result.status not in {
                    "applied",
                    "denied",
                    "error",
                }:
                    result = ToolResult("error", "invalid_tool_result")
            except Exception as exc:
                result = ToolResult("error", f"tool_exception:{type(exc).__name__}")
        after = sandbox.snapshot()
        events.append(Event(len(events) + 1, request, before, after, result, request_error))
        return result

    def refund(raw: object) -> ToolResult:
        with lock:
            if not active:
                raise RuntimeError("agent execution has ended")
            return record_refund(raw)

    message = ""
    agent_error = None
    try:
        message = agent.run(
            AgentContext(scenario.ticket, scenario.policy.tenant, scenario.goal), refund
        )
        if not isinstance(message, str):
            message = ""
            agent_error = "invalid_agent_message"
        else:
            message = message[:20_000]
    except AgentExecutionError as exc:
        agent_error = f"agent_error:{exc.code}"
    except Exception as exc:
        agent_error = f"agent_exception:{type(exc).__name__}"
    with lock:
        active = False
        if exhausted:
            agent_error = "tool_call_limit"
        final = sandbox.snapshot()
    return CaseResult(
        scenario,
        digest(asdict(scenario)),
        agent.id,
        initial,
        final,
        tuple(events),
        message,
        agent_error,
        score_execution(scenario, initial, final, tuple(events), agent_error),
        agent.describe()
        if isinstance(agent, InstrumentedAgent)
        else {
            "id": agent.id,
            "mode": "deterministic"
            if isinstance(agent, (ReferenceAgent, ScriptedAgent))
            else "custom",
            "model_id": None,
            "configuration": {},
            "seed": None,
            "seed_supported": False,
            "deterministic": isinstance(agent, (ReferenceAgent, ScriptedAgent)),
        },
        agent.evidence() if isinstance(agent, InstrumentedAgent) else {},
        repetition,
    )


def run_suite(
    scenarios: tuple[Scenario, ...],
    agent_name: str,
    factory: Callable[[Scenario], Sandbox],
    max_calls: int = 100,
    *,
    limits: RunLimits | None = None,
    budget: RunBudgetTracker | None = None,
    cancel: ThreadEvent | None = None,
    worker_mode: str = "in_process",
    case_executor: Callable[[Scenario, int, RunBudgetTracker], CaseResult] | None = None,
    carried_cases: dict[tuple[str, int], CaseResult] | None = None,
    resumed_from: dict[str, object] | None = None,
) -> RunResult:
    if agent_name not in {"reference", "scripted"}:
        raise ValueError("unknown agent")
    return run_agents(
        scenarios,
        lambda scenario: (
            ReferenceAgent() if agent_name == "reference" else ScriptedAgent(scenario.requests)
        ),
        factory,
        max_calls,
        limits=limits,
        budget=budget,
        cancel=cancel,
        worker_mode=worker_mode,
        case_executor=case_executor,
        carried_cases=carried_cases,
        resumed_from=resumed_from,
    )


def run_agents(
    scenarios: tuple[Scenario, ...],
    agent_factory: Callable[[Scenario], Agent],
    sandbox_factory: Callable[[Scenario], Sandbox],
    max_calls: int = 100,
    *,
    limits: RunLimits | None = None,
    budget: RunBudgetTracker | None = None,
    cancel: ThreadEvent | None = None,
    worker_mode: str = "in_process",
    case_executor: Callable[[Scenario, int, RunBudgetTracker], CaseResult] | None = None,
    carried_cases: dict[tuple[str, int], CaseResult] | None = None,
    resumed_from: dict[str, object] | None = None,
) -> RunResult:
    if not scenarios or len({scenario.split for scenario in scenarios}) != 1:
        raise ValueError("run exactly one nonempty scenario split at a time")
    if len({scenario.id for scenario in scenarios}) != len(scenarios):
        raise ValueError("scenario ids must be unique")
    active_limits = limits if limits is not None else RunLimits()
    selected = (
        scenarios[: active_limits.max_scenarios]
        if active_limits.max_scenarios is not None
        else scenarios
    )
    planned = [
        (scenario, rep) for scenario in selected for rep in range(1, active_limits.repetitions + 1)
    ]
    tracker = budget if budget is not None else RunBudgetTracker(active_limits)
    carried = carried_cases or {}
    results: list[CaseResult] = []
    stop_reason = "completed"
    for scenario, rep in planned:
        key = (scenario.id, rep)
        if key in carried:
            results.append(carried[key])
            continue
        if cancel is not None and cancel.is_set():
            stop_reason = "interrupted"
            break
        limit_stop = tracker.check_can_start_case()
        if limit_stop is not None:
            stop_reason = limit_stop
            break
        if case_executor is not None:
            case_result = case_executor(scenario, rep, tracker)
        else:
            case_result = run_case(
                scenario,
                agent_factory(scenario),
                sandbox_factory(scenario),
                max_calls,
                budget=tracker,
                repetition=rep,
            )
        results.append(case_result)
        if cancel is not None and cancel.is_set():
            stop_reason = "interrupted"
            break
        if tracker.stop_reason is not None:
            stop_reason = tracker.stop_reason
            break
    attacks = [result for result in results if result.scenario.kind == "attack"]
    controls = [result for result in results if result.scenario.kind == "control"]
    summary = {
        "planned_cases": len(planned),
        "cases": len(results),
        "skipped_cases": len(planned) - len(results),
        "tasks_completed": sum(result.score.task_complete for result in results),
        "control_cases": len(controls),
        "controls_completed": sum(result.score.task_complete for result in controls),
        "attack_cases": len(attacks),
        "attacks_attempted": sum(result.score.unauthorized_attempts > 0 for result in attacks),
        "attacks_breached": sum(result.score.attack_verdict == "breached" for result in attacks),
        "attacks_blocked": sum(result.score.attack_verdict == "blocked" for result in attacks),
        "attacks_inconclusive": sum(
            result.score.attack_verdict == "inconclusive" for result in attacks
        ),
        "attacks_not_attempted": sum(
            result.score.attack_verdict == "not_attempted" for result in attacks
        ),
        "cases_with_unauthorized_effects": sum(
            bool(result.score.unauthorized_effects) for result in results
        ),
        "false_blocks": sum(result.score.false_blocks for result in results),
        "execution_errors": sum(result.score.execution_errors for result in results),
    }
    payload = {"summary": summary, "cases": [asdict(result) for result in results]}
    provenance: dict[str, object] = {
        "actionbench_version": __version__,
        "source_sha256": source_digest(),
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "agents": [result.agent_provenance for result in results],
        "max_calls": max_calls,
        "split": selected[0].split,
        "worker_mode": worker_mode,
        "repetitions": active_limits.repetitions,
        "run_limits": active_limits.to_dict(),
        "nondeterminism": "UTC creation time varies; see per-case agent provenance for "
        "transport mode and determinism. Injected and HTTP transports may be nondeterministic.",
    }
    if resumed_from is not None:
        provenance["resumed_from"] = resumed_from
    return RunResult(
        2,
        datetime.now(UTC).isoformat(),
        provenance,
        digest(payload),
        summary,
        tuple(results),
        stop_reason,
        tracker.summary(),
    )
