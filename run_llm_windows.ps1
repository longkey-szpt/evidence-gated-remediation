# Generate all LLM candidate sets on the Windows GPU host.
# Run from the repository root after Stage 1/3/4 rule-side expansions exist.

$ABS = (Get-Location).Path
$Qwen = "$ABS\models\Qwen2.5-7B-Instruct-GGUF\qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf"
$Glm  = "$ABS\models\GLM-4-9B-Chat-GGUF\glm-4-9b-chat-Q4_K_M.gguf"

python online/generate_llm_candidates.py --data "$ABS\online\results\expansion-v1" --expected 30 --output "$ABS\online\results\llm-development-v1" --candidate-source qwen25_7b_rag_online_v1
python online/generate_llm_candidates.py --data "$ABS\online\results\holdout-v1" --expected 20 --output "$ABS\online\results\llm-holdout-v1" --candidate-source qwen25_7b_rag_online_v1

python online/generate_llm_candidates.py --data "$ABS\online\results\confirmatory-v2" --expected 60 --output "$ABS\online\results\llm-confirmatory-v2" --candidate-source qwen25_7b_rag_online_v1
python online/generate_llm_candidates.py --data "$ABS\online\results\confirmatory-v2" --expected 60 --output "$ABS\online\results\llm-confirmatory-v2-glm4" --model-path $Glm --model-name "GLM-4-9B-Chat Q4_K_M" --candidate-source glm4_9b_chat_rag_online_v1
python online/generate_llm_candidates.py --data "$ABS\online\results\confirmatory-v2" --expected 60 --output "$ABS\online\results\llm-confirmatory-v2-rule-doc" --candidate-source qwen25_7b_rule_doc_online_v1 --rule-doc

python online/generate_llm_candidates.py --data "$ABS\online\results\unseen-v1" --expected 24 --output "$ABS\online\results\llm-unseen-qwen" --candidate-source qwen25_7b_rag_online_v1
python online/generate_llm_candidates.py --data "$ABS\online\results\unseen-v1" --expected 24 --output "$ABS\online\results\llm-unseen-glm4" --model-path $Glm --model-name "GLM-4-9B-Chat Q4_K_M" --candidate-source glm4_9b_chat_rag_online_v1

Write-Host "LLM candidate generation complete. Copy the *plans* directories to the Linux host before running run_all_linux.sh."
