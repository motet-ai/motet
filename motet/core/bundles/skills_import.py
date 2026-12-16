"""
Motet - Skills Import Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    ``core.import_skills_bundle``, on the deployer worker: Agent Skills
    folders from a git repository or a zip archive, made into a ``skills``
    bundle and, after a person reviews it, published.

    1. The source. A git repository is resolved to its commit and the
       path's tree (``_resolve_ref_and_tree_sha``) and fetched at the ref
       (``_fetch_bundle_files``), held to the tenant when a tenant's admin
       asked (``tenant_repo_rules``: a public https address, pinned; the
       token from the tenant's own vault). An archive is unpacked with no
       entry leaving its folder or being a link, and its path taken in it
       (``zip_source``, as ``motet bundle init --from`` takes one).
    2. The import (``motet_sdk.skills_import.import_skills``): each folder
       unchanged under its ``SKILL.md`` name, the manifest,
       ``config/exec.yaml`` and ``config/source.yaml``. A skill the
       platform's lint refuses for an error in its own files is skipped
       with the reason, so one bad folder does not stop the set.
    3. With ``preview`` (the default), the answer is the import's preview,
       the platform's lint findings and ``source_digest`` (the path's tree
       at the commit, or the archive's hash). Nothing is stored.
    4. Without it, the source must still match the ``source_digest`` the
       preview answered (a branch that moved since is refused), and the
       bundle is published as an upload is (``core.deploy_bundle_upload``):
       lint, namespace, build, store, install for the targeting.

Dependencies:
    - motet.core.bundles.bundle_git: the fetch, the tenant rules, the caller's repo token
    - motet_sdk.skills_import: the import, the archive as a source, the network and default name rules
    - motet.core.bundles.deploy: the upload publish and the lint gate

Usage:
    answer = motet.do(import_skills_bundle, data=ImportSkillsData(
        git_url="https://github.com/anthropics/skills", ref="main", path="skills/pdf",
        name="pdf-tools", publisher="acme", caller_tenant="acme"))
    answer["preview"], answer["source_digest"], answer["lint"]

Notes:
    - Runs only for the platform caller (``_require_platform_caller``); the
      deploy API checks who may ask and sets ``caller_tenant``.
    - The source's files are written to a temporary folder for the import
      and never run.
"""

from __future__ import annotations

import base64
import io
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import structlog

from motet import motet
from motet.core.bundles.bundle_git import (
    _fetch_bundle_files,
    _repo_credentials,
    _resolve_ref_and_tree_sha,
    tenant_repo_rules,
)
from motet.core.bundles.deploy_models import (
    BUNDLE_SIZE_LIMIT_BYTES,
    BundleDeployError,
    DeployBundleUploadData,
    ImportSkillsData,
)
from motet.core.commands.decorator import get_motet_context

logger = structlog.get_logger(__name__)


def _git_source(motet_ctx: Any, data: ImportSkillsData, work: Path) -> Tuple[Path, Dict[str, Any], str]:
    """The fetched path as a folder, its source record and digest (the path's tree at the commit)."""
    if not data.ref.strip():
        raise BundleDeployError("name the branch or tag to import (ref)", details={})
    rules = tenant_repo_rules(data.git_url, data.caller_tenant) if data.caller_tenant else None
    creds = (_repo_credentials(motet_ctx, data.repo_creds_path, tenant=data.caller_tenant)
             if data.repo_creds_path else None)
    path = data.path.strip("/") or "."
    commit, tree = _resolve_ref_and_tree_sha(data.git_url, data.ref, path, creds, rules=rules)
    if not commit or not tree:
        raise BundleDeployError(f"{data.git_url} at {data.ref!r} has no folder {path!r}, or cannot be read",
                                details={"git_url": data.git_url, "ref": data.ref, "path": path})
    try:
        files = _fetch_bundle_files(data.git_url, data.ref, path, creds, rules=rules)
    except RuntimeError as e:
        raise BundleDeployError(f"Fetching the skills failed: {e}", details={"git_url": data.git_url}) from e
    root = work / "source"
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    root.mkdir(parents=True, exist_ok=True)
    source = {"kind": "git", "url": data.git_url, "ref": data.ref, "commit": commit, "path": data.path.strip("/")}
    return root, source, tree


