# Reproducibility Verification

This file records how the repository was verified to reproduce the paper's
numbers, figures, and experiment components. Verification date: 2026-12-12.

## Goal

Confirm that the repository is sufficient to reproduce the paper, not just to
read it. We verified six layers, from the fastest (statistics from delivered
data) to the slowest (each experiment component on its own environment).

## Verified layers

| # | Layer | What it proves | Environment | Result |
|---|---|---|---|---|
| A | Fast path `reproduce.py` | Derived data regenerates every headline number, table, and all eight figures | Python + NumPy/Matplotlib only | PASS |
| B | Glue `build_execution_outcomes.py` | Nested execution manifests convert to flat outcome CSVs the analysis scripts read | Python | PASS |
| C | Analysis chain `analyze_*.py` | The eight analysis scripts recompute the paper statistics from restored inputs | Python | PASS |
| D1 | Mininet testbed | Fault injection, rule candidate, execution, recovery, cleanup run end to end | Ubuntu + Mininet | PASS |
| D2 | LLM candidate generation | `generate_llm_candidates.py` loads the model and produces a correct candidate | Windows + RTX 3060 | PASS |
| D3 | Kubernetes external stage | One ITBench scenario closes the loop with real cleanup | Kind + Kubernetes | PASS |

## Layer A — fast path

```bash
pip install -r requirements.txt
python reproduce.py
```

Checked outputs:

- `reproduced/results.json`: rule 45/60 recovered, Qwen 33/60, GLM 39/60,
  rule-doc 33/60; Qwen-minus-rule recovery difference
  -0.20 [-0.30, -0.10] (stratified paired bootstrap, seed 42).
- `reproduced/figures/` contains eight PNGs whose names match `figures/`
  exactly (`figv2_01` through `figv2_08`).

## Layer B — glue conversion

`build_execution_outcomes.py` was run on the real GLM execution manifest:

```bash
python online/build_execution_outcomes.py \
  --exec-output <exec-dir> --out <out.csv> \
  --candidate-source glm4_9b_chat_rag_online_v1
```

Result: 60 rows, 39 recovered, 4 adverse, matching the paper.

## Layer C — analysis chain

`restore_results.py` lays `derived_data/` back into the `online/results/`
layout the analysis scripts expect. After deleting stale outputs, the following
were rerun in order and all reproduced the delivered numbers:

```text
analyze_confirmatory_v2.py
analyze_confirmatory_v2_stats.py
analyze_adverse_breakdown.py
analyze_multiplicity.py
analyze_glm4_vs_rule.py
analyze_rule_doc_vs_rule.py
analyze_unseen_rule_vs_llm.py   (run twice: Qwen and GLM)
analyze_risk_coverage.py
```

Cross-check of regenerated versus delivered files returned MATCH for:

- `confirmatory-v2-statistics-stratified/statistics.json`
- `multiplicity-v1/multiplicity.json`
- `glm4-analysis/glm4_vs_rule.json`

## Layer D1 — Mininet testbed

The `vm/` and `online/` directories were copied to a clean Ubuntu host and one
rule-side expansion scenario was run:

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol <abs>/online/confirmatory_v2_protocol.json \
  --output <abs>/online/results/confirmatory-v2 \
  --only "expand-00-"
```

Result: scenario `expand-00-tree-link-down-r0` reached status `recovered`, rule
candidate `link_up`, `recovery_verified=True`, `adverse_action=False`,
`cleanup_verified=True`.

## Layer D2 — LLM candidate generation

```bash
python online/generate_llm_candidates.py \
  --data <one-scenario-data> --expected 1 \
  --output <out> --model-path <qwen-gguf> \
  --candidate-source qwen25_7b_rag_online_v1
```

Result: one parseable candidate with action `link_up`, `syntax_allowed=1`,
`online_allowed=1`, inference latency 1.47 s.

## Layer D3 — Kubernetes external stage

```bash
python online/run_external_repeats.py \
  --scenarios 16 --reps 1 --output <out>
```

Result: scenario 16 recovered 1/1 with `cleanup_verified=1`.

## Gaps found and fixed during verification

1. `expansion_outcomes.csv` was not a direct output of
   `run_online_expansion.py`; it is produced by `build_expansion_table.py`.
   The script was added to the repository and the runbook corrected.
2. `run_external_repeats.py` hard-coded the `kubectl.exe` path; it now honors
   the `AIOPS_KUBECTL` environment variable, matching
   `run_external_recommended_actions.py`.
3. The analysis chain also reads `metrics.json`, `risk_coverage.csv`,
   `generation_summary.json`, and development/holdout outcome CSVs; these were
   added to `derived_data/` and to `restore_results.py`.

## Full end-to-end run (2026-12-14) — the shipped data

The `derived_data/` shipped in this repository is the output of one complete
run of the full protocol on the two-host architecture (Ubuntu 24.04.5 Mininet
host, Windows RTX 3060 GPU host, Kind v0.27.0 / Kubernetes v1.32.2 cluster),
taking about eight machine-hours. This is the run the paper reports:
`reproduce.py` regenerates every headline number and all eight figures from
these files.

### Code fixes applied before the full run

1. `train_development_model.py` now writes `FROZEN.json` (model SHA256), which
   `evaluate_holdout.py` requires.
2. `build_execution_outcomes.py` was rewritten to re-read per-episode
   `online_evidence.json` and `candidate_action.json` (features and candidate
   are no longer left empty) and to accept `--role-map` for the
   train/calibration split.
3. `run_external_candidate_expansion.py` retries transient cleanup failures
   three times before aborting.
4. The `AIOps_KUBECTL` variable name is case-sensitive on Linux; the runbook
   now uses the exact spelling the scripts read.
5. The Kind kubeconfig context was renamed to `kind-aiops-confirmatory` to
   match the scripts.
6. `generate_react_candidates.py` gained `--output` / `--model-path`.
7. The ReAct baseline needs two files from `microsoft/AIOpsLab`
   (`clients/utils/templates.py`, `clients/react.py`), which are bundled under
   `external/AIOpsLab/`.
8. `chaos-mesh`'s controller crashed with "too many open files"; raising
   `fs.inotify.max_user_instances` to 1024 fixed it.

### Non-determinism

1. Temperature-zero greedy decoding is not bitwise deterministic on the GPU;
   repeating the generation shifts borderline link-loss and congestion
   scenarios by 1--4, which moves the LLM recovery counts without changing any
   qualitative conclusion.
2. Mininet evidence (packet loss, RTT) has run-to-run timing noise, which
   shifts the development-set labels and the selected thresholds.
3. Chaos-injected network delay may or may not manifest inside the probe
   window, making K8s scenario 17 intermittent.

## Honest boundary

Layers A--C and D1--D3 verify that every component works and that the
data-to-numbers chain is intact. The full end-to-end run documented above
produced the `derived_data/` shipped here, and `reproduce.py` regenerates the
paper's numbers exactly from it. The deterministic numbers are stable across
repeats, while LLM point estimates are operating-point estimates that vary by
1--4 scenarios because of GPU greedy-decoding non-determinism. The
authoritative staged procedure is in `RUNBOOK.md`.
