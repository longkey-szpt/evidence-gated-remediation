# evidence-gated-remediation

> 面向网络故障闭环修复的证据门控：论文复现所需的代码、数据、图与运行手册。

本仓库是论文 **"Evidence-Gated Closed-Loop Network Fault Remediation:
A Decomposed Evaluation of Rule and LLM Candidate Sources, Calibration, and
Risk-Coverage Trade-offs"** 的复现包，包含程序、论文引用的全部派生数据、八张图、分析脚本
和 Mininet 测试床。原始逐轮探测日志与模型权重不包含在内（见下文）。

## 两种复现路径

### 1. 快速路径（统计、表格、图）

只需 Python 3.10+、NumPy 和 Matplotlib：

```bash
pip install -r requirements.txt
python reproduce.py
```

输出：
- `reproduced/results.json` — 全部核心数字
- `reproduced/tables.md` — Markdown 表格
- `reproduced/figures/*.png` — 全部八张论文图

该路径从派生数据重新计算配对 bootstrap 区间与汇总统计，并重画全部图；
不重跑 Mininet、Kubernetes 或 LLM 推理。

### 2. 完整路径（重跑实验）

完整重跑跨两台机器、七个阶段，权威指南见 [`RUNBOOK.md`](RUNBOOK.md)。
两个辅助脚本负责自动化重复步骤：

- `run_llm_windows.ps1` — 在 GPU 主机生成全部 LLM 候选集。
- `run_all_linux.sh` — 在 Linux 测试床完成规则侧扩展、候选执行、分析、导出与绘图。

环境要求：Linux 主机（Mininet、Open vSwitch、iperf3）、NVIDIA GPU
（llama-cpp-python）、以及用于外部阶段的 Kind/Kubernetes 集群。模型权重需
按 [`MODELS_README.md`](MODELS_README.md) 单独下载：

- Qwen2.5-7B-Instruct Q4_K_M：Hugging Face 上的 `Qwen/Qwen2.5-7B-Instruct-GGUF`
- GLM-4-9B-Chat Q4_K_M：Hugging Face 上的 `bartowski/glm-4-9b-chat-GGUF`

外部 Kubernetes 阶段使用 ITBench 场景 16–20，Kind v0.27.0，Kubernetes v1.32.2。

### 虚拟机镜像

完整的 Mininet 测试床虚拟机（已配置本仓库 `vm/` 所需环境与依赖）可通过网盘下载：

> 证据门控的网络故障闭环修复-虚拟机
> 链接：https://pan.baidu.com/s/1sYZV7yOOs_l8kJ71YZAeUw?pwd=uerd
> 提取码：uerd

## 目录结构

- `figures/` — 论文八张图（也可由 `reproduce.py` 重新生成）
- `derived_data/` — 论文引用的全部结局、预测与汇总文件
- `online/` — 候选生成、分析脚本、协议与 RAG 历史
- `vm/` — Mininet 执行器与故障注入
- `confirmatory/external/` — ITBench Kubernetes 场景
- `models/` — 空目录；模型权重下载到这里
- `docs/DATA_PROVENANCE.json` — 每个派生数据文件的来源映射
- `VERIFICATION.md` — 六层复现验证记录

## 派生数据来源

`derived_data/` 下每个文件在 `docs/DATA_PROVENANCE.json` 中记录了其在实验
工作区内的来源路径。原始逐轮探测目录（observations、probes、logs）与模型
权重刻意不包含在本仓库。

## 许可证

代码：Apache-2.0。派生数据：CC BY 4.0。详见 `LICENSE` 与
`THIRD_PARTY_NOTICES.md`。