def _archive_source(data: ImportSkillsData, work: Path) -> Tuple[Path, Dict[str, Any], str]:
    """The unpacked archive (its one top folder, then the path in it), its source record and digest."""
    from motet_sdk.skills_import import ImportRefused, zip_source

    raw = base64.b64decode(data.zip_b64)
    if len(raw) > BUNDLE_SIZE_LIMIT_BYTES:
        raise BundleDeployError(f"The archive exceeds {BUNDLE_SIZE_LIMIT_BYTES // (1024 * 1024)} MB", details={})
    try:
        return zip_source(raw, work, filename=data.archive_name, path=data.path)
    except ImportRefused as e:
        raise BundleDeployError(str(e), details={}) from e


def _drop_refused_skills(result: Any, collect: Any, fatal_of: Any) -> Tuple[List[Any], List[Any]]:
    """Skip each skill the platform's lint refuses (an error in one of its own files), keeping the rest.

    The import already skips what the Agent Skills format forbids; this
    catches any other refusal of a single skill, so one bad folder does not
    stop the set. Errors outside a skill's folder still refuse the bundle.
    """
    lint = collect(result.files)
    refused: Dict[str, str] = {}
    for error in fatal_of(lint):
        parts = str(error.file).split("/")
        if len(parts) >= 3 and parts[0] == "skills" and parts[1] not in refused:
            refused[parts[1]] = error.message
    if not refused or len(refused) >= len(result.preview["skills"]):
        return lint, fatal_of(lint)
    for name, message in refused.items():
        for path in [p for p in result.files if p.startswith(f"skills/{name}/")]:
            del result.files[path]
        skill = next(s for s in result.preview["skills"] if s["name"] == name)
        result.preview["skills"].remove(skill)
        result.preview["skipped"].append({"folder": skill["folder"], "reason": f"the platform's lint refuses it: {message}"})
    result.preview["skill_count"] = len(result.preview["skills"])
    lint = collect(result.files)
    return lint, fatal_of(lint)


def _zip(files: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel in sorted(files):
            archive.writestr(rel, files[rel])
    return buf.getvalue()


@motet.command(
    description="Import Agent Skills folders from a git repository or a zip archive as a skills bundle: "
                "preview it, or publish what was previewed.",
    timeout_seconds=960,
)
def import_skills_bundle(data: ImportSkillsData, motet: Any = None) -> Dict[str, Any]:
    """Preview, or publish, a skills bundle made from Agent Skills folders (see the module notes)."""
    from motet.core.bundles.deploy import _require_platform_caller, deploy_bundle_upload
    from motet.core.bundles.bundle_lint import _collect_lint_errors, _fatal_lint_errors
    from motet_sdk.skills_import import ImportRefused, import_skills, parse_network, slug

    _require_platform_caller(motet, "core.import_skills_bundle")
    motet_ctx = get_motet_context()
    if bool(data.git_url) == bool(data.zip_b64):
        raise BundleDeployError("name one source: git_url, or an archive", details={})
    try:
        network = parse_network(data.network)
    except ImportRefused as e:
        raise BundleDeployError(str(e), details={}) from e
    with tempfile.TemporaryDirectory(prefix="motet-skills-import-") as tmp:
        work = Path(tmp)
        if data.git_url:
            folder, source, digest = _git_source(motet_ctx, data, work)
            fallback = Path(data.path.strip("/")).name or Path(data.git_url.rstrip("/")).stem
        else:
            folder, source, digest = _archive_source(data, work)
            fallback = Path(data.path.strip("/")).name or Path(data.archive_name or "skills").stem
        if not folder.is_dir():
            raise BundleDeployError(f"The source has no folder {data.path!r}", details={})
        name = data.name.strip() or slug(fallback)
        try:
            result = import_skills(folder, name=name, namespace=data.namespace.strip().lower(),
                                   version=data.version, description=data.description, network=network,
                                   source=source)
        except ImportRefused as e:
            raise BundleDeployError(str(e), details={"source": source}) from e
    lint, fatal = _drop_refused_skills(result, _collect_lint_errors, _fatal_lint_errors)
    logger.info("import_skills_bundle", bundle_id=name, preview_only=data.preview, source_kind=source["kind"],
                skills=len(result.preview["skills"]), skipped=len(result.preview["skipped"]), lint_errors=len(fatal))
    if data.preview:
        return {"bundle_id": name, "preview": result.preview, "source_digest": digest,
                "lint": [e.model_dump() for e in lint], "passed": not fatal}
    if data.source_digest != digest:
        raise BundleDeployError(
            "The source changed since the preview: preview it again before publishing",
            details={"source_digest": data.source_digest, "now": digest},
        )
    return motet_ctx.do(
        deploy_bundle_upload,
        data=DeployBundleUploadData(zip_b64=base64.b64encode(_zip(result.files)).decode("ascii"),
                                    targeting=data.targeting, publisher=data.publisher,
                                    available_to=list(data.available_to)),
    )
