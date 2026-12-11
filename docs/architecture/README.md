# ActionBench architecture

A local support-workflow sandbox with tenant boundaries, refund ceilings, approval requirements, and cumulative session limits. Score observable tool effects separately from model text.

The Python CLI, deterministic agents, refund sandbox, independent scorer, and evidence writer are implemented. A Responses-format Python adapter is tested through an offline replay transport. The runtime has no external dependencies. Built-in scenarios are public synthetic calibration cases. There is no network provider transport, hosted service, or published package.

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
