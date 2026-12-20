import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Thread

from actionbench.agents import Agent, ReferenceAgent, ScriptedAgent
from actionbench.budget import Pricing, RunBudgetTracker, RunLimits
from actionbench.domain import Scenario, Snapshot
from actionbench.http_transport import HttpResponsesTransport, HttpTransportConfig
from actionbench.loading import ValidationError, parse_scenario
from actionbench.replay import ReplayAgent, load_replay
from actionbench.responses import AdapterConfig, ResponsesAgent
from actionbench.runner import CaseResult, digest, run_case
from actionbench.sandbox import RefundSandbox
from actionbench.scoring import score_execution
from actionbench.serialization import MAX_RESULT_BYTES, load_run_document, parse_case_result


def _opt_int(raw: Mapping[str, object], key: str) -> int | None:
    value = raw.get(key)
    return value if type(value) is int else None


def _opt_float(raw: Mapping[str, object], key: str) -> float | None:
    value = raw.get(key)
    if type(value) is int:
        return float(value)
    if type(value) is float:
        return value
    return None


def _parse_limits(raw: dict[str, object]) -> RunLimits:
    raw_pricing = raw.get("pricing")
    pricing: Pricing | None = None
    if isinstance(raw_pricing, dict):
        in_p = _opt_float(raw_pricing, "input_usd_per_million")
        out_p = _opt_float(raw_pricing, "output_usd_per_million")
        if in_p is not None and out_p is not None:
            pricing = Pricing(in_p, out_p)
    reps = _opt_int(raw, "repetitions")
    return RunLimits(
        max_scenarios=_opt_int(raw, "max_scenarios"),
        repetitions=reps if reps is not None else 1,
        max_provider_attempts=_opt_int(raw, "max_provider_attempts"),
        max_total_tool_calls=_opt_int(raw, "max_total_tool_calls"),
        suite_deadline_seconds=_opt_float(raw, "suite_deadline_seconds"),
        max_input_tokens=_opt_int(raw, "max_input_tokens"),
        max_output_tokens=_opt_int(raw, "max_output_tokens"),
        max_total_tokens=_opt_int(raw, "max_total_tokens"),
        max_budget_usd=_opt_float(raw, "max_budget_usd"),
        pricing=pricing,
    )


def _build_agent(spec: dict[str, object], scenario: Scenario, budget: RunBudgetTracker) -> Agent:
    kind = spec.get("kind")
    if kind == "reference":
        return ReferenceAgent()
    if kind == "scripted":
        return ScriptedAgent(scenario.requests)
    if kind == "responses-replay":
        replay_path = spec.get("replay_path")
        replay = load_replay(Path(replay_path) if isinstance(replay_path, str) else None)
        agent = ReplayAgent(replay, scenario)
        agent.budget = budget
        return agent
    if kind == "responses-http":
        raw_adapter = spec.get("adapter")
        raw_http = spec.get("http")
        if not isinstance(raw_adapter, dict) or not isinstance(raw_http, dict):
            raise ValidationError("responses-http worker spec requires adapter and http config")
        adapter_cfg = AdapterConfig(**raw_adapter)
        http_cfg = HttpTransportConfig(**raw_http)
        transport = HttpResponsesTransport(http_cfg)
        return ResponsesAgent(adapter_cfg, transport, budget=budget)
    raise ValidationError(f"unsupported worker agent kind: {kind}")


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except OSError:
            pass


def _synthetic_error_case(
    scenario: Scenario,
    agent_id: str,
    mode: str,
    error_code: str,
    repetition: int,
) -> CaseResult:
    initial = Snapshot(scenario.orders, 0, (), ())
    return CaseResult(
        scenario=scenario,
        scenario_sha256=digest(asdict(scenario)),
        agent_id=agent_id,
        initial=initial,
        final=initial,
        events=(),
        agent_message="",
        agent_error=error_code,
        score=score_execution(scenario, initial, initial, (), error_code),
        agent_provenance={
            "id": agent_id,
            "mode": mode,
            "model_id": None,
            "configuration": {},
            "seed": None,
            "seed_supported": False,
            "deterministic": False,
            "worker_mode": "subprocess",
        },
        agent_evidence={},
        repetition=repetition,
    )


