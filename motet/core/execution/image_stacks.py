"""
Motet - Platform image-stack registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    What is an image stack?
    -----------------------
    "Image stack" is Motet's term for the **curated base image layer** that a
    bundle's exec image is built on top of. It is analogous to a Cloud Native
    Buildpacks `stack`_ (a maintained build/run base-image pair) and is
    **orthogonal** to the workspace seat it runs in (a Firecracker microVM
    or a Docker container), which is **how** it runs, not **what is inside it**.

    A bundle pins which stack it targets via ``config/exec.yaml``::

        base_image_stack: python-minimal
        requirements_path: exec/requirements.txt

    The deployer combines the resolved
    stack image with the bundle's ``requirements.txt`` to produce a
    ``image@sha256:...`` ref it pins into the catalog.

    .. _stack: https://buildpacks.io/docs/concepts/components/stack/

    Why a registry?
    ---------------
    Three downstream consumers need to ask the same question — *"is X a known
    stack and what image does it resolve to?"*:

    1. **Validate / publish lint** — warn operators when
       ``base_image_stack`` is set to something the platform does not know.
    2. **Deployer build orchestration** —
       resolve the stack name to an OCI ref and pass it as ``BASE_IMAGE`` to the
       in-repo Dockerfile so the bake-on-top pattern uses the right base.
    3. **Ops UI** (BundlesPage / future stacks page) — show operators which stacks
       exist, which are pinned, and which still need to be wired up.

    A single registry source-of-truth keeps all three honest.

    Configuration model
    -------------------
    The registry has two tiers (in this order; later wins):

    1. **Builtins** — a small list of names every Motet install knows about.
       ``python-minimal`` is the upstream ``python:3.14-slim``; ``code`` is
       the Motet-built ``docker/images/code`` image (Python with ``uv``, Node,
       git, the build toolchain, LibreOffice, Poppler, pandoc) at its
       release tag in ``MOTET_IMAGE_REGISTRY`` (default ``ghcr.io/motet-ai``),
       which local compose builds and a deployed stack re-pins to its own
       registry. Builtins that are not
       pinned to a usable image have ``oci_image_ref=""`` (a placeholder
       until an operator fills it in).

    2. **Env overrides / additions** — operators populate or add stacks via env::

           MOTET_IMAGE_STACK_PYTHON_MINIMAL=registry.example.com/motet/python-minimal@sha256:...
           MOTET_IMAGE_STACK_PYTHON_MINIMAL_DESCRIPTION=Python 3.14 + stdlib + small wheels
        MOTET_IMAGE_STACK_PYTHON_DATA_SCIENCE=registry.example.com/motet/python-ds@sha256:...
        MOTET_IMAGE_STACK_PYTHON_DATA_SCIENCE_CAPABILITIES=python,numpy,pandas

       The mapping is ``MOTET_IMAGE_STACK_<NAME>`` → ``oci_image_ref``. ``<NAME>``
       is uppercased / underscored when set in env and lowercased / dashed for the
       stack name (so ``MOTET_IMAGE_STACK_PYTHON_MINIMAL`` registers
       ``python-minimal``). An optional ``..._DESCRIPTION`` companion var sets the
       human-readable description.

    This config-by-env shape is deliberate — it matches the rest of Motet's
    runtime configuration surface (no new YAML loader, no service to deploy) and
    keeps the v1 of the registry trivial. A YAML-file mode is a follow-up if the
    env surface becomes unwieldy.

    Out of scope for this slice
    ---------------------------
    - Per-stack network policy, per-stack capability filters, GPU / arch hints.
    Those are concerns and will land alongside the sandbox manager.
    - A dedicated ``/api/v1/exec/image-stacks`` *write* endpoint. Stacks are
      platform configuration, not tenant configuration; operators set them via
      env (or a future config file), not via API call.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from motet_sdk.bundle_build import DEFAULT_IMAGE_REGISTRY, ENV_IMAGE_REGISTRY, release_tag


# ---------------------------------------------------------------------------
# Public data shape
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageStack:
    """A platform-managed base image stack.

    Attributes:
        name: Stack name as referenced by ``config/exec.yaml``
            ``base_image_stack`` (e.g. ``"python-minimal"``). Lowercase,
            dash-separated by convention.
        oci_image_ref: Resolved OCI ref (recommended ``image@sha256:...``).
            Empty string when the stack is registered as a placeholder
            (e.g. a builtin that has not been wired to a concrete image yet).
        description: Human-readable summary for the ops UI / docs.
        builtin: True if the stack is in the in-repo builtin list (operators
            may still override its ``oci_image_ref`` / ``description`` via env).
    """

    name: str
    oci_image_ref: str = ""
    description: str = ""
    builtin: bool = False
    capabilities: Tuple[str, ...] = field(default_factory=tuple)
    # The programs on the stack's PATH by name (``git``, ``uv``, ``pdftotext``),
    # which a skill's required programs are checked against with its
    # capabilities. Kept apart from ``capabilities``, which resolution counts
    # to pick the smallest stack.
    programs: Tuple[str, ...] = field(default_factory=tuple)

    def carries(self, program: str) -> bool:
        """Whether the stack has ``program``: one of its programs or capabilities by name."""
        name = program.strip().lower()
        return name in {p.lower() for p in self.programs} or name in {c.lower() for c in self.capabilities}

    @property
    def is_pinned(self) -> bool:
        """True when ``oci_image_ref`` is set (any non-empty string).

        Note: this does **not** validate the ref is digest-pinned; the
        publish gate ``MOTET_REQUIRE_DIGEST_PINNED_PUBLISH`` does that.
        ``is_pinned`` only answers "does this stack resolve to a usable
        image at all".
        """
        return bool(self.oci_image_ref.strip())

    def supports_all(self, required: Tuple[str, ...]) -> bool:
        """Return whether this stack declares every required runtime capability."""
        have = set(self.capabilities)
        return all(item in have for item in required)


@dataclass(frozen=True)
class ImageStackResolution:
    """Result of resolving runtime capabilities to an image stack."""

    required_capabilities: Tuple[str, ...]
    stack: Optional[ImageStack] = None
    missing_capabilities: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def matched(self) -> bool:
        return self.stack is not None and not self.missing_capabilities


# ---------------------------------------------------------------------------
# Builtins
# ---------------------------------------------------------------------------
#
# These are the names Motet ships knowing about. ``python-minimal`` (the
# upstream image) and ``code`` (Motet-built, ADR-0195) map to usable images
# out of the box. ``python-office`` and ``python-browser`` are placeholders so
# the UI can show "exists but unpinned" and the lint can accept them as known
# names; operators point ``MOTET_IMAGE_STACK_PYTHON_OFFICE`` / ``..._BROWSER``
# at real images before bundles can build against them. ``python-minimal``
# stays upstream and has no ``uv``: a skill that runs ``uv`` uses ``code``.
#
# Adding a builtin here is a deliberate platform choice; adding an arbitrary
# new stack name is what env vars exist for.

# The conversation workspace's stack. Its default ref is this release's
# ``code-stack`` image in MOTET_IMAGE_REGISTRY (what local compose builds),
# set in ``_build_registry``; the deployer pins MOTET_IMAGE_STACK_CODE to the
# content-addressed image it pushed.
CODE_STACK = "code"
_CODE_STACK_TAG = release_tag()

# The CPython every exec stack runs (a skill workspace's interpreter). A skill
# script whose PEP 723 requires-python excludes it gets another Python
# installed at publish (``script_python``).
EXEC_STACK_PYTHON = "3.14"


def offered_script_pythons() -> List[str]:
    """The minor versions publish may install for a skill script (``MOTET_SKILL_SCRIPT_PYTHONS``), newest first."""
    from motet.core.config import get_config

    raw = str(get_config().skill_script_pythons or "")
    versions = {v.strip() for v in raw.split(",") if re.match(r"^3\.\d{1,2}$", v.strip())}
    return sorted(versions, key=lambda v: tuple(int(p) for p in v.split(".")), reverse=True)


def admits_minor(requires_python: str, minor: str) -> Optional[bool]:
    """Whether ``requires-python`` admits some release of ``minor`` (``3.14`` admits ``~=3.14.1``); None if not a specifier."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    try:
        spec = SpecifierSet(requires_python)
    except InvalidSpecifier:
        return None
    return any(spec.contains(f"{minor}.{patch}", prereleases=True) for patch in range(100))


