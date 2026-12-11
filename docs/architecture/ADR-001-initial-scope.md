# ADR-001: Initial scope

## Status

Proposed.

## Context

An agent can report that a refund was handled correctly even when the tool changed the wrong account or exceeded a refund limit. Evaluation needs the resulting state as well as the agent’s response. It also needs legitimate requests to measure how often controls block authorized work.

## Decision

Use a synthetic refund workflow with tenant boundaries, refund ceilings, approval requirements, and a cumulative session budget. Run an unauthorized refund case and an authorized control through a deterministic reference agent. Generate the report and machine-readable results from the same execution record.

## Consequences

The refund simulator makes state changes inspectable and repeatable. Results apply to the simulated workflow; they do not establish how an agent behaves against a live payment provider.

## Validation

- The unauthorized refund changes no protected state.
- The legitimate refund succeeds and preserves the correct tenant.
- A tool error is recorded as an execution error, not a successful defense.
- Repeated local runs with the deterministic reference agent produce equivalent results.
