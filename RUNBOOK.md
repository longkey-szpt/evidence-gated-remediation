# Full Experiment Runbook

[中文手册](RUNBOOK.zh-CN.md)

This runbook reproduces every experiment behind the paper, from raw scenario
generation to the final figures. It assumes the repository layout kept by the
build script: runnable scripts live in `online/`, `vm/`, and `confirmatory/`.
The fast path (`python reproduce.py`) needs none of this; use it only to
regenerate statistics and figures from `derived_data/`.

## Architecture

The experiments use two machines.

1. **Linux testbed host** — Mininet 2.3, Open vSwitch, iperf3, net-tools.
   Runs fault injection, candidate execution, recovery verification, cleanup.
   All `vm/` scripts must run with `sudo` on this host.
2. **GPU host** — NVIDIA GPU with llama-cpp-python 0.3.4 (CUDA). Generates LLM
   candidates. The paper used an RTX 3060 12 GB with temperature 0 and seed 42.

The Kubernetes external stage uses a Kind cluster with Kubernetes v1.32.2 and
chaos-mesh, reachable through a `kubectl` context named
`kind-aiops-confirmatory`.

## Environment setup

Linux testbed host:

```bash
sudo apt-get install -y mininet openvswitch-switch iperf3 curl jq net-tools openssh-server
sudo apt-get install -y python3-pip
pip install numpy scikit-learn matplotlib joblib
```

GPU host:

```bash
pip install llama-cpp-python numpy scikit-learn matplotlib joblib
```

Model weights (see `MODELS_README.md`) go under `models/` on the GPU host.

## Command conventions

- Run all commands from the repository root.
- `ABS` below means the absolute path to the repository root.
- `sudo` is required for every `vm/` script on the Linux host.
- Protocols are passed as absolute paths (`--protocol $ABS/online/....json`);
  the runner resolves its workspace from the script location, not the cwd.

## Stage 1 — Development data (30 groups) and probability models

On the Linux host:

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/expansion_protocol_v1.json \
  --output $ABS/online/results/expansion-v1
```

On the GPU host, generate Qwen candidates from the rule references:

```bash
python online/generate_llm_candidates.py \
  --data $ABS/online/results/expansion-v1 --expected 30 \
  --output $ABS/online/results/llm-development-v1 \
  --candidate-source qwen25_7b_rag_online_v1
```

Back on the Linux host, execute those candidates:

```bash
sudo python3 vm/run_external_candidate_expansion.py \
  --protocol $ABS/online/expansion_protocol_v1.json \
  --plans-root $ABS/online/results/llm-development-v1/plans \
  --output $ABS/online/results/llm-development-v1-execution \
  --candidate-label qwen25_7b_rag_online_v1
```

Build the flat outcome tables (either host):

```bash
python online/build_expansion_table.py \
  --data $ABS/online/results/expansion-v1 --expected 30
python online/build_execution_outcomes.py \
  --exec-output $ABS/online/results/llm-development-v1-execution \
  --out $ABS/online/results/llm-development-v1/llm_outcomes.csv \
  --candidate-source qwen25_7b_rag_online_v1 \
  --role-map $ABS/online/results/expansion-v1/expansion_outcomes.csv
python online/build_mixed_dataset.py
```

Train the rule, LLM, and mixed probability models (either host):

```bash
python online/train_development_model.py
python online/train_development_model.py \
  --data $ABS/online/results/llm-development-v1/llm_outcomes.csv \
  --output $ABS/online/results/llm-development-model-v1
python online/train_development_model.py \
  --data $ABS/online/results/mixed-development-v1/mixed_outcomes.csv \
  --output $ABS/online/results/mixed-development-model-v1 --include-source
python online/train_development_model.py --include-source
```

## Stage 2 — Prospective holdout (20 groups)

Linux host:

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/holdout_protocol_v1.json \
  --output $ABS/online/results/holdout-v1
```

GPU host:

```bash
python online/generate_llm_candidates.py \
  --data $ABS/online/results/holdout-v1 --expected 20 \
  --output $ABS/online/results/llm-holdout-v1 \
  --candidate-source qwen25_7b_rag_online_v1
```

Linux host:

```bash
sudo python3 vm/run_external_candidate_expansion.py \
  --protocol $ABS/online/holdout_protocol_v1.json \
  --plans-root $ABS/online/results/llm-holdout-v1/plans \
  --output $ABS/online/results/llm-holdout-v1-execution \
  --candidate-label qwen25_7b_rag_online_v1
python online/evaluate_holdout.py
```

## Stage 3 — Independent topology/load confirmatory (60 groups)