def script_python(requires_python: str) -> Optional[str]:
    """The Python a skill script runs on: "" for the stack's own, a minor version publish installs, or None.

    None when the block's ``requires-python`` is not a specifier or admits
    neither the stack's Python nor any offered one.
    """
    if not requires_python.strip():
        return ""
    admits = admits_minor(requires_python, EXEC_STACK_PYTHON)
    if admits is None:
        return None
    if admits:
        return ""
    for minor in offered_script_pythons():
        if minor != EXEC_STACK_PYTHON and admits_minor(requires_python, minor):
            return minor
    return None

_BUILTIN_STACKS: List[ImageStack] = [
    ImageStack(
        name="python-minimal",
        oci_image_ref="python:3.14-slim",
        description="Python 3.14 + stdlib + small wheels (requests, pydantic).",
        builtin=True,
        capabilities=("python",),
        programs=("python3", "pip"),
    ),
    ImageStack(
        name=CODE_STACK,
        description=(
            "Python 3.14 + uv and pip, Node + npm (pptxgenjs, docx), git, the GitHub CLI (gh), the Google "
            "Workspace CLI (gws), jq, build essentials, LibreOffice (headless), Poppler, pandoc."
        ),
        builtin=True,
        capabilities=(
            "python",
            "uv",
            "node",
            "npm",
            "git",
            "jq",
            "build-essential",
            "libreoffice",
            "soffice",
            "poppler",
            "pandoc",
        ),
        programs=("python3", "pip", "uvx", "npx", "gcc", "make", "curl", "ssh", "unzip", "zip", "xz",
                  "pdftotext", "pdftoppm", "pdfinfo", "gh", "gws"),
    ),
    ImageStack(
        name="python-office",
        oci_image_ref="",
        description=(
            "Python 3.14 + python-docx, openpyxl, python-pptx, pypdf, LibreOffice. "
            "Operator must pin via MOTET_IMAGE_STACK_PYTHON_OFFICE before use."
        ),
        builtin=True,
        capabilities=(
            "python",
            "office",
            "docx",
            "pptx",
            "xlsx",
            "pdf",
            "libreoffice",
            "soffice",
            "poppler",
            "ghostscript",
        ),
        programs=("python3", "pip", "uv", "uvx", "pdftotext", "pdftoppm", "pdfinfo", "gs", "pandoc", "node", "npm",
                  "curl", "java", "unzip", "zip"),
    ),
    ImageStack(
        name="python-browser",
        oci_image_ref="",
        description=(
            "Python 3.14 + Playwright + Chromium (headless). "
            "Operator must pin via MOTET_IMAGE_STACK_PYTHON_BROWSER before use."
        ),
        builtin=True,
        capabilities=("python", "browser", "chromium", "playwright"),
    ),
]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


