# Docker assets

Supporting **Dockerfiles**, image build contexts, and service-specific dirs used from repository **Compose** files and CI.

## Subdirectories

Each major service often has its own README (for example **`keycloak/`**, **`redis/`**, **`vault/`**).

| Path | Typical role |
|------|----------------|
| `images/` | Base or service image definitions |
| `keycloak/` | Realm/import assets for authentication testing |
| `redis/`, `vault/` | Auxiliary service configs |
| `locked/` | Hash-pinned Python requirements per image, generated from `uv.lock` |

Use the Compose files at the repository root (`docker-compose*.yml`) as the canonical way to assemble these pieces.

## Python base images

Every image that runs Motet's own Python builds `FROM ${PYTHON_IMAGE}`, declared before the first `FROM` with the default `python:3.14-slim`: the worker chain (`images/worker`), `api`, `scheduler`, `seat-runtime`, `embedding-server`, `migrator`, `vault-init`, `test-runner`, `local-inference`, `openapi-adapter-mcp` and `keycloak/bootstrap.Dockerfile`. `--build-arg PYTHON_IMAGE=...` builds one on another base. The `code` and `python-office` stacks default to `python:3.14-slim-bookworm`. `google-workspace-mcp` defaults to `python:3.11-slim`: it installs the workspace-mcp fork's own lockfile, whose pins have no CPython 3.14 wheels.

The `media` target of `images/worker/Dockerfile` ends its build with `python -m motet.core.media.smoke`: a generated video goes through the media commands' ffmpeg functions (probe, poster, keyframes, audio), offline. In a built image, `python -m motet.core.media.smoke --transcribe` also runs the Whisper CLI (an image built with `INSTALL_WHISPER=1`; the first run downloads the model).

## Precompiled bytecode

Every image that runs Python carries its bytecode, so no process compiles the standard library, its packages or Motet's source when it starts (the images run with `PYTHONDONTWRITEBYTECODE=1`, and a bundle's packages are read-only where its process runs, so nothing compiled at run time would be kept). One script does it everywhere: the SDK's `motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py`, standard library only and run as a file. The images built from the repository root copy it to `/usr/local/share/motet/python_bytecode.py`:

- `python_bytecode.py compile` in the `RUN` that installs packages writes an unchecked-hash `.pyc` for every `.py` of the standard library and site-packages whose cache is missing, timestamp-based (as pip writes it) or made from other source bytes. A child stage therefore writes only the bytecode for what it added.
- `python_bytecode.py compile /app/motet` in the runtime stage, after the source is copied and the SDK installed (`/app/motet-sdk/src` too where the SDK is installed editable).
- `python_bytecode.py check --tree /app/motet <entry modules>` at the end of the runtime stage fails the build when a source lacks bytecode that matches its bytes, or when importing the entry modules compiles anything.

The same steps run in the images that hold no Motet code: the `code` and `python-office` stacks (standard library, pip and the office packages; both build from the repository root for the script, `docker build -f docker/images/code/Dockerfile .`) and `google-workspace-mcp` (its venv and server under `/app`). What an agent or a skill script installs at run time, in a uv environment on the workspace volume, is outside the image and is compiled where it runs.

The images built over a scratch context carry the script in that context and compile only their own prefix in the resolve stage, on the base's interpreter, then check it in the image:

| Image | Compiled | Checked |
|-------|----------|---------|
| A Python bundle's image (`motet_sdk/bundle_build/bundle.Dockerfile`) | `/opt/bundle`: the bundle's packages and its SDK | `/opt/bundle` and the base's standard library; importing `motet_sdk.process.host` and `motet_sdk.process.init` |
| A bundle's exec image (`images/bundle-exec-from-requirements`, `exec` and `exec-inline`) | `/opt/bundle` | `/opt/bundle` (the stack checks its own library when it is built) |
| A package MCP server (`images/mcp-package`, `pypi`) | `/opt/mcp`, then the base's standard library in the image | `/opt/mcp` and the standard library |

The Node bundle base compiles its Python SDK (`/opt/motet/sdk-python`) in the stage that installs it and checks it, with the Python root's library, when the base is built; the Python root (`build_python_root.sh`) compiles its standard library with `compileall` in unchecked-hash mode.

Unchecked-hash bytecode stays valid when the files are copied with new timestamps, and it is never checked against its source again: a later layer must not change a compiled `.py` (edit it before the stage's last compile).
 A unit test holds every image's Dockerfile to these steps. A Compose service that mounts the checkout over `/app` hides the baked `/app` bytecode, which is expected.

```bash
docker run --rm motet-worker python /usr/local/share/motet/python_bytecode.py check --tree /app/motet motet.core.workers.taskiq_app
```

## Bundle runtime images

`images/worker/Dockerfile` builds the worker chain and the images a hosted bundle's runtime needs. The platform owns one interpreter per bundle runtime, each from an official image pinned by digest in that file:

| What | Where | From |
|------|-------|------|
| Node, one build per major | `/opt/node/26` | `NODE26_IMAGE` |
| Python, one root per minor | `/opt/python/3.14` | `BUNDLE_PYTHON314_IMAGE`, relocated by `images/worker/build_python_root.sh` |

`worker-base` carries every one of them (a Firecracker bundle seat runs on its files). Each runtime also has a base image a bundle's image is built on, on Ubuntu 24.04 (the Firecracker guest's distribution) with its own interpreter on the `PATH`:

| Target | Published as | For |
|--------|--------------|-----|
| `bundle-base-py314` | `bundle-base:py3.14-<tag>` | `python3.14`, interpreter only: CA certificates, time zones and the root. No pip, no packages, no SDK: a bundle's image adds its own SDK and packages |
| `bundle-base-node-26` | `bundle-base-node:26-<tag>` | `node26`: Node 26 with npm and `libatomic1`, the packed `@motet/sdk`, and the Python 3.14 root with the Python SDK at `/opt/motet/sdk-python` |

A Node bundle's container runs its init (PID 1) and the developer loop's stand-in on Python: the Python 3.14 root, isolated, with `/opt/motet/sdk-python` as its only path entry. That directory holds the Python SDK and its dependencies at the versions and hashes `docker/locked/base.txt` gives them (the `sdk-python-314` stage). The base's identity reads it too. Each base repository holds only runtime-prefixed tags; another runtime is another target and another prefix.

The Python root stands on its own: the shared libraries it loads (OpenSSL, SQLite, libffi and the rest) sit in its `lib` and are found by `RUNPATH`, so the same files run on Debian, on Ubuntu and under any path binding that includes the root. `build_python_root.sh` fails the build when a module does not import from an empty environment or a library resolves outside the root. `PYTHON_IMAGE` (the Python the runtime itself runs on) is a separate argument.

```bash
docker build -f docker/images/worker/Dockerfile --target bundle-base-py314 -t local/bundle-base:py3.14-dev .
docker run --rm local/bundle-base:py3.14-dev python3 -c "import ssl, sqlite3, venv"
docker build -f docker/images/worker/Dockerfile --target bundle-base-node-26 -t local/bundle-base-node:26-dev .
docker run --rm local/bundle-base-node:26-dev node --version
```
