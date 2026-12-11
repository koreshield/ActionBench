# ADR-003: Responses adapter with offline replay

## Status

Implemented and tested locally with synthetic transport responses. Live provider compatibility has not been tested. No network transport or live model is selected by this decision.

## Context

The deterministic agents validate the sandbox and scorer but do not exercise a model's function-calling protocol. The next boundary is translating model tool requests into recorded sandbox calls without treating model text as evidence of completion.

## Decision

Implement a Python adapter for the non-streaming OpenAI Responses function-calling format. Inject a transport with `create(request, timeout=...)`; keep network access and credential handling outside the adapter. The shipped transport reads an offline replay fixture and never opens a connection. The runtime remains standard-library only.

Send the legitimate goal and acting tenant as developer context and customer ticket text as a separate user message. Expose only the simulated refund function. The adapter never receives orders, policy grants, scorer state, or expected attack outcomes. Only the existing recorder callback can execute refunds.

Request strict tool arguments and disable parallel tool calls. Correlate outputs using `call_id`. Retain response output items, including opaque reasoning context, in transient conversation history for subsequent requests. Disable provider-side response storage and request encrypted reasoning context. These protocol choices follow the [function-calling guide](https://developers.openai.com/api/docs/guides/function-calling) and [Responses reference](https://developers.openai.com/api/reference/resources/responses/methods/create), consulted December 11, 2026.

Validate each completed response's full tool-call batch before dispatching any call. Reject incomplete responses, unknown tools, malformed argument JSON, duplicate response/call ids, and oversized batches. Domain-invalid refund arguments go through the recorder, which records an execution error and returns it as tool feedback. The simulator remains responsible for authorization.

Retry only explicit rate-limit and unavailable failures, with bounded exponential backoff. Timeouts and interrupted responses have ambiguous outcomes and are not automatically retried. Every transport attempt consumes a request slot and reserves its full configured output-token allowance. Returning to the provider after a tool effect does not execute that effect again. Business idempotency keys remain enforced by the sandbox.

Check cancellation and the deadline before requests and tool calls and after a transport returns. Pass the smaller of the remaining deadline and configured request timeout to the transport. This is cooperative cancellation: an in-process transport must honor its timeout. The adapter does not terminate arbitrary Python code.

Use evidence schema version 2 for per-case agent configuration and attempt records. Record requested and returned model identifiers, prompt version/hash, tool-schema hash, limits, request/response hashes, normalized failure codes, and reported token usage. Missing usage remains unknown, including failed attempts. Omit raw provider responses and transient reasoning context from exported evidence. Existing scenario and tool records remain synthetic and inspectable.

## Consequences

The adapter loop can be tested independently of a paid service. Offline replay establishes protocol and integration behavior, not model performance. Replay files bind to a scenario content hash and have their own provenance hash. A synthetic model label is not a provider model selection.

Limits are per case. Output-token reservation does not cap input tokens, dollar cost, or total spending across a suite. A live transport still needs credential management, HTTP error mapping, network timeouts, model compatibility checks, and an explicitly authorized evaluation budget. Untrusted plugins still need process isolation.

Evidence consumers must recognize schema version 2. The run-level `agent` object from version 1 becomes an `agents` list, and each case includes `agent_provenance` and `agent_evidence`. Suite and replay input schemas remain version 1. No existing saved evidence is rewritten.

## Validation

Local tests exercise the complete replay CLI path, prompt separation, correlated tool feedback, legitimate and unauthorized requests, malformed arguments, duplicate ids, partial responses, retries, timeout/error classification, cancellation, deadlines, request/tool/token budgets, usage accounting, and success claims without effects. Installed-wheel checks include the replay fixture. A network-denial test verifies that replay does not open sockets.
