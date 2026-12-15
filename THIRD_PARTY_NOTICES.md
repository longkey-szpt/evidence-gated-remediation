# Third-Party Notices

This work uses the following third-party assets.

- Qwen2.5-7B-Instruct (`Qwen/Qwen2.5-7B-Instruct-GGUF`): Apache-2.0, Alibaba Cloud.
- GLM-4-9B-Chat (`bartowski/glm-4-9b-chat-GGUF`): model weights under the
  original GLM-4 license; GGUF quantization by bartowski.
- ITBench scenarios (`IT-Bench/ITBench`): used for external Kubernetes
  validation; see the ITBench repository for its license.
- AIOpsLab (`microsoft/AIOpsLab`, MIT): the Naive ReAct baseline adapts its
  public flow; the two adapter files used (`clients/react.py`,
  `clients/utils/templates.py`) are bundled under `external/AIOpsLab/`.
- Mininet, Open vSwitch, llama-cpp-python, scikit-learn, NumPy, Matplotlib:
  each under its own open-source license.

Model weights are not redistributed in this repository.