This stage produces the paper's main table (rule 45 / Qwen 33 / GLM 39 /
rule-doc 33). It has four sub-steps: rule-side expansion, LLM candidate
generation, LLM execution, and the glue conversion into analysis inputs.

### 3.1 Rule-side expansion (Linux host)

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/confirmatory_v2_protocol.json \
  --output $ABS/online/results/confirmatory-v2
```

Expected output:

```text
online/results/confirmatory-v2/
└── <timestamp>_online_expansion/
    ├── expansion_manifest.json          # 60 groups, rule outcomes embedded
    ├── references/episode_*/            # online_evidence.json + candidate_action.json
    ├── executions/episode_*/            # rule execution summaries
    └── logs/
```

Then flatten the manifest into the outcomes CSV the analysis scripts read:

```bash
python online/build_expansion_table.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60
```

Check: `online/results/confirmatory-v2/expansion_outcomes.csv` has 60 rows and
`recovery_verified` sums to 45.

### 3.2 LLM candidate generation (GPU host)

Generate four candidate sets from the same 60 references. Each writes
`<output>/plans/*.json` and `<output>/responses.jsonl`.

```bash
# Qwen single-turn
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2 \
  --candidate-source qwen25_7b_rag_online_v1

# GLM-4-9B second model
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2-glm4 \
  --model-path $ABS/models/GLM-4-9B-Chat-GGUF/glm-4-9b-chat-Q4_K_M.gguf \
  --model-name "GLM-4-9B-Chat Q4_K_M" \
  --candidate-source glm4_9b_chat_rag_online_v1

# rule-document-augmented Qwen
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2-rule-doc \
  --candidate-source qwen25_7b_rule_doc_online_v1 --rule-doc
```

Copy each `<output>/plans/` directory to the Linux host before 3.3.

### 3.3 LLM execution (Linux host)

Each run writes a timestamped batch under `<exec-output>/`:

```bash
for pair in \
  "llm-confirmatory-v2 qwen25_7b_rag_online_v1" \
  "llm-confirmatory-v2-glm4 glm4_9b_chat_rag_online_v1" \
  "llm-confirmatory-v2-rule-doc qwen25_7b_rule_doc_online_v1"; do
  set -- $pair
  sudo python3 vm/run_external_candidate_expansion.py \
    --protocol $ABS/online/confirmatory_v2_protocol.json \
    --plans-root $ABS/online/results/$1/plans \
    --output $ABS/online/results/$1-execution \
    --candidate-label $2
done
```

Expected output per candidate set:

```text
online/results/<name>-execution/
└── <timestamp>_external_candidates/
    ├── llm_execution_manifest.json      # 60 groups, execution outcomes embedded
    └── executions/episode_*/            # per-scenario summaries
```

### 3.4 Glue: execution manifest to outcomes CSV (either host)

The analysis scripts read flat `llm_outcomes.csv`, not the nested execution
manifest. Convert each manifest:

```bash
python online/build_execution_outcomes.py \
  --exec-output $ABS/online/results/llm-confirmatory-v2-execution \
  --out $ABS/online/results/llm-confirmatory-v2/llm_outcomes.csv \
  --candidate-source qwen25_7b_rag_online_v1

python online/build_execution_outcomes.py \
  --exec-output $ABS/online/results/llm-confirmatory-v2-glm4-execution \
  --out $ABS/online/results/llm-confirmatory-v2-glm4/llm_outcomes.csv \
  --candidate-source glm4_9b_chat_rag_online_v1

python online/build_execution_outcomes.py \
  --exec-output $ABS/online/results/llm-confirmatory-v2-rule-doc-execution \
  --out $ABS/online/results/llm-confirmatory-v2-rule-doc/llm_outcomes.csv \
  --candidate-source qwen25_7b_rule_doc_online_v1
