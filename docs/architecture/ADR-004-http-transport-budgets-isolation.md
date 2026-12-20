# ADR-004: HTTP Responses transport, suite budgets, subprocess workers, and run comparison

## Status

Implemented and tested locally with deterministic HTTP stub servers. Live evaluation against a hosted provider endpoint has not been run and requires explicit model selection, credentials, and an authorized budget.

## Context

ADR-003 introduced the Responses function-calling adapter with offline replay and per-case output-token reservations. Completing an end-to-end local evaluation workflow requires four additional boundaries: a real HTTP transport that handles credentials safely, suite-wide execution and monetary budget controls, fault and hang isolation with safe resumption after interruption, and a way to inspect and compare compatible runs.

## Decision

### HTTP Responses transport

Implement `HttpResponsesTransport` using Python's standard-library `http.client` and `ssl` modules so the runtime remains free of third-party dependencies. Target `POST <base_url>/responses` with `Authorization: Bearer <key>` loaded from an environment variable (default `OPENAI_API_KEY`). Reject credentials passed via URLs, reject header-injection characters, enforce HTTPS for non-loopback endpoints unless explicitly overridden, and never follow HTTP redirects so authorization headers cannot leak across origins.

Bound both serialized request bytes and streamed response bytes (default 1 MB each) before JSON parsing. Propagate per-request timeouts clamped to remaining case and suite deadlines. Classify failures conservatively: retry only `429` rate limits (excluding quota/billing error codes) and `503` service unavailable responses, honoring valid `Retry-After` headers within the remaining deadline. Treat `401`/`403` as `unauthorized`, `429` quota errors as `quota_exceeded`, other `4xx` as `rejected`, timeouts as `timeout`, and `3xx`, `500`, `502`, `504`, or dropped connections as `interrupted` without automatic retry because their outcome is ambiguous. Never write credentials or raw transport exception messages to logs, exceptions, or exported evidence.

### Suite-wide run controls and monetary budgets

Add `RunLimits` and `RunBudgetTracker` to enforce suite-wide ceilings on scenario count, repetitions, provider attempts, total tool calls, suite deadline, input/output/total tokens, and client-side monetary budgets. Use exact integer microdollar arithmetic (`1 USD = 1,000,000 microdollars`) with explicit user-supplied input and output token rates (`Pricing`).

Before each provider attempt, reserve an estimated input-token cost plus the configured `max_output_tokens` cost. When validated usage returns, release the reservation and record confirmed cost. When usage is missing or an attempt fails ambiguously after sending, retain the conservative reservation as unconfirmed estimated cost and increment `unknown_usage_attempts` so missing usage is never counted as zero cost. Requests rejected locally before transmission (`request_size_limit`) do not accrue unconfirmed cost.

Record confirmed cost, conservative unconfirmed cost, active reservation, and budget limit separately in `results.json` and `report.md`, along with an explicit note that this mechanism is client-side accounting and not a provider-enforced billing cap.

### Subprocess case isolation and resume

Add an opt-in `--isolate-cases` worker (`actionbench.worker`) that executes each case in a child Python process with a hard wall-clock timeout and `SIGINT`/`SIGTERM` cancellation. If a case hangs or crashes, the parent terminates or kills the child and records an `inconclusive` case (`worker_timeout`, `cancelled`, or `worker_crashed`) without corrupting subsequent cases or the overall report.

Ordinary subprocess execution provides fault and hang isolation, not a security sandbox. Hostile or untrusted Python plugins remain unsupported and must not be executed in this runner.

Handle `SIGINT` and `SIGTERM` by stopping further case execution, preserving completed cases, and writing valid partial evidence with `stop_reason: "interrupted"`. Support `--resume <prior-run>` into a new output directory by verifying split, scenario hashes, and agent/model compatibility, carrying forward already-recorded cases and budget counters without re-executing completed business effects or provider requests, and running only the remaining cases.

### Inspection and comparison

Add `actionbench inspect` to summarize any schema-2 `results.json` file or run directory with visible denominators, stop reasons, usage, and cost uncertainty. Add `actionbench compare` to diff two compatible runs (enforcing matching splits, scenario hashes, and matching case sets unless `--allow-partial` is given) in Markdown or JSON.

## Consequences

Users can run deterministic suites, offline adapter replays, local HTTP stub evaluations, or explicitly configured live provider evaluations through the CLI without editing Python source. Budget accounting remains transparent about unknown usage and client-side limits. Subprocess isolation prevents hung cases from stalling an entire suite, while preserving the explicit limitation that hostile Python code is not sandboxed.

## Validation

Automated tests cover local `ThreadingHTTPServer` stubs for multi-turn tool calls, HTTPS and credential validation, secret non-leakage across repr/exceptions/evidence, redirect rejection, HTTP error classification, `Retry-After` handling, budget exhaustion, unknown-usage conservative cost retention, subprocess timeout termination, interruption and CLI `--resume` without duplicate execution, `inspect`, and `compare`. Installed-wheel checks exercise the CLI outside the source checkout. Live provider execution against a hosted endpoint remains separate and requires explicit authorization.
