# Contributing

Start with the scope and decision records in [docs/architecture](docs/architecture/README.md). The local runtime uses Python 3.11 or newer with no runtime dependencies.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python -m unittest discover -s tests -v
```

For a proposed change, describe the problem, expected behavior, and how to reproduce it. Use synthetic fixtures. Identify the source and license of any external code or data.

Use Python for the core, CLI, evaluation tooling, and integrations. TypeScript is reserved for UI work. Keep permission checks and independent scoring tests aligned with the public contracts. Change a scenario's version when its meaning changes, and distinguish calibration cases from held-out evaluation.

Use [issues](https://github.com/koreshield/ActionBench/issues) for bugs and proposals. Include a minimal synthetic reproduction and the tested commit. For vulnerabilities, follow [security reporting](SECURITY.md).

License and contribution terms are not settled yet. Please discuss code contributions before submitting them.
