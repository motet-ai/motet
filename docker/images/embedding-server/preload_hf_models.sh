#!/usr/bin/env bash
set -euo pipefail

# Pre-download the default text embedding model into the image so the sibling
# embedding server can start without runtime Hugging Face downloads.
export HF_HOME="${HF_HOME:-/opt/imf_hf_cache}"
export TRANSFORMERS_CACHE="${HF_HOME}/transformers"
export SENTENCE_TRANSFORMERS_HOME="${HF_HOME}/sentence_transformers"
mkdir -p "$HF_HOME" "$TRANSFORMERS_CACHE" "$SENTENCE_TRANSFORMERS_HOME"

# The stack's text model (tenant text: memory, transcript records, artifact chunks) and the catalog model
# (tool discovery, Motet's own text). Both are served by this sidecar; a request names which.
MODEL="${MOTET_EMBEDDING_MODEL:-google/embeddinggemma-2}"
echo "Preloading the Hugging Face embedding model (${MODEL}) into ${HF_HOME}..."
python3 - <<PY
import torch
from sentence_transformers import SentenceTransformer
for name in ["${MODEL}"]:
    SentenceTransformer(name, model_kwargs={"torch_dtype": torch.float32})
    print("Embedding model preloaded:", name)
PY
echo "HF embedding model preload complete."
