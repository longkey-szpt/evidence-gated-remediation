# evidence-gated-remediation

> Evidence-gated closed-loop network fault remediation: code, data, figures,
> and a runbook for reproducing the paper.

[中文说明](README.zh-CN.md)

Reproduction package for the paper **"Evidence-Gated Closed-Loop Network
Fault Remediation: A Decomposed Evaluation of Rule and LLM Candidate Sources,
Calibration, and Risk-Coverage Trade-offs"**.

This repository contains the code, the derived data behind every number and
figure, and the figures themselves. It does not contain the paper manuscript.
Raw per-episode probe logs and model weights are not included (see below).

## Two reproduction paths

### 1. Fast path (statistics, tables, figures)

Requires only Python 3.10+ with NumPy and Matplotlib.

```bash
pip install -r requirements.txt
python reproduce.py
```

Outputs:
- `reproduced/results.json` — all headline numbers
- `reproduced/tables.md` — tables in Markdown
- `reproduced/figures/*.png` — all eight paper figures

This path recomputes the paired bootstrap intervals and summary statistics from
the derived data and regenerates all eight figures; it does not rerun Mininet,
Kubernetes, or LLM inference.

### 2. Full path (rerun experiments)

The full rerun spans two hosts and seven stages. The authoritative guide is
[`RUNBOOK.md`](RUNBOOK.md). Two helper scripts automate the repetitive parts:

- `run_llm_windows.ps1` — generate every LLM candidate set on the GPU host.
- `run_all_linux.sh` — rule-side expansions, candidate execution, analysis,
  export, and figures on the Linux testbed host.

Requirements: a Linux host with Mininet, Open vSwitch, and iperf3; an NVIDIA
GPU with llama-cpp-python; and a Kind/Kubernetes cluster for the external
stage. Model weights must be downloaded separately (see
[`MODELS_README.md`](MODELS_README.md)):

- Qwen2.5-7B-Instruct Q4_K_M:
  `Qwen/Qwen2.5-7B-Instruct-GGUF` on Hugging Face
- GLM-4-9B-Chat Q4_K_M:
  `bartowski/glm-4-9b-chat-GGUF` on Hugging Face

The Kubernetes external scenarios use ITBench scenarios 16-20 on Kind v0.27.0
with Kubernetes v1.32.2.

### Virtual machine image

A ready-to-use Mininet testbed VM (with the environment and dependencies
required by the `vm/` directory) is available for download:

> Evidence-gated closed-loop network fault remediation - VM
> Link: https://pan.baidu.com/s/1sYZV7yOOs_l8kJ71YZAeUw?pwd=uerd
> Extraction code: uerd

## Layout

- `figures/` — the eight paper figures (also regenerable by `reproduce.py`)
- `derived_data/` — all outcome, prediction, and summary files cited by the paper
- `online/` — candidate generation, analysis, protocols, and RAG history
- `vm/` — Mininet executor and fault injection
- `confirmatory/external/` — ITBench Kubernetes scenarios
- `models/` — empty; download model weights here
- `docs/DATA_PROVENANCE.json` — source mapping for every derived data file

## Derived data provenance

Each file under `derived_data/` is listed in `docs/DATA_PROVENANCE.json` with
its source path in the experiment workspace. Raw episode directories
(observations, probes, logs) and model weights are deliberately excluded.

## License

Code: Apache-2.0. Derived data: CC BY 4.0. See `LICENSE` and
`THIRD_PARTY_NOTICES.md`.
