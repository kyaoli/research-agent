#!/usr/bin/env bash
# Reproduce the CPU runs sequentially after preparing the pinned datasets and models.
set -euo pipefail
cd "$(dirname "$0")/../.."
export HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES="" OPENBLAS_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false
python=.venv/bin/python
out=artifacts/retrieval-public
sha256sum -c evaluation/retrieval/model-files.sha256
"$python" evaluation/retrieval/prepare.py --offline
"$python" evaluation/retrieval/prepare_xquad.py --offline
for dataset in dataset xquad; do
    args=(--dataset "$out/$dataset.json" --threshold none --compare-threshold 0.55)
    "$python" scripts/eval_public_retrieval.py "${args[@]}" --output "$out/$dataset-multilingual.json"
    "$python" scripts/eval_public_retrieval.py "${args[@]}" --modes vector rrf \
        --embed-model BAAI/bge-small-zh-v1.5 --embed-path runtime/fastembed-cache/fast-bge-small-zh-v1.5 \
        --output "$out/$dataset-bge.json"
done