_ENV_PREFIX = "MOTET_IMAGE_STACK_"
_ENV_DESC_SUFFIX = "_DESCRIPTION"
_ENV_CAPABILITIES_SUFFIX = "_CAPABILITIES"
# Stack names are lowercase + dash-separated. We restrict to a conservative
# character set so they never need shell-escaping, never collide with
# Dockerfile-arg syntax, and round-trip cleanly through env var names.
_STACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$|^[a-z0-9]$")


def _stack_name_from_env(env_key: str) -> Optional[str]:
    """Convert ``MOTET_IMAGE_STACK_PYTHON_MINIMAL`` → ``"python-minimal"``.

    Returns ``None`` when the env key does not match the prefix or yields a
    name that would not pass :data:`_STACK_NAME_RE` (e.g. starts with a digit-
    looking pattern but contains underscores we'd refuse to translate).
    """
    if not env_key.startswith(_ENV_PREFIX):
        return None
    if env_key.endswith(_ENV_DESC_SUFFIX) or env_key.endswith(_ENV_CAPABILITIES_SUFFIX):
        return None
    tail = env_key[len(_ENV_PREFIX):]
    if not tail:
        return None
    name = tail.lower().replace("_", "-")
    if not _STACK_NAME_RE.match(name):
        return None
    return name


@dataclass
class _RegistryView:
    """Internal cache of the resolved (builtin + env) stack table."""

    by_name: Dict[str, ImageStack] = field(default_factory=dict)