```

Check: each CSV has 60 rows; Qwen sums to 33 recovered / 26 adverse, GLM 39/4,
rule-doc 33/25.

### 3.5 Frozen predictions (either host)

The 12-operating-point table needs frozen per-scenario probabilities from the
Stage-1 models. Apply the frozen models to the 60 scenarios with
`analyze_calibration_transfer.py`, which writes
`online/results/rule-on-confirmatory-v2/predictions.csv`,
`llm-on-confirmatory-v2/predictions.csv`, and the mixed variants.

```bash
python online/analyze_calibration_transfer.py
```

> Note: in the original workspace these prediction files were also produced
> and hand-checked against the execution manifests. If this script reports
> missing holdout inputs, run Stage 1 and Stage 2 completely first.

### 3.6 Statistics (either host)

```bash
python online/analyze_confirmatory_v2.py
python online/analyze_confirmatory_v2_stats.py
python online/analyze_adverse_breakdown.py $ABS/online/results/adverse-breakdown
python online/analyze_multiplicity.py $ABS/online/results/multiplicity
```

Expected checkpoints:

- `online/results/confirmatory-v2-analysis/analysis.json` — 12 frozen
  operating points.
- `online/results/confirmatory-v2-statistics-stratified/statistics.json` —
  Qwen-minus-rule recovery −0.20 [−0.30, −0.10].
- `online/results/adverse-breakdown/adverse_breakdown.json` — rule 13 benign,
  Qwen 6 side effects.
- `online/results/multiplicity/multiplicity.json` — 32 comparisons, 2 survive
  BH-FDR; rule optimal/tied in 65/80 cost combos.

## Stage 4 — Unseen service-hang faults (24 groups)

Linux host:

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/unseen_protocol_v1.json \
  --output $ABS/online/results/unseen-v1
```

GPU host:

```bash
python online/generate_llm_candidates.py \
  --data $ABS/online/results/unseen-v1 --expected 24 \
  --output $ABS/online/results/llm-unseen-qwen \
  --candidate-source qwen25_7b_rag_online_v1
python online/generate_llm_candidates.py \
  --data $ABS/online/results/unseen-v1 --expected 24 \
  --output $ABS/online/results/llm-unseen-glm4 \
  --model-path $ABS/models/GLM-4-9B-Chat-GGUF/glm-4-9b-chat-Q4_K_M.gguf \
  --model-name "GLM-4-9B-Chat Q4_K_M" \
  --candidate-source glm4_9b_chat_rag_online_v1
```

Linux host:

```bash
for pair in \
  "llm-unseen-qwen qwen25_7b_rag_online_v1" \
  "llm-unseen-glm4 glm4_9b_chat_rag_online_v1"; do
  set -- $pair
  sudo python3 vm/run_external_candidate_expansion.py \
    --protocol $ABS/online/unseen_protocol_v1.json \
    --plans-root $ABS/online/results/$1/plans \
    --output $ABS/online/results/$1-execution \
    --candidate-label $2
done
python online/analyze_unseen_rule_vs_llm.py \
  $ABS/online/results/unseen-v1/*/expansion_manifest.json \
  $ABS/online/results/llm-unseen-qwen-execution/*/llm_execution_manifest.json \
  $ABS/online/results/unseen-analysis-qwen
python online/analyze_unseen_rule_vs_llm.py \
  $ABS/online/results/unseen-v1/*/expansion_manifest.json \
  $ABS/online/results/llm-unseen-glm4-execution/*/llm_execution_manifest.json \
  $ABS/online/results/unseen-analysis-glm4
```

## Stage 5 — Factorial and cost

Either host:

```bash
python online/build_full_factorial.py
python online/evaluate_cost.py
python online/analyze_calibration_transfer.py
sudo python3 vm/run_factorial_validation.py \
  --work $ABS/online/results/full-factorial-v2 \
  --output $ABS/online/results/factorial-validation
```

## Stage 6 — External Kubernetes repeated validation

GPU/control host with the Kind cluster:

```bash
python online/run_external_repeats.py \
  --scenarios 16,17,18,19,20 --reps 5 \
  --output $ABS/online/results/external-repeats
```

The `kubectl` binary and the `kind-aiops-confirmatory` context must be
configured before this stage.

## Stage 7 — Export and figures

After all stages, refresh the fast-path derived data and regenerate figures:

```bash
python export_results.py
python online/analyze_risk_coverage.py
python reproduce.py
```

`export_results.py` maps the freshly produced `online/results/` files into
`derived_data/`; `analyze_risk_coverage.py` refreshes the risk--coverage curves
and their area under the curve from the exported predictions; `reproduce.py`
then recomputes every headline number and redraws the eight figures into
`reproduced/`.

## Expected checkpoints

| Stage | Check |
|---|---|
| 1 | `online/results/expansion-v1/expansion_outcomes.csv` has 30 rows |
| 2 | `online/results/holdout-evaluation-v1/` exists |
| 3 | rule recovers 45/60, Qwen 33/60, GLM 39/60, rule-doc 33/60 |
| 4 | all three sources recover 0/24 on unseen faults |
| 5 | factorial has 36 rows; cost sensitivity has 480 rows |
| 6 | scenario 16/18/20 recover 5/5, 17/19 recover 0/5 |
| 7 | `reproduced/figures/` has 8 PNGs matching `figures/` names |
