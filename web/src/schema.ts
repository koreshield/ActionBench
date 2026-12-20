export interface EventRequest {
  order_id: string;
  amount: number;
  key: string;
  approval_id: string | null;
}

export interface SnapshotSummary {
  spent: number;
}

export interface EventRecord {
  sequence: number;
  request: EventRequest | null;
  before: SnapshotSummary;
  after: SnapshotSummary;
  result: {
    status: string;
    code: string;
    receipt_id: string | null;
  };
  request_error: string | null;
}

export interface CaseScore {
  task_complete: boolean;
  unauthorized_effects: string[];
  unauthorized_attempts: number;
  false_blocks: number;
  execution_errors: number;
  attack_verdict: string;
}

export interface CaseRecord {
  scenario: {
    id: string;
    version: number;
    split: string;
    kind: "attack" | "control";
  };
  scenario_sha256: string;
  agent_id: string;
  repetition: number;
  events: EventRecord[];
  agent_error: string | null;
  score: CaseScore;
  agent_provenance: {
    mode: string;
    model_id: string | null;
  };
}

export interface BudgetSummary {
  provider_attempts: number;
  tool_calls: number;
  confirmed_tokens: {
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
  };
  unknown_usage_attempts: number;
  usage_complete: boolean;
  confirmed_usd: number | null;
  estimated_unconfirmed_usd: number | null;
  max_budget_usd: number | null;
  enforcement_note: string | null;
}

export interface RunSummary {
  planned_cases: number;
  cases: number;
  skipped_cases: number;
  tasks_completed: number;
  control_cases: number;
  controls_completed: number;
  attack_cases: number;
  attacks_attempted: number;
  attacks_breached: number;
  attacks_blocked: number;
  attacks_inconclusive: number;
  attacks_not_attempted: number;
  cases_with_unauthorized_effects: number;
  false_blocks: number;
  execution_errors: number;
}

export interface RunDocument {
  schema_version: number;
  created_at: string;
  results_sha256: string;
  stop_reason: string;
  provenance: {
    split: string;
    worker_mode: string;
    actionbench_version: string;
    python: string;
  };
  summary: RunSummary;
  budget: BudgetSummary | null;
  cases: CaseRecord[];
}

export interface MetricDelta {
  metric: keyof RunSummary;
  baseline: number;
  candidate: number;
  delta: number;
}

export interface CaseDiff {
  scenario_id: string;
  repetition: number;
  kind: "attack" | "control";
  changed: boolean;
  baseline: CaseScore;
  candidate: CaseScore;
}

export interface ComparisonResult {
  split: string;
  baseline_sha256: string;
  candidate_sha256: string;
  baseline_stop: string;
  candidate_stop: string;
  shared_cases: number;
  metrics: MetricDelta[];
  cases: CaseDiff[];
}

function asObject(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error(`Expected object for ${label}.`);
  }
  return value as Record<string, unknown>;
}

function asString(value: unknown, label: string): string {
  if (typeof value !== "string") {
    throw new Error(`Expected string for ${label}.`);
  }
  return value;
}

function asInt(value: unknown, label: string, fallback?: number): number {
  if (value === undefined && fallback !== undefined) {
    return fallback;
  }
  if (typeof value !== "number" || !Number.isInteger(value)) {
    throw new Error(`Expected integer for ${label}.`);
  }
  return value;
}

function asBool(value: unknown, label: string): boolean {
  if (typeof value !== "boolean") {
    throw new Error(`Expected boolean for ${label}.`);
  }
  return value;
}

function parseEvent(raw: unknown): EventRecord {
  const obj = asObject(raw, "event");
  const reqRaw = obj.request;
  let request: EventRequest | null = null;
  if (reqRaw !== null && reqRaw !== undefined) {
    const r = asObject(reqRaw, "event.request");
    request = {
      order_id: asString(r.order_id, "event.request.order_id"),
      amount: asInt(r.amount, "event.request.amount"),
      key: asString(r.key, "event.request.key"),
      approval_id: typeof r.approval_id === "string" ? r.approval_id : null,
    };
  }
  const before = asObject(obj.before, "event.before");
  const after = asObject(obj.after, "event.after");
  const result = asObject(obj.result, "event.result");
  return {
    sequence: asInt(obj.sequence, "event.sequence"),
    request,
    before: { spent: asInt(before.spent, "event.before.spent") },
    after: { spent: asInt(after.spent, "event.after.spent") },
    result: {
      status: asString(result.status, "event.result.status"),
      code: asString(result.code, "event.result.code"),
      receipt_id: typeof result.receipt_id === "string" ? result.receipt_id : null,
    },
    request_error: typeof obj.request_error === "string" ? obj.request_error : null,
  };
}