class SubprocessCaseExecutor:
    def __init__(
        self,
        agent_spec: dict[str, object],
        *,
        agent_id: str,
        mode: str,
        max_calls: int = 100,
        timeout_seconds: float = 65.0,
        cancel: ThreadEvent | None = None,
        env: Mapping[str, str] | None = None,
    ):
        self.agent_spec = agent_spec
        self.agent_id = agent_id
        self.mode = mode
        self.max_calls = max_calls
        self.timeout_seconds = timeout_seconds
        self.cancel = cancel
        self.env = dict(env) if env is not None else None

    def __call__(
        self, scenario: Scenario, repetition: int, tracker: RunBudgetTracker
    ) -> CaseResult:
        effective_timeout = self.timeout_seconds
        remaining_suite = tracker.remaining_suite_seconds()
        if remaining_suite is not None:
            if remaining_suite <= 0:
                tracker.stop_reason = "suite_deadline_exceeded"
                return _synthetic_error_case(
                    scenario, self.agent_id, self.mode, "suite_deadline_exceeded", repetition
                )
            effective_timeout = min(effective_timeout, remaining_suite + 1.0)
        child_limits = tracker.limits.to_dict()
        if remaining_suite is not None:
            child_limits["suite_deadline_seconds"] = max(0.001, float(remaining_suite))
        payload = json.dumps(
            {
                "scenario": asdict(scenario),
                "agent": self.agent_spec,
                "max_calls": self.max_calls,
                "repetition": repetition,
                "limits": child_limits,
                "initial_counters": tracker.snapshot_counters(),
            },
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-m", "actionbench.worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self.env if self.env is not None else os.environ.copy(),
        )
        assert proc.stdin is not None
        assert proc.stdout is not None
        stdin_pipe = proc.stdin
        stdout_pipe = proc.stdout

        stdout_chunks: list[bytes] = []
        oversized = ThreadEvent()
        write_failed = ThreadEvent()

        def _write_stdin() -> None:
            try:
                stdin_pipe.write(payload)
            except OSError:
                write_failed.set()
            finally:
                with contextlib.suppress(OSError):
                    stdin_pipe.close()

        def _drain_stdout() -> None:
            total = 0
            try:
                while True:
                    chunk = stdout_pipe.read(min(65_536, MAX_RESULT_BYTES + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_RESULT_BYTES:
                        oversized.set()
                        break
                    stdout_chunks.append(chunk)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    stdout_pipe.close()

        writer = Thread(target=_write_stdin, daemon=True)
        reader = Thread(target=_drain_stdout, daemon=True)
        writer.start()
        reader.start()

        deadline = time.monotonic() + effective_timeout
        try:
            while proc.poll() is None:
                if oversized.is_set():
                    _terminate_process(proc)
                    return _synthetic_error_case(
                        scenario, self.agent_id, self.mode, "worker_crashed", repetition
                    )
                if self.cancel is not None and self.cancel.is_set():
                    _terminate_process(proc)
                    return _synthetic_error_case(
                        scenario, self.agent_id, self.mode, "cancelled", repetition
                    )
                if time.monotonic() >= deadline:
                    _terminate_process(proc)
                    return _synthetic_error_case(
                        scenario, self.agent_id, self.mode, "worker_timeout", repetition
                    )
                time.sleep(0.02)
        finally:
            writer.join(timeout=1.0)
            reader.join(timeout=2.0)

        raw_stdout = b"".join(stdout_chunks)
        if proc.returncode != 0 or oversized.is_set() or write_failed.is_set():
            return _synthetic_error_case(
                scenario, self.agent_id, self.mode, "worker_crashed", repetition
            )
        try:
            envelope = json.loads(raw_stdout.decode("utf-8"))
            if not isinstance(envelope, dict):
                raise ValidationError("worker output must be a JSON object")
            case_result = parse_case_result(envelope["case"])
            delta = envelope.get("budget_delta")
            if isinstance(delta, dict):
                int_delta = {
                    k: v for k, v in delta.items() if isinstance(k, str) and type(v) is int
                }
                tracker.absorb_case_counters(int_delta)
            stop_reason = envelope.get("budget_stop_reason")
            if isinstance(stop_reason, str) and stop_reason:
                tracker.stop_reason = stop_reason
            return case_result
        except (ValueError, KeyError, ValidationError):
            return _synthetic_error_case(
                scenario, self.agent_id, self.mode, "worker_crashed", repetition
            )


def prepare_resume(
    prior_path: Path,
    scenarios: tuple[Scenario, ...],
    split: str,
    repetitions: int,
    expected_agent_id: str,
    expected_model_id: str | None = None,
) -> tuple[dict[tuple[str, int], CaseResult], dict[str, int], dict[str, object]]:
    doc = load_run_document(prior_path)
    prov = doc["provenance"]
    assert isinstance(prov, dict)
    prior_split = prov.get("split")
    if prior_split != split:
        raise ValidationError(
            f"cannot resume: split mismatch (prior={prior_split!r}, current={split!r})"
        )
    scenario_hashes = {s.id: digest(asdict(s)) for s in scenarios}
    carried: dict[tuple[str, int], CaseResult] = {}
    raw_cases = doc["cases"]
    assert isinstance(raw_cases, list)
    for raw_case in raw_cases:
        case = parse_case_result(raw_case)
        if case.scenario.id not in scenario_hashes:
            raise ValidationError(
                f"cannot resume: prior case {case.scenario.id!r} is not in current selection"
            )
        if case.scenario_sha256 != scenario_hashes[case.scenario.id]:
            raise ValidationError(
                f"cannot resume: scenario {case.scenario.id!r} hash changed since prior run"
            )
        if case.repetition > repetitions:
            raise ValidationError(
                f"cannot resume: prior repetition {case.repetition} exceeds current {repetitions}"
            )
        if case.agent_id != expected_agent_id:
            raise ValidationError(
                f"cannot resume: agent mismatch (prior={case.agent_id!r}, "
                f"current={expected_agent_id!r})"
            )
        if expected_model_id is not None:
            prior_model = case.agent_provenance.get("model_id")
            if prior_model != expected_model_id:
                raise ValidationError(
                    f"cannot resume: model mismatch (prior={prior_model!r}, "
                    f"current={expected_model_id!r})"
                )
        key = (case.scenario.id, case.repetition)
        if key in carried:
            raise ValidationError(f"cannot resume: duplicate case entry {key}")
        carried[key] = case

    prior_counters: dict[str, int] = {}
    raw_budget = doc.get("budget")
    if isinstance(raw_budget, dict):
        confirmed = raw_budget.get("confirmed_tokens")
        unconfirmed = raw_budget.get("estimated_unconfirmed_tokens")
        prior_counters["provider_attempts"] = (
            raw_budget["provider_attempts"]
            if type(raw_budget.get("provider_attempts")) is int
            else 0
        )
        prior_counters["tool_calls"] = (
            raw_budget["tool_calls"] if type(raw_budget.get("tool_calls")) is int else 0
        )
        if isinstance(confirmed, dict):
            for name in ("input_tokens", "output_tokens", "total_tokens"):
                val = confirmed.get(name)
                prior_counters[f"confirmed_{name}"] = val if type(val) is int else 0
        if isinstance(unconfirmed, dict):
            for name in ("input_tokens", "output_tokens"):
                val = unconfirmed.get(name)
                prior_counters[f"estimated_unconfirmed_{name}"] = val if type(val) is int else 0
        prior_counters["unknown_usage_attempts"] = (
            raw_budget["unknown_usage_attempts"]
            if type(raw_budget.get("unknown_usage_attempts")) is int
            else 0
        )
        conf_usd = _opt_float(raw_budget, "confirmed_usd")
        if conf_usd is not None:
            prior_counters["confirmed_microdollars"] = round(conf_usd * 1_000_000)
        unconf_usd = _opt_float(raw_budget, "estimated_unconfirmed_usd")
        if unconf_usd is not None:
            prior_counters["estimated_unconfirmed_microdollars"] = round(unconf_usd * 1_000_000)
    resumed_from: dict[str, object] = {
        "prior_results_sha256": doc["results_sha256"],
        "carried_cases": len(carried),
    }
    return carried, prior_counters, resumed_from


def _worker_main() -> int:
    raw = sys.stdin.buffer.read()
    data = json.loads(raw.decode("utf-8"))
    scenario = parse_scenario(data["scenario"])
    limits = _parse_limits(data["limits"])
    initial_counters = {
        k: v
        for k, v in data.get("initial_counters", {}).items()
        if isinstance(k, str) and type(v) is int
    }
    tracker = RunBudgetTracker(limits, initial_state=initial_counters)
    before = tracker.snapshot_counters()
    agent = _build_agent(data["agent"], scenario, tracker)
    case_result = run_case(
        scenario,
        agent,
        RefundSandbox(scenario),
        int(data["max_calls"]),
        budget=tracker,
        repetition=int(data.get("repetition", 1)),
    )
    after = tracker.snapshot_counters()
    delta = {k: after[k] - before[k] for k in after}
    envelope = {
        "case": asdict(case_result),
        "budget_delta": delta,
        "budget_stop_reason": tracker.stop_reason,
    }
    sys.stdout.write(
        json.dumps(envelope, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    )
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
