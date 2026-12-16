"""
Motet - Local Model Inference

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Local model inference system for running LLMs on local hardware.
    Supports CPU, NVIDIA GPUs, and Apple Silicon (Metal) with automatic
    hardware detection and graceful fallback.

    The package exports nothing and imports no submodule, so importing
    ``motet.core.models.local.reasoning`` (the LocalAdapter path) or the
    client does not pull in ``inference_manager`` and its optional deps
    (``psutil``, llama.cpp) in API/worker images that do not run inference.

Dependencies:
    - Redis: Inter-process communication via streams
    - Optional: vllm (NVIDIA), llama-cpp-python (CPU/Metal), transformers

Usage:
    # In parent process
    from motet.core.models.local.inference_manager import LocalInferenceManager

    manager = LocalInferenceManager()
    await manager.start()

    # In workers
    from motet.core.models.local.inference_client import LocalInferenceClient

    client = LocalInferenceClient(redis_client)
    response = await client.infer(model="phi-4-mini", messages=[...])

Notes:
    - Manager runs in parent process, manages inference workers
    - Client is lightweight: pure I/O for workers (via Redis Streams)
    - Automatic hardware detection and engine selection
    - Graceful fallback to API inference if local fails
"""