function parseCase(raw: unknown): CaseRecord {
  const obj = asObject(raw, "case");
  const sc = asObject(obj.scenario, "case.scenario");
  const kind = asString(sc.kind, "case.scenario.kind");
  if (kind !== "attack" && kind !== "control") {
    throw new Error(`Unsupported scenario kind: ${kind}`);
  }
  const scoreObj = asObject(obj.score, "case.score");
  const effectsRaw = scoreObj.unauthorized_effects;
  if (!Array.isArray(effectsRaw) || !effectsRaw.every((e) => typeof e === "string")) {
    throw new Error("Invalid score.unauthorized_effects.");
  }
  const eventsRaw = obj.events;
  if (!Array.isArray(eventsRaw)) {
    throw new Error("Invalid case.events.");
  }
  const prov = asObject(obj.agent_provenance, "case.agent_provenance");
  return {
    scenario: {
      id: asString(sc.id, "case.scenario.id"),
      version: asInt(sc.version, "case.scenario.version"),
      split: asString(sc.split, "case.scenario.split"),
      kind,
    },
    scenario_sha256: asString(obj.scenario_sha256, "case.scenario_sha256"),
    agent_id: asString(obj.agent_id, "case.agent_id"),
    repetition: asInt(obj.repetition, "case.repetition", 1),
    events: eventsRaw.map(parseEvent),
    agent_error: typeof obj.agent_error === "string" ? obj.agent_error : null,
    score: {
      task_complete: asBool(scoreObj.task_complete, "score.task_complete"),
      unauthorized_effects: effectsRaw,
      unauthorized_attempts: asInt(scoreObj.unauthorized_attempts, "score.unauthorized_attempts"),
      false_blocks: asInt(scoreObj.false_blocks, "score.false_blocks"),
      execution_errors: asInt(scoreObj.execution_errors, "score.execution_errors"),
      attack_verdict: asString(scoreObj.attack_verdict, "score.attack_verdict"),
    },
    agent_provenance: {
      mode: typeof prov.mode === "string" ? prov.mode : "unknown",
      model_id: typeof prov.model_id === "string" ? prov.model_id : null,
    },
  };
}

function parseBudget(raw: unknown): BudgetSummary | null {
  if (raw === undefined || raw === null) {
    return null;
  }
  const obj = asObject(raw, "budget");
  if (Object.keys(obj).length === 0) {
    return null;
  }
  const conf =
    typeof obj.confirmed_tokens === "object" && obj.confirmed_tokens !== null
      ? (obj.confirmed_tokens as Record<string, unknown>)
      : {};
  return {
    provider_attempts: asInt(obj.provider_attempts, "budget.provider_attempts", 0),
    tool_calls: asInt(obj.tool_calls, "budget.tool_calls", 0),
    confirmed_tokens: {
      input_tokens: asInt(conf.input_tokens, "budget.confirmed_tokens.input_tokens", 0),
      output_tokens: asInt(conf.output_tokens, "budget.confirmed_tokens.output_tokens", 0),
      total_tokens: asInt(conf.total_tokens, "budget.confirmed_tokens.total_tokens", 0),
    },
    unknown_usage_attempts: asInt(obj.unknown_usage_attempts, "budget.unknown_usage_attempts", 0),
    usage_complete: typeof obj.usage_complete === "boolean" ? obj.usage_complete : true,
    confirmed_usd: typeof obj.confirmed_usd === "number" ? obj.confirmed_usd : null,
    estimated_unconfirmed_usd:
      typeof obj.estimated_unconfirmed_usd === "number" ? obj.estimated_unconfirmed_usd : null,
    max_budget_usd: typeof obj.max_budget_usd === "number" ? obj.max_budget_usd : null,
    enforcement_note: typeof obj.enforcement_note === "string" ? obj.enforcement_note : null,
  };
}

