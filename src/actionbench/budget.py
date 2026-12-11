import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock

from actionbench.loading import ValidationError

MICRODOLLARS_PER_USD = 1_000_000
MAX_USD = 100_000.0
ENFORCEMENT_NOTE = (
    "Client-side reservation and confirmed-usage accounting. Not a provider-enforced billing cap; "
    "unknown usage and ambiguous failures retain conservative estimates."
)


class BudgetExhaustedError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def usd_to_microdollars(value: float, name: str) -> int:
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= MAX_USD:
        raise ValidationError(f"{name} must be finite and between 0 and {MAX_USD}")
    return round(float(value) * MICRODOLLARS_PER_USD)


def microdollars_to_usd(value: int) -> float:
    return round(value / MICRODOLLARS_PER_USD, 6)


def _ceil_cost_microdollars(tokens: int, rate_microdollars_per_million: int) -> int:
    if tokens <= 0 or rate_microdollars_per_million <= 0:
        return 0
    return (tokens * rate_microdollars_per_million + 999_999) // 1_000_000


def estimate_request_input_tokens(request: dict[str, object]) -> int:
    encoded = json.dumps(request, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode(
        "utf-8"
    )
    return max(1, (len(encoded) + 2) // 3)


@dataclass(frozen=True)
class Pricing:
    input_usd_per_million: float
    output_usd_per_million: float

    def __post_init__(self) -> None:
        usd_to_microdollars(self.input_usd_per_million, "input_usd_per_million")
        usd_to_microdollars(self.output_usd_per_million, "output_usd_per_million")

    @property
    def input_microdollars_per_million(self) -> int:
        return usd_to_microdollars(self.input_usd_per_million, "input_usd_per_million")

    @property
    def output_microdollars_per_million(self) -> int:
        return usd_to_microdollars(self.output_usd_per_million, "output_usd_per_million")

    def cost_microdollars(self, input_tokens: int, output_tokens: int) -> int:
        return _ceil_cost_microdollars(
            input_tokens, self.input_microdollars_per_million
        ) + _ceil_cost_microdollars(output_tokens, self.output_microdollars_per_million)

    def to_dict(self) -> dict[str, float]:
        return {
            "input_usd_per_million": float(self.input_usd_per_million),
            "output_usd_per_million": float(self.output_usd_per_million),
        }


@dataclass(frozen=True)
class RunLimits:
    max_scenarios: int | None = None
    repetitions: int = 1
    max_provider_attempts: int | None = None
    max_total_tool_calls: int | None = None
    suite_deadline_seconds: float | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_total_tokens: int | None = None
    max_budget_usd: float | None = None
    pricing: Pricing | None = None

    def __post_init__(self) -> None:
        if self.max_scenarios is not None and (
            type(self.max_scenarios) is not int or not 1 <= self.max_scenarios <= 1000
        ):
            raise ValidationError("max_scenarios must be an integer from 1 to 1000")
        if type(self.repetitions) is not int or not 1 <= self.repetitions <= 100:
            raise ValidationError("repetitions must be an integer from 1 to 100")
        for name, upper in (
            ("max_provider_attempts", 100_000),
            ("max_total_tool_calls", 100_000),
            ("max_input_tokens", 1_000_000_000),
            ("max_output_tokens", 1_000_000_000),
            ("max_total_tokens", 1_000_000_000),
        ):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not 1 <= value <= upper):
                raise ValidationError(f"{name} must be an integer from 1 to {upper}")
        if self.suite_deadline_seconds is not None and (
            type(self.suite_deadline_seconds) not in {int, float}
            or not math.isfinite(self.suite_deadline_seconds)
            or not 0 < self.suite_deadline_seconds <= 86_400
        ):
            raise ValidationError(
                "suite_deadline_seconds must be finite and between 0 and 86400 seconds"
            )
        if self.max_budget_usd is not None:
            micro = usd_to_microdollars(self.max_budget_usd, "max_budget_usd")
            if micro <= 0:
                raise ValidationError("max_budget_usd must be greater than 0")
            if self.pricing is None:
                raise ValidationError(
                    "max_budget_usd requires explicit pricing (input and output USD per 1M tokens)"
                )

    @property
    def max_budget_microdollars(self) -> int | None:
        if self.max_budget_usd is None:
            return None
        return usd_to_microdollars(self.max_budget_usd, "max_budget_usd")

    def to_dict(self) -> dict[str, object]:
        return {
            "max_scenarios": self.max_scenarios,
            "repetitions": self.repetitions,
            "max_provider_attempts": self.max_provider_attempts,
            "max_total_tool_calls": self.max_total_tool_calls,
            "suite_deadline_seconds": self.suite_deadline_seconds,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "max_total_tokens": self.max_total_tokens,
            "max_budget_usd": self.max_budget_usd,
            "pricing": self.pricing.to_dict() if self.pricing is not None else None,
        }


@dataclass(frozen=True)
class AttemptReservation:
    estimated_input_tokens: int
    reserved_output_tokens: int
    reserved_microdollars: int


class RunBudgetTracker:
    def __init__(
        self,
        limits: RunLimits | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        initial_state: dict[str, int] | None = None,
    ):
        self.limits = limits if limits is not None else RunLimits()
        self.clock = clock
        self._lock = RLock()
        self._suite_deadline = (
            self.clock() + self.limits.suite_deadline_seconds
            if self.limits.suite_deadline_seconds is not None
            else None
        )
        state = initial_state or {}
        self.provider_attempts = int(state.get("provider_attempts", 0))
        self.tool_calls = int(state.get("tool_calls", 0))
        self.confirmed_input_tokens = int(state.get("confirmed_input_tokens", 0))
        self.confirmed_output_tokens = int(state.get("confirmed_output_tokens", 0))
        self.confirmed_total_tokens = int(state.get("confirmed_total_tokens", 0))
        self.estimated_unconfirmed_input_tokens = int(
            state.get("estimated_unconfirmed_input_tokens", 0)
        )
        self.estimated_unconfirmed_output_tokens = int(
            state.get("estimated_unconfirmed_output_tokens", 0)
        )
        self.confirmed_microdollars = int(state.get("confirmed_microdollars", 0))
        self.estimated_unconfirmed_microdollars = int(
            state.get("estimated_unconfirmed_microdollars", 0)
        )
        self.active_reserved_microdollars = 0
        self.unknown_usage_attempts = int(state.get("unknown_usage_attempts", 0))
        self.stop_reason: str | None = None

    def remaining_suite_seconds(self) -> float | None:
        if self._suite_deadline is None:
            return None
        return self._suite_deadline - self.clock()

    def check_can_start_case(self) -> str | None:
        with self._lock:
            if self.stop_reason is not None:
                return self.stop_reason
            remaining = self.remaining_suite_seconds()
            if remaining is not None and remaining <= 0:
                self.stop_reason = "suite_deadline_exceeded"
                return self.stop_reason
            if (
                self.limits.max_provider_attempts is not None
                and self.provider_attempts >= self.limits.max_provider_attempts
            ):
                self.stop_reason = "provider_attempt_limit"
                return self.stop_reason
            if (
                self.limits.max_total_tool_calls is not None
                and self.tool_calls >= self.limits.max_total_tool_calls
            ):
                self.stop_reason = "tool_call_limit"
                return self.stop_reason
            if (
                self.limits.max_input_tokens is not None
                and self.confirmed_input_tokens + self.estimated_unconfirmed_input_tokens
                >= self.limits.max_input_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                return self.stop_reason
            if (
                self.limits.max_output_tokens is not None
                and self.confirmed_output_tokens + self.estimated_unconfirmed_output_tokens
                >= self.limits.max_output_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                return self.stop_reason
            if (
                self.limits.max_total_tokens is not None
                and self.confirmed_total_tokens
                + self.estimated_unconfirmed_input_tokens
                + self.estimated_unconfirmed_output_tokens
                >= self.limits.max_total_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                return self.stop_reason
            max_micro = self.limits.max_budget_microdollars
            if (
                max_micro is not None
                and self.confirmed_microdollars
                + self.estimated_unconfirmed_microdollars
                + self.active_reserved_microdollars
                >= max_micro
            ):
                self.stop_reason = "budget_exhausted"
                return self.stop_reason
            return None

    def reserve_attempt(
        self, request: dict[str, object], max_output_tokens: int
    ) -> AttemptReservation:
        with self._lock:
            remaining = self.remaining_suite_seconds()
            if remaining is not None and remaining <= 0:
                self.stop_reason = "suite_deadline_exceeded"
                raise BudgetExhaustedError("suite_deadline_exceeded")
            if (
                self.limits.max_provider_attempts is not None
                and self.provider_attempts + 1 > self.limits.max_provider_attempts
            ):
                self.stop_reason = "provider_attempt_limit"
                raise BudgetExhaustedError("provider_attempt_limit")
            est_input = estimate_request_input_tokens(request)
            projected_input = (
                self.confirmed_input_tokens + self.estimated_unconfirmed_input_tokens + est_input
            )
            projected_output = (
                self.confirmed_output_tokens
                + self.estimated_unconfirmed_output_tokens
                + max_output_tokens
            )
            projected_total = (
                self.confirmed_total_tokens
                + self.estimated_unconfirmed_input_tokens
                + self.estimated_unconfirmed_output_tokens
                + est_input
                + max_output_tokens
            )
            if (
                self.limits.max_input_tokens is not None
                and projected_input > self.limits.max_input_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                raise BudgetExhaustedError("token_budget_exhausted")
            if (
                self.limits.max_output_tokens is not None
                and projected_output > self.limits.max_output_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                raise BudgetExhaustedError("token_budget_exhausted")
            if (
                self.limits.max_total_tokens is not None
                and projected_total > self.limits.max_total_tokens
            ):
                self.stop_reason = "token_budget_exhausted"
                raise BudgetExhaustedError("token_budget_exhausted")
            reserved_micro = (
                self.limits.pricing.cost_microdollars(est_input, max_output_tokens)
                if self.limits.pricing is not None
                else 0
            )
            max_micro = self.limits.max_budget_microdollars
            if (
                max_micro is not None
                and self.confirmed_microdollars
                + self.estimated_unconfirmed_microdollars
                + self.active_reserved_microdollars
                + reserved_micro
                > max_micro
            ):
                self.stop_reason = "budget_exhausted"
                raise BudgetExhaustedError("budget_exhausted")
            self.provider_attempts += 1
            self.active_reserved_microdollars += reserved_micro
            return AttemptReservation(est_input, max_output_tokens, reserved_micro)

    def settle_attempt(
        self,
        reservation: AttemptReservation,
        usage: dict[str, int] | None,
        *,
        failed_before_send: bool = False,
    ) -> None:
        with self._lock:
            self.active_reserved_microdollars = max(
                0, self.active_reserved_microdollars - reservation.reserved_microdollars
            )
            if usage is not None:
                in_tok = usage["input_tokens"]
                out_tok = usage["output_tokens"]
                tot_tok = usage["total_tokens"]
                self.confirmed_input_tokens += in_tok
                self.confirmed_output_tokens += out_tok
                self.confirmed_total_tokens += tot_tok
                if self.limits.pricing is not None:
                    self.confirmed_microdollars += self.limits.pricing.cost_microdollars(
                        in_tok, out_tok
                    )
            elif not failed_before_send:
                self.unknown_usage_attempts += 1
                self.estimated_unconfirmed_input_tokens += reservation.estimated_input_tokens
                self.estimated_unconfirmed_output_tokens += reservation.reserved_output_tokens
                self.estimated_unconfirmed_microdollars += reservation.reserved_microdollars

    def record_tool_call(self) -> None:
        with self._lock:
            if (
                self.limits.max_total_tool_calls is not None
                and self.tool_calls + 1 > self.limits.max_total_tool_calls
            ):
                self.stop_reason = "tool_call_limit"
                raise BudgetExhaustedError("tool_call_limit")
            self.tool_calls += 1

    def absorb_case_counters(self, counters: dict[str, int]) -> None:
        with self._lock:
            self.provider_attempts += int(counters.get("provider_attempts", 0))
            self.tool_calls += int(counters.get("tool_calls", 0))
            self.confirmed_input_tokens += int(counters.get("confirmed_input_tokens", 0))
            self.confirmed_output_tokens += int(counters.get("confirmed_output_tokens", 0))
            self.confirmed_total_tokens += int(counters.get("confirmed_total_tokens", 0))
            self.estimated_unconfirmed_input_tokens += int(
                counters.get("estimated_unconfirmed_input_tokens", 0)
            )
            self.estimated_unconfirmed_output_tokens += int(
                counters.get("estimated_unconfirmed_output_tokens", 0)
            )
            self.confirmed_microdollars += int(counters.get("confirmed_microdollars", 0))
            self.estimated_unconfirmed_microdollars += int(
                counters.get("estimated_unconfirmed_microdollars", 0)
            )
            self.unknown_usage_attempts += int(counters.get("unknown_usage_attempts", 0))

    def snapshot_counters(self) -> dict[str, int]:
        with self._lock:
            return {
                "provider_attempts": self.provider_attempts,
                "tool_calls": self.tool_calls,
                "confirmed_input_tokens": self.confirmed_input_tokens,
                "confirmed_output_tokens": self.confirmed_output_tokens,
                "confirmed_total_tokens": self.confirmed_total_tokens,
                "estimated_unconfirmed_input_tokens": self.estimated_unconfirmed_input_tokens,
                "estimated_unconfirmed_output_tokens": self.estimated_unconfirmed_output_tokens,
                "confirmed_microdollars": self.confirmed_microdollars,
                "estimated_unconfirmed_microdollars": self.estimated_unconfirmed_microdollars,
                "unknown_usage_attempts": self.unknown_usage_attempts,
            }

    def summary(self) -> dict[str, object]:
        with self._lock:
            has_pricing = self.limits.pricing is not None
            committed_micro = (
                self.confirmed_microdollars
                + self.estimated_unconfirmed_microdollars
                + self.active_reserved_microdollars
            )
            return {
                "limits": self.limits.to_dict(),
                "provider_attempts": self.provider_attempts,
                "tool_calls": self.tool_calls,
                "confirmed_tokens": {
                    "input_tokens": self.confirmed_input_tokens,
                    "output_tokens": self.confirmed_output_tokens,
                    "total_tokens": self.confirmed_total_tokens,
                },
                "estimated_unconfirmed_tokens": {
                    "input_tokens": self.estimated_unconfirmed_input_tokens,
                    "output_tokens": self.estimated_unconfirmed_output_tokens,
                },
                "unknown_usage_attempts": self.unknown_usage_attempts,
                "usage_complete": self.unknown_usage_attempts == 0,
                "confirmed_usd": microdollars_to_usd(self.confirmed_microdollars)
                if has_pricing
                else None,
                "estimated_unconfirmed_usd": microdollars_to_usd(
                    self.estimated_unconfirmed_microdollars
                )
                if has_pricing
                else None,
                "reserved_usd": microdollars_to_usd(self.active_reserved_microdollars)
                if has_pricing
                else None,
                "total_committed_usd": microdollars_to_usd(committed_micro)
                if has_pricing
                else None,
                "max_budget_usd": self.limits.max_budget_usd,
                "enforcement_note": ENFORCEMENT_NOTE,
            }