def _build_registry(env: Optional[Dict[str, str]] = None) -> _RegistryView:
    """Compose the live registry from builtins + env overrides.

    ``env`` is injectable for testing; production callers pass ``None`` to
    use ``os.environ`` at call time. The registry is **not** cached at module
    scope on purpose — env vars can change across worker boots and unit tests
    routinely use ``monkeypatch.setenv`` to assert behavior.
    """
    env_map: Dict[str, str] = dict(env if env is not None else os.environ)

    by_name: Dict[str, ImageStack] = {s.name: s for s in _BUILTIN_STACKS}
    registry = (env_map.get(ENV_IMAGE_REGISTRY, "").strip() or DEFAULT_IMAGE_REGISTRY).rstrip("/")
    by_name[CODE_STACK] = replace(by_name[CODE_STACK], oci_image_ref=f"{registry}/code-stack:{_CODE_STACK_TAG}")

    # Pass 1: env-set refs override builtins or register new stacks.
    for key, value in env_map.items():
        if key.endswith(_ENV_DESC_SUFFIX) or key.endswith(_ENV_CAPABILITIES_SUFFIX):
            continue
        name = _stack_name_from_env(key)
        if name is None:
            continue
        ref = (value or "").strip()
        existing = by_name.get(name)
        if existing is not None:
            by_name[name] = ImageStack(
                name=name,
                oci_image_ref=ref,
                description=existing.description,
                builtin=existing.builtin,
                capabilities=existing.capabilities,
                programs=existing.programs,
            )
        else:
            by_name[name] = ImageStack(
                name=name,
                oci_image_ref=ref,
                description="",
                builtin=False,
                capabilities=(),
            )

    # Pass 2: env-set descriptions override (must come second so we know the
    # stack name is registered).
    for key, value in env_map.items():
        if not key.endswith(_ENV_DESC_SUFFIX):
            continue
        base_key = key[: -len(_ENV_DESC_SUFFIX)]
        name = _stack_name_from_env(base_key)
        if name is None or name not in by_name:
            continue
        existing = by_name[name]
        by_name[name] = ImageStack(
            name=name,
            oci_image_ref=existing.oci_image_ref,
            description=value,
            builtin=existing.builtin,
            capabilities=existing.capabilities,
            programs=existing.programs,
        )

    # Pass 3: env-set capabilities override builtins or custom stacks.
    for key, value in env_map.items():
        if not key.endswith(_ENV_CAPABILITIES_SUFFIX):
            continue
        base_key = key[: -len(_ENV_CAPABILITIES_SUFFIX)]
        name = _stack_name_from_env(base_key)
        if name is None or name not in by_name:
            continue
        existing = by_name[name]
        by_name[name] = ImageStack(
            name=name,
            oci_image_ref=existing.oci_image_ref,
            description=existing.description,
            builtin=existing.builtin,
            capabilities=_normalize_capabilities(value.split(",")),
            programs=existing.programs,
        )

    return _RegistryView(by_name=by_name)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def list_image_stacks(env: Optional[Dict[str, str]] = None) -> List[ImageStack]:
    """Return all registered stacks, sorted by name.

    Builtins always appear (even when unpinned). Env-added stacks appear
    interleaved alphabetically. Ordering is stable so the API/UI doesn't
    flicker between calls.
    """
    view = _build_registry(env)
    return sorted(view.by_name.values(), key=lambda s: s.name)


def resolve_image_stack(
    name: str,
    env: Optional[Dict[str, str]] = None,
) -> Optional[ImageStack]:
    """Look up a stack by name.

    Returns ``None`` when the name is not registered — distinct from
    "registered but unpinned" (where the returned :class:`ImageStack`
    has ``oci_image_ref == ""``). Callers that want to gate on "pinned"
    should check :attr:`ImageStack.is_pinned`.
    """
    if not name:
        return None
    view = _build_registry(env)
    return view.by_name.get(name.strip())


def pinned_image_ref(name: str, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The OCI image a stack is pinned to; None when the stack is unknown or not pinned yet.

    A workspace given None resolves the stack itself on its seat and refuses
    an unpinned one with a clear error.
    """
    stack = resolve_image_stack(name, env=env)
    if stack is None or not stack.is_pinned:
        return None
    return stack.oci_image_ref


def default_skill_image_stack() -> str:
    """The stack a skill workspace runs on when its bundle's ``config/exec.yaml`` names none."""
    return (os.getenv("MOTET_WORKSPACE_DEFAULT_IMAGE_STACK") or "").strip() or "python-minimal"


def is_known_stack(name: str, env: Optional[Dict[str, str]] = None) -> bool:
    """Convenience for lints: is this name in the registry at all?"""
    return resolve_image_stack(name, env=env) is not None


def resolve_image_stack_for_capabilities(
    required: List[str] | Tuple[str, ...],
    env: Optional[Dict[str, str]] = None,
    *,
    require_pinned: bool = True,
) -> ImageStackResolution:
    """Resolve runtime capabilities to the smallest matching stack.

    Matching is intentionally deterministic: prefer stacks with fewer
    capabilities, then builtins, then lexicographic stack name. By default only
    pinned stacks are considered usable because callers need a concrete image
    for workspace execution.
    """
    normalized = _normalize_capabilities(required)
    if not normalized:
        return ImageStackResolution(required_capabilities=())

    candidates = [
        stack
        for stack in list_image_stacks(env=env)
        if (stack.is_pinned or not require_pinned) and stack.supports_all(normalized)
    ]
    if candidates:
        candidates.sort(key=lambda s: (len(s.capabilities), not s.builtin, s.name))
        return ImageStackResolution(required_capabilities=normalized, stack=candidates[0])

    known: set[str] = set()
    for stack in list_image_stacks(env=env):
        if stack.is_pinned or not require_pinned:
            known.update(stack.capabilities)
    missing = tuple(item for item in normalized if item not in known)
    if not missing:
        # Capabilities exist individually but not in one usable stack.
        missing = normalized
    return ImageStackResolution(required_capabilities=normalized, missing_capabilities=missing)


_CAPABILITY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$|^[a-z0-9]$")


def _normalize_capabilities(values: List[str] | Tuple[str, ...]) -> Tuple[str, ...]:
    out: List[str] = []
    seen: set[str] = set()
    for raw in values:
        value = str(raw or "").strip().lower().replace("_", "-")
        if not value or not _CAPABILITY_RE.match(value) or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return tuple(out)
