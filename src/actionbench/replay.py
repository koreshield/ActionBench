import copy
import json
from dataclasses import asdict, dataclass
from importlib.resources import files
from pathlib import Path

from actionbench.domain import Scenario
from actionbench.loading import (
    ValidationError,
    identifier,
    items,
    record,
    reject_constant,
    unique_object,
)
from actionbench.responses import AdapterConfig, ResponsesAgent, fingerprint


@dataclass(frozen=True)
class Replay:
    scenario_id: str
    scenario_sha256: str
    model: str
    responses: tuple[object, ...]
    sha256: str


def load_replay(path: Path | None = None) -> Replay:
    resource = (
        path
        if path is not None
        else files("actionbench").joinpath("fixtures/responses-refund.json")
    )
    with resource.open("rb") as stream:
        raw = stream.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValidationError("replay exceeds 2 MB")
    try:
        document: object = json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=reject_constant
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValidationError("invalid replay JSON") from exc
    data = record(
        document, {"schema_version", "scenario_id", "scenario_sha256", "model", "responses"}
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValidationError("unsupported replay schema_version")
    scenario_hash = data["scenario_sha256"]
    if (
        not isinstance(scenario_hash, str)
        or len(scenario_hash) != 64
        or any(char not in "0123456789abcdef" for char in scenario_hash)
    ):
        raise ValidationError("invalid replay scenario hash")
    responses = tuple(items(data["responses"]))
    if not responses:
        raise ValidationError("replay must contain responses")
    return Replay(
        identifier(data["scenario_id"]),
        scenario_hash,
        identifier(data["model"]),
        responses,
        fingerprint(data),
    )


class ReplayTransport:
    def __init__(self, responses: tuple[object, ...]):
        self._responses = copy.deepcopy(responses)
        self._index = 0

    def create(self, request: dict[str, object], *, timeout: float) -> object:
        if self._index >= len(self._responses):
            raise RuntimeError("replay exhausted")
        response = copy.deepcopy(self._responses[self._index])
        self._index += 1
        return response


class ReplayAgent(ResponsesAgent):
    id = "responses-replay-v1"

    def __init__(self, replay: Replay, scenario: Scenario):
        if (
            scenario.id != replay.scenario_id
            or fingerprint(asdict(scenario)) != replay.scenario_sha256
        ):
            raise ValidationError("replay does not match the selected scenario and version")
        super().__init__(AdapterConfig(model=replay.model), ReplayTransport(replay.responses))
        self._replay_hash = replay.sha256

    def describe(self) -> dict[str, object]:
        return {
            **super().describe(),
            "mode": "offline_replay",
            "deterministic": True,
            "replay_sha256": self._replay_hash,
        }
