"""
Motet SDK - This release's SDK as the wheel a Python bundle's image installs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A Python bundle carries its own SDK: its image build installs the SDK
    of the release that builds it into the bundle's packages, frozen there
    for the life of the image. That SDK is never fetched from a package
    index. ``sdk_wheel`` packs the ``motet_sdk`` package this process is
    running (the platform worker's at publish, the CLI's in
    ``motet bundle check``) as a wheel, and the build context carries it
    beside the bundle's requirements.

    The wheel is a pure function of the SDK's files: members in path
    order, stored uncompressed with fixed times and modes, so the same SDK
    gives the same bytes on every machine and its hash can sit in a bundle
    image's content key. Its metadata names the SDK's dependencies, which
    the build resolves together with the bundle's own requirements.

Dependencies:
    - zipfile, hashlib, tomllib, importlib.metadata: stdlib only
    - motet_sdk._version: the wheel's version

Usage:
    from motet_sdk.bundle_build.sdk_wheel import sdk_wheel

    wheel = sdk_wheel()
    wheel.filename     # "motet_sdk-0.5.0-py3-none-any.whl"
    wheel.sha256       # what the content key and the build summary record
    (context_dir / wheel.filename).write_bytes(wheel.content)

Notes:
    - The dependencies come from the checkout's ``pyproject.toml`` when the
      package is imported from one, else from the installed distribution's
      metadata; an SDK with neither cannot be packed (``RuntimeError``).
    - Console scripts are left out: a bundle's packages need the modules,
      not the ``motet`` command.
"""

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import List, Tuple

from motet_sdk._version import get_version

DISTRIBUTION = "motet-sdk"
PACKAGE = "motet_sdk"
REQUIRES_PYTHON = ">=3.11"
_SKIPPED_NAMES = {".DS_Store"}
_SKIPPED_SUFFIXES = (".pyc", ".pyo")
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


@dataclass(frozen=True)
class SdkWheel:
    """The SDK packed for a bundle image build."""

    filename: str
    content: bytes
    sha256: str
    version: str


def _package_dir() -> Path:
    import motet_sdk

    return Path(motet_sdk.__file__).resolve().parent


def _requirements(package_dir: Path) -> Tuple[List[str], List[str]]:
    """``(Requires-Dist values, extras)``: the checkout's pyproject when there is one, else the installed metadata."""
    pyproject = package_dir.parent.parent / "pyproject.toml"
    if pyproject.is_file():
        import tomllib

        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project") or {}
        if project.get("name") == DISTRIBUTION:
            requires = [str(r) for r in project.get("dependencies") or []]
            extras = sorted((project.get("optional-dependencies") or {}))
            for extra in extras:
                for requirement in project["optional-dependencies"][extra]:
                    name, _, marker = str(requirement).partition(";")
                    joined = f"({marker.strip()}) and " if marker.strip() else ""
                    requires.append(f'{name.strip()}; {joined}extra == "{extra}"')
            return requires, extras
    try:
        dist = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError as exc:
        raise RuntimeError(f"{DISTRIBUTION} is neither a checkout nor an installed distribution here, "
                           "so its dependencies cannot be read to pack it for a bundle image") from exc
    return list(dist.requires or []), sorted(dist.metadata.get_all("Provides-Extra") or [])


def _files(package_dir: Path) -> List[Tuple[str, bytes]]:
    out = []
    for path in sorted(package_dir.rglob("*")):
        if (not path.is_file() or "__pycache__" in path.parts or path.name in _SKIPPED_NAMES
                or path.suffix in _SKIPPED_SUFFIXES):
            continue
        out.append((f"{PACKAGE}/{path.relative_to(package_dir).as_posix()}", path.read_bytes()))
    return out


def _record_hash(content: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()


def build_wheel(package_dir: Path, version: str) -> SdkWheel:
    """Pack ``package_dir`` (a ``motet_sdk`` package) as ``motet-sdk`` ``version``."""
    requires, extras = _requirements(package_dir)
    dist_info = f"{PACKAGE}-{version}.dist-info"
    meta = ["Metadata-Version: 2.1", f"Name: {DISTRIBUTION}", f"Version: {version}",
            "Summary: Motet SDK", "License: Apache-2.0", f"Requires-Python: {REQUIRES_PYTHON}"]
    meta += [f"Provides-Extra: {extra}" for extra in extras]
    meta += [f"Requires-Dist: {requirement}" for requirement in requires]
    members = _files(package_dir)
    members.append((f"{dist_info}/METADATA", ("\n".join(meta) + "\n").encode()))
    members.append((f"{dist_info}/WHEEL",
                    b"Wheel-Version: 1.0\nGenerator: motet-sdk\nRoot-Is-Purelib: true\nTag: py3-none-any\n"))
    record = "".join(f"{name},{_record_hash(content)},{len(content)}\n" for name, content in members)
    members.append((f"{dist_info}/RECORD", (record + f"{dist_info}/RECORD,,\n").encode()))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, content in members:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    content = buffer.getvalue()
    return SdkWheel(filename=f"{PACKAGE}-{version}-py3-none-any.whl", content=content,
                    sha256=hashlib.sha256(content).hexdigest(), version=version)


@lru_cache(maxsize=1)
def sdk_wheel() -> SdkWheel:
    """This process's SDK as a wheel, packed once."""
    return build_wheel(_package_dir(), get_version())


__all__ = ["DISTRIBUTION", "SdkWheel", "build_wheel", "sdk_wheel"]
