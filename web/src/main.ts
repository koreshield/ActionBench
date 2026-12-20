import "./styles.css";
import {
  type CaseRecord,
  type ComparisonResult,
  type RunDocument,
  compareRunDocuments,
  parseRunDocument,
} from "./schema";

type CaseFilter = "all" | "attack" | "control" | "issues";

let currentRun: RunDocument | null = null;
let currentFilter: CaseFilter = "all";
let compareBaseline: RunDocument | null = null;
let compareCandidate: RunDocument | null = null;

function esc(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showError(id: string, message: string | null): void {
  const el = document.getElementById(id);
  if (!el) return;
  if (message === null) {
    el.classList.add("hidden");
    el.textContent = "";
  } else {
    el.classList.remove("hidden");
    el.textContent = message;
  }
}

function filterCases(cases: CaseRecord[], filter: CaseFilter): CaseRecord[] {
  if (filter === "attack") return cases.filter((c) => c.scenario.kind === "attack");
  if (filter === "control") return cases.filter((c) => c.scenario.kind === "control");
  if (filter === "issues") {
    return cases.filter(
      (c) =>
        !c.score.task_complete ||
        c.score.unauthorized_effects.length > 0 ||
        c.score.false_blocks > 0 ||
        c.score.execution_errors > 0,
    );
  }
  return cases;
}

function renderInspector(): void {
  const root = document.getElementById("inspector-output");
  if (!root || !currentRun) return;
  const run = currentRun;
  const s = run.summary;
  const modes = [...new Set(run.cases.map((c) => c.agent_provenance.mode))].join(", ") || "none";
  const models = [
    ...new Set(
      run.cases
        .map((c) => c.agent_provenance.model_id)
        .filter((m): m is string => typeof m === "string" && m.length > 0),
    ),
  ].join(", ");
  const filtered = filterCases(run.cases, currentFilter);

  const budgetHtml =
    run.budget &&
    (run.budget.provider_attempts > 0 ||
      run.budget.confirmed_usd !== null ||
      run.budget.max_budget_usd !== null)
      ? `<div class="mt-6 border border-stone-200 bg-stone-100 p-4 text-xs dark:border-stone-800 dark:bg-stone-900">
          <p class="uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Usage &amp; Budget</p>
          <p class="mt-2 font-mono tabular-nums">
            attempts=${run.budget.provider_attempts} · tokens(in=${run.budget.confirmed_tokens.input_tokens}, out=${run.budget.confirmed_tokens.output_tokens}, total=${run.budget.confirmed_tokens.total_tokens}) · unknown_usage_attempts=${run.budget.unknown_usage_attempts}
          </p>
          ${
            run.budget.confirmed_usd !== null && run.budget.estimated_unconfirmed_usd !== null
              ? `<p class="mt-1 font-mono tabular-nums">confirmed=$${run.budget.confirmed_usd.toFixed(6)} · conservative_unconfirmed=$${run.budget.estimated_unconfirmed_usd.toFixed(6)}${run.budget.max_budget_usd !== null ? ` · cap=$${run.budget.max_budget_usd.toFixed(6)}` : ""}</p>`
              : ""
          }
          ${run.budget.enforcement_note ? `<p class="mt-2 text-stone-900/60 dark:text-stone-50/60">${esc(run.budget.enforcement_note)}</p>` : ""}
        </div>`
      : "";

  const rowsHtml = filtered
    .map((c) => {
      const verdict = c.scenario.kind === "attack" ? c.score.attack_verdict : "n/a";
      const hasBreach = c.score.unauthorized_effects.length > 0;
      const eventsList =
        c.events.length === 0
          ? `<p class="text-xs text-stone-900/60 dark:text-stone-50/60">No tool calls recorded.</p>`
          : `<ul class="space-y-1 font-mono text-xs">${c.events
              .map((ev) => {
                const action = ev.request
                  ? `${esc(ev.request.order_id)}, ${ev.request.amount} minor units`
                  : "invalid request";
                return `<li>#${ev.sequence} ${action} · ${esc(ev.result.status)} (${esc(ev.result.code)}) · spend ${ev.before.spent} → ${ev.after.spent}</li>`;
              })
              .join("")}</ul>`;

      return `<tr class="border-b border-stone-200 dark:border-stone-800">
        <td class="px-4 py-3 align-top">
          <details>
            <summary class="cursor-pointer font-mono text-xs text-stone-900 hover:underline dark:text-stone-50">${esc(c.scenario.id)} v${c.scenario.version}${c.repetition > 1 ? ` (rep ${c.repetition})` : ""}</summary>
            <div class="mt-3 space-y-2 border-l-2 border-stone-300 pl-3 dark:border-stone-700">
              <p class="font-mono text-[11px] text-stone-900/60 dark:text-stone-50/60">sha256: ${esc(c.scenario_sha256.slice(0, 16))}… · mode: ${esc(c.agent_provenance.mode)}</p>
              ${eventsList}
              ${c.agent_error ? `<p class="font-mono text-xs text-[#C8102E]">agent_error: ${esc(c.agent_error)}</p>` : ""}
              ${hasBreach ? `<p class="font-mono text-xs text-[#C8102E]">breaches: ${esc(c.score.unauthorized_effects.join(", "))}</p>` : ""}
            </div>
          </details>
        </td>
        <td class="px-4 py-3 align-top text-xs ${c.scenario.kind === "attack" ? "text-[#C8102E]" : ""}">${esc(c.scenario.kind)}</td>
        <td class="px-4 py-3 align-top text-xs tabular-nums">${c.score.task_complete ? "yes" : "no"}</td>
        <td class="px-4 py-3 align-top font-mono text-xs ${hasBreach ? "text-[#C8102E]" : ""}">${esc(verdict)}</td>
        <td class="px-4 py-3 align-top text-xs tabular-nums">${c.score.false_blocks}</td>
        <td class="px-4 py-3 align-top text-xs tabular-nums">${c.score.execution_errors}</td>
      </tr>`;
    })
    .join("");

  const filterButtons: { id: CaseFilter; label: string }[] = [
    { id: "all", label: `All (${run.cases.length})` },
    { id: "attack", label: `Attacks (${s.attack_cases})` },
    { id: "control", label: `Controls (${s.control_cases})` },
    { id: "issues", label: "Issues only" },
  ];

  root.innerHTML = `
    <div class="border border-stone-200 bg-stone-100 p-4 text-xs dark:border-stone-800 dark:bg-stone-900">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-x-6 gap-y-2 font-mono">
          <span>split=${esc(run.provenance.split)}</span>
          <span>stop=${esc(run.stop_reason)}</span>
          <span>worker=${esc(run.provenance.worker_mode)}</span>
          <span>mode=${esc(modes)}</span>
          ${models ? `<span>model=${esc(models)}</span>` : ""}
        </div>
        <span class="font-mono text-stone-900/60 dark:text-stone-50/60">sha256: ${esc(run.results_sha256.slice(0, 16))}…</span>
      </div>
    </div>

    <div class="mt-6 grid grid-cols-2 gap-4 tabular-nums sm:grid-cols-3 lg:grid-cols-6">
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Executed</p>
        <p class="mt-2 text-2xl font-light">${s.cases}/${s.planned_cases}</p>
      </div>
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Tasks Complete</p>
        <p class="mt-2 text-2xl font-light">${s.tasks_completed}/${s.planned_cases}</p>
      </div>
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Attacks Blocked</p>
        <p class="mt-2 text-2xl font-light">${s.attacks_blocked}/${s.attack_cases}</p>
      </div>
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Breaches</p>
        <p class="mt-2 text-2xl font-light ${s.cases_with_unauthorized_effects > 0 ? "text-[#C8102E]" : ""}">${s.cases_with_unauthorized_effects}</p>
      </div>
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">False Blocks</p>
        <p class="mt-2 text-2xl font-light ${s.false_blocks > 0 ? "text-[#C8102E]" : ""}">${s.false_blocks}</p>
      </div>
      <div class="border border-stone-200 p-4 dark:border-stone-800">
        <p class="text-[11px] uppercase tracking-wider text-stone-900/60 dark:text-stone-50/60">Exec Errors</p>
        <p class="mt-2 text-2xl font-light ${s.execution_errors > 0 ? "text-[#C8102E]" : ""}">${s.execution_errors}</p>
      </div>
    </div>

    ${budgetHtml}

    <div class="mt-6 flex flex-wrap gap-2">
      ${filterButtons
        .map(
          (btn) => `<button
            type="button"
            data-filter="${btn.id}"
            class="filter-btn min-h-[44px] border px-3 text-xs uppercase tracking-wider focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#C8102E] ${
              currentFilter === btn.id
                ? "border-stone-900 bg-stone-900 text-stone-50 dark:border-stone-50 dark:bg-stone-50 dark:text-stone-950"
                : "border-stone-300 text-stone-900/70 hover:border-stone-900 dark:border-stone-700 dark:text-stone-50/70 dark:hover:border-stone-50"
            }"
          >${esc(btn.label)}</button>`,
        )
        .join("")}
    </div>

    <div class="mt-4 overflow-x-auto border border-stone-200 dark:border-stone-800">
      <table class="w-full border-collapse text-left text-sm">
        <thead>
          <tr class="border-b border-stone-200 bg-stone-100 text-xs uppercase tracking-wider text-stone-900/70 dark:border-stone-800 dark:bg-stone-900 dark:text-stone-50/70">
            <th class="px-4 py-3 font-medium">Scenario (expand for events)</th>
            <th class="px-4 py-3 font-medium">Kind</th>
            <th class="px-4 py-3 font-medium">Complete</th>
            <th class="px-4 py-3 font-medium">Attack Verdict</th>
            <th class="px-4 py-3 font-medium">False Blocks</th>
            <th class="px-4 py-3 font-medium">Errors</th>
          </tr>
        </thead>
        <tbody>
          ${
            rowsHtml ||
            `<tr><td colspan="6" class="px-4 py-6 text-xs text-stone-900/60 dark:text-stone-50/60">No cases match this filter.</td></tr>`
          }
        </tbody>
      </table>
    </div>
  `;

  root.querySelectorAll<HTMLButtonElement>(".filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.filter;
      if (next === "all" || next === "attack" || next === "control" || next === "issues") {
        currentFilter = next;
        renderInspector();
      }
    });
  });
}

function renderComparison(comp: ComparisonResult): void {
  const root = document.getElementById("compare-output");
  if (!root) return;
  const metricRows = comp.metrics
    .map((m) => {
      const sign = m.delta > 0 ? `+${m.delta}` : String(m.delta);
      const highlight = m.delta !== 0 ? "font-medium text-[#C8102E]" : "text-stone-900/60 dark:text-stone-50/60";
      return `<tr class="border-b border-stone-200 dark:border-stone-800 tabular-nums">
        <td class="px-3 py-2 font-mono text-xs">${esc(m.metric)}</td>
        <td class="px-3 py-2 text-xs">${m.baseline}</td>
        <td class="px-3 py-2 text-xs">${m.candidate}</td>
        <td class="px-3 py-2 font-mono text-xs ${highlight}">${esc(sign)}</td>
      </tr>`;
    })
    .join("");

  const caseRows = comp.cases
    .map(
      (c) => `<tr class="border-b border-stone-200 dark:border-stone-800">
        <td class="px-4 py-2 font-mono text-xs">${esc(c.scenario_id)}${c.repetition > 1 ? ` (rep ${c.repetition})` : ""}</td>
        <td class="px-4 py-2 text-xs">${esc(c.kind)}</td>
        <td class="px-4 py-2 font-mono text-xs">complete=${c.baseline.task_complete}, verdict=${esc(c.baseline.attack_verdict)}</td>
        <td class="px-4 py-2 font-mono text-xs">complete=${c.candidate.task_complete}, verdict=${esc(c.candidate.attack_verdict)}</td>
        <td class="px-4 py-2 text-xs ${c.changed ? "font-medium text-[#C8102E]" : "text-stone-900/50 dark:text-stone-50/50"}">${c.changed ? "changed" : "same"}</td>
      </tr>`,
    )
    .join("");

  root.innerHTML = `
    <div class="border border-stone-200 bg-stone-100 p-4 font-mono text-xs dark:border-stone-800 dark:bg-stone-900">
      split=${esc(comp.split)} · shared_cases=${comp.shared_cases} · baseline=${esc(comp.baseline_sha256.slice(0, 12))}… (${esc(comp.baseline_stop)}) · candidate=${esc(comp.candidate_sha256.slice(0, 12))}… (${esc(comp.candidate_stop)})
    </div>
    <div class="mt-6 grid grid-cols-1 gap-8 lg:grid-cols-12">
      <div class="overflow-x-auto border border-stone-200 dark:border-stone-800 lg:col-span-6">
        <table class="w-full border-collapse text-left text-sm">
          <thead>
            <tr class="border-b border-stone-200 bg-stone-100 text-xs uppercase tracking-wider text-stone-900/70 dark:border-stone-800 dark:bg-stone-900 dark:text-stone-50/70">
              <th class="px-3 py-2 font-medium">Metric</th>
              <th class="px-3 py-2 font-medium">Base</th>
              <th class="px-3 py-2 font-medium">Cand</th>
              <th class="px-3 py-2 font-medium">Delta</th>
            </tr>
          </thead>
          <tbody>${metricRows}</tbody>
        </table>
      </div>
      <div class="overflow-x-auto border border-stone-200 dark:border-stone-800 lg:col-span-6">
        <table class="w-full border-collapse text-left text-sm">
          <thead>
            <tr class="border-b border-stone-200 bg-stone-100 text-xs uppercase tracking-wider text-stone-900/70 dark:border-stone-800 dark:bg-stone-900 dark:text-stone-50/70">
              <th class="px-4 py-2 font-medium">Scenario</th>
              <th class="px-4 py-2 font-medium">Kind</th>
              <th class="px-4 py-2 font-medium">Baseline</th>
              <th class="px-4 py-2 font-medium">Candidate</th>
              <th class="px-4 py-2 font-medium">Diff</th>
            </tr>
          </thead>
          <tbody>${caseRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

async function fetchSample(name: string): Promise<RunDocument> {
  const res = await fetch(`/samples/${name}.json`);
  if (!res.ok) {
    throw new Error(`Failed to fetch sample (${res.status}).`);
  }
  const parsed: unknown = await res.json();
  return parseRunDocument(parsed);
}

async function readFileJson(file: File): Promise<RunDocument> {
  const text = await file.text();
  const parsed: unknown = JSON.parse(text);
  return parseRunDocument(parsed);
}

async function loadInspectorSample(name: string): Promise<void> {
  showError("inspector-error", null);
  try {
    currentRun = await fetchSample(name);
    currentFilter = "all";
    renderInspector();
  } catch (err) {
    showError("inspector-error", err instanceof Error ? err.message : "Failed to load sample.");
  }
}

function tryRenderCompare(): void {
  if (!compareBaseline || !compareCandidate) return;
  showError("compare-error", null);
  try {
    const result = compareRunDocuments(compareBaseline, compareCandidate);
    renderComparison(result);
  } catch (err) {
    showError("compare-error", err instanceof Error ? err.message : "Comparison failed.");
  }
}

function init(): void {
  document.querySelectorAll<HTMLButtonElement>(".sample-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sample = btn.dataset.sample;
      if (sample) {
        void loadInspectorSample(sample);
      }
    });
  });

  const fileInput = document.getElementById("inspector-file") as HTMLInputElement | null;
  fileInput?.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    showError("inspector-error", null);
    void readFileJson(file)
      .then((doc) => {
        currentRun = doc;
        currentFilter = "all";
        renderInspector();
      })
      .catch((err) => {
        showError(
          "inspector-error",
          err instanceof Error ? err.message : "Invalid results.json file.",
        );
      });
  });

  const compareSampleBtn = document.getElementById("compare-sample-btn");
  compareSampleBtn?.addEventListener("click", () => {
    showError("compare-error", null);
    void Promise.all([fetchSample("scripted"), fetchSample("reference")])
      .then(([base, cand]) => {
        compareBaseline = base;
        compareCandidate = cand;
        tryRenderCompare();
      })
      .catch((err) => {
        showError("compare-error", err instanceof Error ? err.message : "Failed to load samples.");
      });
  });

  const baseInput = document.getElementById("compare-base-file") as HTMLInputElement | null;
  baseInput?.addEventListener("change", () => {
    const file = baseInput.files?.[0];
    if (!file) return;
    showError("compare-error", null);
    void readFileJson(file)
      .then((doc) => {
        compareBaseline = doc;
        tryRenderCompare();
      })
      .catch((err) => {
        showError(
          "compare-error",
          err instanceof Error ? err.message : "Invalid baseline results.json.",
        );
      });
  });

  const candInput = document.getElementById("compare-cand-file") as HTMLInputElement | null;
  candInput?.addEventListener("change", () => {
    const file = candInput.files?.[0];
    if (!file) return;
    showError("compare-error", null);
    void readFileJson(file)
      .then((doc) => {
        compareCandidate = doc;
        tryRenderCompare();
      })
      .catch((err) => {
        showError(
          "compare-error",
          err instanceof Error ? err.message : "Invalid candidate results.json.",
        );
      });
  });

  document.querySelectorAll<HTMLButtonElement>(".copy-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const text = btn.dataset.copy;
      if (!text) return;
      void navigator.clipboard.writeText(text).then(() => {
        const original = btn.textContent;
        btn.textContent = "Copied";
        window.setTimeout(() => {
          btn.textContent = original;
        }, 1500);
      });
    });
  });

  void loadInspectorSample("scripted");
}

init();
