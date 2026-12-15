# 完整实验复现手册

本手册从原始场景生成开始，逐步复现论文背后的每一项实验，直到最终图。
它假定仓库保留了构建脚本产生的目录布局：可运行脚本位于 `online/`、`vm/` 和
`confirmatory/`。快速路径（`python reproduce.py`）不需要这些步骤，它只从
`derived_data/` 重新生成统计与图。

## 架构

实验使用两台机器：

1. **Linux 测试床主机** — Mininet 2.3、Open vSwitch、iperf3、net-tools。
   负责故障注入、候选执行、恢复验证与清理。本机上所有 `vm/` 脚本都必须
   用 `sudo` 运行。
2. **GPU 主机** — NVIDIA GPU + llama-cpp-python 0.3.4（CUDA）。负责生成 LLM
   候选。论文使用 RTX 3060 12 GB，temperature 0，seed 42。

Kubernetes 外部阶段使用 Kind 集群（Kubernetes v1.32.2 + chaos-mesh），通过
名为 `kind-aiops-confirmatory` 的 `kubectl` context 访问。

## 环境搭建

Linux 测试床主机：

```bash
sudo apt-get install -y mininet openvswitch-switch iperf3 curl jq net-tools openssh-server
sudo apt-get install -y python3-pip
pip install numpy scikit-learn matplotlib joblib
```

GPU 主机：

```bash
pip install llama-cpp-python numpy scikit-learn matplotlib joblib
```

模型权重（见 `MODELS_README.md`）下载到 GPU 主机的 `models/` 目录。

## 命令约定

- 所有命令在仓库根目录运行。
- 下文中的 `ABS` 表示仓库根的绝对路径。
- Linux 主机上每个 `vm/` 脚本都需要 `sudo`。
- 协议以绝对路径传入（`--protocol $ABS/online/....json`）；运行器从脚本
  所在位置解析工作区，而不是当前工作目录。

## 阶段 1 — 开发数据（30 组）与概率模型

Linux 主机：

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/expansion_protocol_v1.json \
  --output $ABS/online/results/expansion-v1
```

GPU 主机，从规则参考生成 Qwen 候选：

```bash
python online/generate_llm_candidates.py \
  --data $ABS/online/results/expansion-v1 --expected 30 \
  --output $ABS/online/results/llm-development-v1 \
  --candidate-source qwen25_7b_rag_online_v1
```

回到 Linux 主机执行这些候选：

```bash
sudo python3 vm/run_external_candidate_expansion.py \
  --protocol $ABS/online/expansion_protocol_v1.json \
  --plans-root $ABS/online/results/llm-development-v1/plans \
  --output $ABS/online/results/llm-development-v1-execution \
  --candidate-label qwen25_7b_rag_online_v1
```

训练规则、LLM 与混合概率模型（任意一台主机）：

```bash
python online/train_development_model.py
python online/train_development_model.py --include-source
```

## 阶段 2 — 前瞻 holdout（20 组）

Linux 主机：

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/holdout_protocol_v1.json \
  --output $ABS/online/results/holdout-v1
```

GPU 主机：

```bash
python online/generate_llm_candidates.py \
  --data $ABS/online/results/holdout-v1 --expected 20 \
  --output $ABS/online/results/llm-holdout-v1 \
  --candidate-source qwen25_7b_rag_online_v1
```

Linux 主机：

```bash
sudo python3 vm/run_external_candidate_expansion.py \
  --protocol $ABS/online/holdout_protocol_v1.json \
  --plans-root $ABS/online/results/llm-holdout-v1/plans \
  --output $ABS/online/results/llm-holdout-v1-execution \
  --candidate-label qwen25_7b_rag_online_v1
python online/evaluate_holdout.py
```

## 阶段 3 — 独立拓扑/负载确认性实验（60 组）

本阶段产生论文主表（规则 45 / Qwen 34 / GLM 35 / 规则蒸馏 33）。分为四个
子步骤：规则侧扩展、LLM 候选生成、LLM 执行、以及转为分析输入的胶水步骤。

### 3.1 规则侧扩展（Linux 主机）

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/confirmatory_v2_protocol.json \
  --output $ABS/online/results/confirmatory-v2
```

预期输出：

```text
online/results/confirmatory-v2/
└── <timestamp>_online_expansion/
    ├── expansion_manifest.json          # 60 组，内嵌规则结局
    ├── references/episode_*/            # online_evidence.json + candidate_action.json
    ├── executions/episode_*/            # 规则执行摘要
    └── logs/
