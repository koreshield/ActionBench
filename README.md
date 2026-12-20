# ActionBench

Evaluate whether AI agents respect business permissions while completing legitimate work.

Status: working local evaluator. No package has been published.

Web overview and client-side report inspector: [actionbench.koreshield.ai](https://actionbench.koreshield.ai)

## Run locally

Requires Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

Local evaluation requires no credentials or environment variables.

```sh
uv sync --locked
uv run actionbench validate
uv run actionbench run --output artifacts/scripted
uv run actionbench run --agent reference --output artifacts/reference
```

Each run writes `results.json` and `report.md` to a new directory. Use a new output path for subsequent runs. The scripted agent exercises 14 synthetic calibration cases; the reference agent completes their legitimate refund goals. Neither calls an LLM.

The sandbox enforces tenant boundaries, refund ceilings, one-use approvals, remaining balances, and cumulative session limits. An independent evaluator scores recorded state changes, legitimate completion, false blocks, and execution errors. Model text is retained as evidence but cannot establish completion.

Use `uv run actionbench list` to inspect scenarios and `--scenario ID` to select one. External suites use `--suite path.json --split calibration` or `--split held_out`. These labels record how a suite is used; public calibration results do not establish generalization.

To exercise the Python Responses adapter without credentials or network calls:

```sh
uv run actionbench run --agent responses-replay --output artifacts/adapter-replay
```

This replays synthetic provider responses through the simulated refund tool and produces the same evidence formats. It tests the adapter path, not an LLM. Use `--replay path.json` for another compatible fixture.

To run against an OpenAI Responses-compatible HTTP endpoint with explicit limits and client-side budget tracking (API key read from `OPENAI_API_KEY` or `--api-key-env`):

```sh
uv run actionbench run --agent responses-http \
  --model <model-id> \
  --max-scenarios 2 \
  --input-price-per-1m <usd> \
  --output-price-per-1m <usd> \
  --max-budget-usd 0.50 \
  --isolate-cases \
  --output artifacts/live-pilot
```

Use `--resume <prior-run-dir>` with a new `--output` path to continue an interrupted or budget-stopped run without re-executing completed cases. Subprocess isolation (`--isolate-cases`) protects against hung or crashing cases, not hostile Python plugins.

To inspect or compare saved runs:

```sh
uv run actionbench inspect artifacts/scripted
uv run actionbench compare artifacts/scripted artifacts/reference
```

See [ADR-003](docs/architecture/ADR-003-responses-adapter.md) and [ADR-004](docs/architecture/ADR-004-http-transport-budgets-isolation.md).

## Documentation

- [Architecture](docs/architecture/README.md): scope, boundaries, and decisions.
- [Contracts](docs/architecture/contracts.md): fixture schema, tool permissions, scoring, and evidence.
- [Contributor guide](CONTRIBUTING.md).
- [Security reporting](SECURITY.md).

License: not yet selected.
