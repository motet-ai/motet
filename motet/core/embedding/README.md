## Package: embedding

**Runtime embedding subsystem** for text embeddings, sibling-server access, and future multimodal embedding support.

### Purpose
- **Stable worker API**: `EmbeddingService` exposes `embed` and `embed_batch` (rows, as documents), `embed_query` (a question, under the model's query prompt), and `get_embedding_dimension`. The text routes take `kind` (`query` | `document`); the server applies the model's prompts, a client never writes one.
- **Topology selection**: `create_embedding_service` chooses in-process or sibling-server execution from configuration.
- **Bounded batches**: a sibling `embed_batch` goes in requests of at most `MOTET_EMBEDDING_REQUEST_MAX_BATCH` texts (default 8), one after another, each with the batch timeout (`MOTET_EMBEDDING_BATCH_TIMEOUT_SECONDS`, default 60 s; a single-text request keeps `MOTET_EMBEDDING_REQUEST_TIMEOUT_SECONDS`, 10 s). A batch that times out raises `EmbeddingServerBusyError` without a resend and without counting toward the circuit breaker; the server encodes at most `MOTET_EMBEDDING_SERVER_MAX_CONCURRENT_BATCHES` batch requests at once (default 1), and single-text requests do not wait behind them.
- **Threads per encode**: the server encodes a single text on `MOTET_EMBEDDING_SERVER_TEXT_THREADS` torch threads (default 1) and a batch on `MOTET_EMBEDDING_SERVER_BATCH_THREADS` (default 4). Each request sets its count on its own thread before it encodes (`use_encode_threads`; torch's OpenMP thread count belongs to the thread that sets it). One short text takes about as long on one thread as on every core and costs 7 to 16 times less processor time (a query 0.053 core-seconds against 0.84 on a 24-core host); a batch of four is faster on 4 threads than on 24. The in-process topology leaves torch's default.
- **Bounded encodes**: the backend caps a model at its context window (`KNOWN_MODEL_CONTEXT_TOKENS`; EmbeddingGemma 2 at 8,192 tokens, a longer text is truncated and logged as `embedding_texts_truncated`) and runs a batch in forward passes of at most `MOTET_EMBEDDING_SERVER_MAX_BATCH_TOKENS` padded tokens (default 8,192, longest first), so one encode's peak depends on the budget, not on the request. On ARM the int8 text backbone runs on the `qnnpack` quantized engine: torch's default engine there keeps buffers for every input shape it has seen and grows without bound. `tests/performance/embedding_encode_memory.py` measures it in the embedding-server image.
- **Service boundary**: `server/` exposes the FastAPI app for deployments that hoist embedding models out of worker processes.
- **Future multimodal support**: The package gives text and future image-text embedding code one owner instead of spreading it through generic services.

### Components
- `service.py`: Topology-aware `EmbeddingService` facade.
- `backends.py`: In-process `SentenceTransformer` backend (loads in float32; the stack model's text backbone is quantised to int8 in place by `quantize_text_backbone` on the engine `text_backbone_engine` picks, its image and audio encoders left as they are; `text_backbone` names the result, `int8-x86`, `int8-qnnpack` or `float32`, which the server's `/healthz` reports beside its `machine`, since vectors from different engines are close but not equal; `plan_encode_passes` groups a batch into token-bounded forward passes), shared backend protocol, `KNOWN_MODEL_DIMENSIONS` (static dimensions for the models the image ships: `google/embeddinggemma-2`, the stack's model, at 768; the MiniLM models the memory embedding comparison runs at 384) and `KNOWN_MODEL_CONTEXT_TOKENS` (input caps for shipped models whose tokenizer names none).
- `client.py`: HTTP client for the sibling embedding server (`portal_request` on a command portal).

### Embedding dimension resolution
`get_embedding_dimension` answers from `KNOWN_MODEL_DIMENSIONS` for shipped models — no HTTP round trip (sibling client) and no model load (in-process backend). Unknown models are resolved once (HTTP `/model_info` or a model load) and memoized per client.
- `server/`: FastAPI app, request/response models, and module entrypoint. The server loads its model and runs one embedding before it accepts requests, so ``GET /healthz`` answers only when embeddings are ready and the first caller after a restart does not pay the load. ``/healthz`` includes ``motet_version`` for ``GET /api/v1/version``.

### Runtime
- Distributed Docker dev uses `docker/images/embedding-server/` for the sibling server image.
- Distributed compose points workers at `http://embedding-server:8091`.
- `EmbeddingService.retarget(endpoint)` points a sibling service at a new server in place: holders of the service or its bound `embed` (worker context, discovery and memory stores) follow, and the new client keeps the old one's timeouts, retry and circuit settings. A Firecracker worker seat calls it when its wake names a different embedding endpoint than its golden was built with.

