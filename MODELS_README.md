# Model Weights

Model weights are not redistributed in this repository. Download them into
`models/` before running LLM candidate generation.

## Qwen2.5-7B-Instruct (primary single-turn LLM)

- Repo: `Qwen/Qwen2.5-7B-Instruct-GGUF` on Hugging Face
- Files: `qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf` and
  `qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf`
- Target layout:
  ```
  models/Qwen2.5-7B-Instruct-GGUF/qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf
  models/Qwen2.5-7B-Instruct-GGUF/qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf
  ```

## GLM-4-9B-Chat (second local model)

- Repo: `bartowski/glm-4-9b-chat-GGUF` on Hugging Face
- File: `glm-4-9b-chat-Q4_K_M.gguf`
- Target layout:
  ```
  models/GLM-4-9B-Chat-GGUF/glm-4-9b-chat-Q4_K_M.gguf
  ```

## Hardware

Both models were run with llama-cpp-python 0.3.4 (CUDA) on an NVIDIA RTX 3060
12 GB, temperature 0, seed 42, context 4096.