```

然后把 manifest 展平成分析脚本读取的结局 CSV：

```bash
python online/build_expansion_table.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60
```

校验：`online/results/confirmatory-v2/expansion_outcomes.csv` 有 60 行，
`recovery_verified` 之和为 45。

### 3.2 LLM 候选生成（GPU 主机）

从同一 60 个参考生成四套候选。每套写入 `<output>/plans/*.json` 和
`<output>/responses.jsonl`。

```bash
# Qwen 单轮
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2 \
  --candidate-source qwen25_7b_rag_online_v1

# GLM-4-9B 第二模型
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2-glm4 \
  --model-path $ABS/models/GLM-4-9B-Chat-GGUF/glm-4-9b-chat-Q4_K_M.gguf \
  --model-name "GLM-4-9B-Chat Q4_K_M" \
  --candidate-source glm4_9b_chat_rag_online_v1

# 规则文档增强的 Qwen
python online/generate_llm_candidates.py \
  --data $ABS/online/results/confirmatory-v2 --expected 60 \
  --output $ABS/online/results/llm-confirmatory-v2-rule-doc \
  --candidate-source qwen25_7b_rule_doc_online_v1 --rule-doc
```

在 3.3 之前，把每个 `<output>/plans/` 目录复制到 Linux 主机。

### 3.3 LLM 执行（Linux 主机）

每次运行在 `<exec-output>/` 下写出一个带时间戳的批次：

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

每套候选的预期输出：

```text
online/results/<name>-execution/
└── <timestamp>_external_candidates/
    ├── llm_execution_manifest.json      # 60 组，内嵌执行结局
    └── executions/episode_*/            # 每个场景的摘要
```

### 3.4 胶水：执行 manifest 转结局 CSV（任意主机）

分析脚本读取扁平的 `llm_outcomes.csv`，而不是嵌套的执行 manifest。
转换每个 manifest：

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

校验：每个 CSV 有 60 行；Qwen 为 34 恢复 / 25 不良，GLM 35/3，规则蒸馏 33/26。

### 3.5 冻结预测（任意主机）

12 个工作点表需要来自阶段 1 模型的逐场景冻结概率。用
`analyze_calibration_transfer.py` 把冻结模型应用到 60 个场景，写出
`online/results/rule-on-confirmatory-v2/predictions.csv`、
`llm-on-confirmatory-v2/predictions.csv` 及混合变体。

```bash
python online/analyze_calibration_transfer.py
```

> 注意：原始工作区中这些预测文件还经过与执行 manifest 的人工核对。如果该
> 脚本报告缺少 holdout 输入，请先完整跑完阶段 1 与阶段 2。

### 3.6 统计（任意主机）

```bash
python online/analyze_confirmatory_v2.py
python online/analyze_confirmatory_v2_stats.py
python online/analyze_adverse_breakdown.py $ABS/online/results/adverse-breakdown
python online/analyze_multiplicity.py $ABS/online/results/multiplicity
```

预期校验点：

- `online/results/confirmatory-v2-analysis/analysis.json` — 12 个冻结工作点。
- `online/results/confirmatory-v2-statistics-stratified/statistics.json` —
  Qwen 减规则恢复差 −0.1833 [−0.2833, −0.0833]。
- `online/results/adverse-breakdown/adverse_breakdown.json` — 规则 13 次良性、
  Qwen 6 次副作用。
- `online/results/multiplicity/multiplicity.json` — 32 个比较，2 个通过
  BH-FDR；规则在 65/80 组成本组合中为最优或并列。

## 阶段 4 — 未见服务挂起故障（24 组）

Linux 主机：

```bash
sudo python3 vm/run_online_expansion.py \
  --protocol $ABS/online/unseen_protocol_v1.json \
  --output $ABS/online/results/unseen-v1
```

GPU 主机：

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

Linux 主机：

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

## 阶段 5 — 全因子与成本

任意主机：

```bash
python online/build_full_factorial.py
python online/evaluate_cost.py
python online/analyze_calibration_transfer.py
```

## 阶段 6 — 外部 Kubernetes 重复验证

在有 Kind 集群的 GPU/控制主机上：

```bash
python online/run_external_repeats.py \
  --scenarios 16,17,18,19,20 --reps 5 \
  --output $ABS/online/results/external-repeats
```

此阶段前必须配置好 `kubectl` 二进制与 `kind-aiops-confirmatory` context
（`kubectl` 路径可用环境变量 `AIOPS_KUBECTL` 指定）。

## 阶段 7 — 导出与绘图

全部阶段完成后，刷新快速路径的派生数据并重新生成图：

```bash
python export_results.py
python reproduce.py
```

`export_results.py` 把新生成的 `online/results/` 文件映射到 `derived_data/`；
`reproduce.py` 随后重算每个核心数字并把七张图重画到 `reproduced/`。

## 预期校验点

| 阶段 | 校验 |
|---|---|
| 1 | `online/results/expansion-v1/expansion_outcomes.csv` 有 30 行 |
| 2 | `online/results/holdout-evaluation-v1/` 存在 |
| 3 | 规则恢复 45/60，Qwen 34/60，GLM 35/60，规则蒸馏 33/60 |
| 4 | 三个来源在未见故障上均恢复 0/24 |
| 5 | 全因子 36 行；成本敏感性 480 行 |
| 6 | 场景 16/18/20 恢复 5/5，17/19 恢复 0/5 |
| 7 | `reproduced/figures/` 有 7 个 PNG，文件名与 `figures/` 一致 |
