# Security reporting

Report vulnerabilities through [GitHub private vulnerability reporting](https://github.com/koreshield/ActionBench/security/advisories/new). Include the affected commit, Python version, a minimal synthetic scenario, reproduction steps, and the expected and observed state changes. Keep exploit details out of public issues until disclosure is coordinated.

ActionBench has no published release yet. Reports should identify the commit they tested.

The current evaluator runs locally with simulated refunds. Python agents and sandbox adapters execute as trusted code in the host process. They are not isolated from the filesystem or network. The tool-call limit is not a process or time limit. Use synthetic data: result files contain scenario content and execution records.

For ordinary bugs or questions about scoring, use [repository issues](https://github.com/koreshield/ActionBench/issues).
