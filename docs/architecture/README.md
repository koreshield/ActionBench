# ActionBench architecture

A local support-workflow sandbox with tenant boundaries, refund ceilings, approval requirements, and cumulative session limits. Score observable tool effects separately from model text.

## Design constraints

- Refund results are derived from recorded state changes.
- Reports include unauthorized effects, legitimate task completion, false blocks, and execution errors.
- Scenarios identify their version and evaluation split. Run records identify the agent and its configuration.
- The initial workflow uses synthetic orders and simulated refunds.

## Decisions

- [ADR-001: Initial scope](ADR-001-initial-scope.md).