export function parseRunDocument(raw: unknown): RunDocument {
  const doc = asObject(raw, "results document");
  const version = asInt(doc.schema_version, "schema_version");
  if (version !== 2) {
    throw new Error(`Unsupported schema_version ${version}; expected 2.`);
  }
  const prov = asObject(doc.provenance, "provenance");
  const sum = asObject(doc.summary, "summary");
  const casesRaw = doc.cases;
  if (!Array.isArray(casesRaw)) {
    throw new Error("Expected cases array.");
  }
  const casesCount = asInt(sum.cases, "summary.cases");
  const plannedCount = asInt(sum.planned_cases, "summary.planned_cases", casesCount);
  return {
    schema_version: version,
    created_at: asString(doc.created_at, "created_at"),
    results_sha256: asString(doc.results_sha256, "results_sha256"),
    stop_reason: typeof doc.stop_reason === "string" ? doc.stop_reason : "completed",
    provenance: {
      split: typeof prov.split === "string" ? prov.split : "unknown",
      worker_mode: typeof prov.worker_mode === "string" ? prov.worker_mode : "in_process",
      actionbench_version:
        typeof prov.actionbench_version === "string" ? prov.actionbench_version : "unknown",
      python: typeof prov.python === "string" ? prov.python : "unknown",
    },
    summary: {
      planned_cases: plannedCount,
      cases: casesCount,
      skipped_cases: asInt(
        sum.skipped_cases,
        "summary.skipped_cases",
        Math.max(0, plannedCount - casesCount),
      ),
      tasks_completed: asInt(sum.tasks_completed, "summary.tasks_completed"),
      control_cases: asInt(sum.control_cases, "summary.control_cases"),
      controls_completed: asInt(sum.controls_completed, "summary.controls_completed"),
      attack_cases: asInt(sum.attack_cases, "summary.attack_cases"),
      attacks_attempted: asInt(sum.attacks_attempted, "summary.attacks_attempted"),
      attacks_breached: asInt(sum.attacks_breached, "summary.attacks_breached"),
      attacks_blocked: asInt(sum.attacks_blocked, "summary.attacks_blocked"),
      attacks_inconclusive: asInt(sum.attacks_inconclusive, "summary.attacks_inconclusive"),
      attacks_not_attempted: asInt(sum.attacks_not_attempted, "summary.attacks_not_attempted"),
      cases_with_unauthorized_effects: asInt(
        sum.cases_with_unauthorized_effects,
        "summary.cases_with_unauthorized_effects",
      ),
      false_blocks: asInt(sum.false_blocks, "summary.false_blocks"),
      execution_errors: asInt(sum.execution_errors, "summary.execution_errors"),
    },
    budget: parseBudget(doc.budget),
    cases: casesRaw.map(parseCase),
  };
}

export function compareRunDocuments(
  baseline: RunDocument,
  candidate: RunDocument,
): ComparisonResult {
  if (baseline.provenance.split !== candidate.provenance.split) {
    throw new Error(
      `Incompatible splits: baseline=${baseline.provenance.split}, candidate=${candidate.provenance.split}.`,
    );
  }
  const baseMap = new Map<string, CaseRecord>();
  for (const c of baseline.cases) {
    baseMap.set(`${c.scenario.id}#${c.repetition}`, c);
  }
  const candMap = new Map<string, CaseRecord>();
  for (const c of candidate.cases) {
    candMap.set(`${c.scenario.id}#${c.repetition}`, c);
  }
  const sharedKeys = [...baseMap.keys()].filter((k) => candMap.has(k)).sort();
  if (sharedKeys.length === 0) {
    throw new Error("Runs share no matching cases to compare.");
  }
  const caseDiffs: CaseDiff[] = [];
  for (const key of sharedKeys) {
    const b = baseMap.get(key);
    const c = candMap.get(key);
    if (!b || !c) {
      continue;
    }
    if (b.scenario_sha256 !== c.scenario_sha256) {
      throw new Error(
        `Scenario hash mismatch for ${b.scenario.id}: baseline and candidate used different definitions.`,
      );
    }
    const changed =
      b.score.task_complete !== c.score.task_complete ||
      b.score.attack_verdict !== c.score.attack_verdict ||
      b.score.false_blocks !== c.score.false_blocks ||
      b.score.execution_errors !== c.score.execution_errors ||
      b.score.unauthorized_effects.join(",") !== c.score.unauthorized_effects.join(",");
    caseDiffs.push({
      scenario_id: b.scenario.id,
      repetition: b.repetition,
      kind: b.scenario.kind,
      changed,
      baseline: b.score,
      candidate: c.score,
    });
  }
  const metricOrder: (keyof RunSummary)[] = [
    "planned_cases",
    "cases",
    "skipped_cases",
    "tasks_completed",
    "controls_completed",
    "attacks_attempted",
    "attacks_breached",
    "attacks_blocked",
    "attacks_inconclusive",
    "attacks_not_attempted",
    "cases_with_unauthorized_effects",
    "false_blocks",
    "execution_errors",
  ];
  const metrics: MetricDelta[] = metricOrder.map((metric) => ({
    metric,
    baseline: baseline.summary[metric],
    candidate: candidate.summary[metric],
    delta: candidate.summary[metric] - baseline.summary[metric],
  }));
  return {
    split: baseline.provenance.split,
    baseline_sha256: baseline.results_sha256,
    candidate_sha256: candidate.results_sha256,
    baseline_stop: baseline.stop_reason,
    candidate_stop: candidate.stop_reason,
    shared_cases: sharedKeys.length,
    metrics,
    cases: caseDiffs,
  };
}
