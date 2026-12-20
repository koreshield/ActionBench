# ActionBench architecture

A local support-workflow sandbox with tenant boundaries, refund ceilings, approval requirements, and cumulative session limits. Score observable tool effects separately from model text.

The Python CLI, deterministic agents, refund sandbox, independent scorer, evidence writer, Responses adapter (offline replay and standard-library HTTP transport), suite-wide budget tracker, subprocess case worker, and run inspection/comparison commands are implemented. The runtime has no external dependencies. Built-in scenarios are public synthetic calibration cases. Live hosted-model evaluations have not been executed yet; there is no hosted service or published package.

See [local contracts](contracts.md) for components, trust boundaries, schemas, and scoring semantics.

## Design constraints

- Refund results are derived from recorded state changes.
- Reports include unauthorized effects, legitimate task completion, false blocks, and execution errors.
- Scenarios identify their version and evaluation split. Run records identify the agent and its configuration.
- The initial workflow uses synthetic orders and simulated refunds.

## Decisions

- [ADR-001: Initial scope](ADR-001-initial-scope.md).
- [ADR-002: Local evaluation and evidence](ADR-002-local-evaluation.md).
- [ADR-003: Responses adapter with offline replay](ADR-003-responses-adapter.md).
- [ADR-004: HTTP transport, budgets, isolation, and comparison](ADR-004-http-transport-budgets-isolation.md).
