# code image stack

Platform-managed base image for Motet's built-in **`code`** stack: the image
of an agent's conversation workspace, where it writes, builds and tests its
own code, and the stack bundles with office skills build on.

| Area | Contents |
|------|----------|
| Python | CPython 3.14 with pip and venv; `uv` and `uvx` on `PATH` |
| Node | Node.js 22 with `npm` and `npx`; `pptxgenjs` and `docx` installed globally, on `NODE_PATH` so any script can `require` them |
| Build | `build-essential` (gcc, g++, make), `git`, `jq`, `curl`, `openssh-client`, `zip`/`unzip`, `xz-utils` |
| GitHub | The GitHub CLI (`gh`), pinned by version and by the digest of its release tarball |
| Google Workspace | The Google Workspace CLI (`gws`), pinned the same way |
| Documents | LibreOffice writer, calc and impress without a GUI (`soffice --headless`), Poppler (`pdftotext`, `pdftoppm`), `pandoc`, DejaVu and Liberation fonts |

`uv` uses the image's own Python and never downloads another
(`UV_PYTHON_DOWNLOADS=never`, `UV_PYTHON_PREFERENCE=only-system`), so a
PEP 723 script runs with `uv run script.py` and installs its declared
dependencies from PyPI into the workspace's cache. The root filesystem is
read-only in a Firecracker workspace: install into a virtual environment or
with `uv`, under `/scratch`, not into the system Python. Git commits default
to the author `Motet workspace <workspace@motet.invalid>`; set your own with
`git config`.

`gh` and `git` hold no account of their own. In a conversation workspace
whose person lets the chat use their GitHub entry, the workspace's proxy adds
their credential to requests for GitHub's hosts, so both act as that person:
`GH_TOKEN` is a placeholder (`motet-placeholder-github`), never the token.
Use HTTPS remotes; an SSH remote carries no account.

`gws` holds no account of its own either, and no workspace gives it one:
nothing adds a Google credential to its requests, so a call that needs a
sign-in is answered by Google as one without.

## Build

From the repo root:

```bash
docker build -f docker/images/code/Dockerfile -t motet/code-stack:dev .
```

The context is the repository root: the image copies the SDK's bytecode script
(`motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py`). The build ends with
a check that every tool runs and that `uv run` runs a PEP 723 script on the
image's Python, then compiles the standard library and pip to unchecked-hash
bytecode and fails if any source lacks it. The first build downloads LibreOffice and the
toolchain and takes several minutes.

## How Motet pins it

- **Local compose:** `motet local up` builds the one-shot `code-stack`
  service, tagged `${MOTET_IMAGE_REGISTRY}/code-stack:${MOTET_IMAGE_TAG}`.
  That is the stack's built-in ref (`<MOTET_IMAGE_REGISTRY>/code-stack:v<version>`),
  so a local workspace runs it with no setting.
- **Deployed stacks:** the deployer builds `code-stack:<content hash of the
  Dockerfile and NOTICES>` in the stack's registry and writes
  `MOTET_IMAGE_STACK_CODE=<that ref>` to the host's `.env`. The one-shot
  `code-stack` service keeps that image on the main host, where bundles'
  exec images build on it. Firecracker seats
  receive the pin with each start, and the platform has the host export the
  stack's disk when it boots on the new pin.
- **Any other registry:** set `MOTET_IMAGE_STACK_CODE=<ref>` on the API,
  workers and platform services.

Bundles can build their exec image on this stack (`base_image_stack: code`
in `config/exec.yaml`) when their skills need `uv`, Node or the document
tools.

## Third-party notices

The image contains no Motet code. It aggregates unmodified Debian packages,
uv and Node.js, including copyleft components (GCC GPL-3.0, git GPL-2.0,
Poppler GPL-2.0, pandoc GPL-2.0+, LibreOffice MPL-2.0). Notices and exact
package manifests are baked into the image under `/usr/share/motet/` (see
[`NOTICES`](./NOTICES)); corresponding Debian source is available from
[snapshot.debian.org](https://snapshot.debian.org/).
