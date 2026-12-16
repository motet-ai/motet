"""
Motet - Skills Import Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for turning Agent Skills folders into a skills bundle
    (``motet_sdk.skills_import``): one folder or every skill under a path,
    each kept byte for byte under its ``SKILL.md`` name; the folders skipped
    and why; the manifest, ``config/exec.yaml`` and ``config/source.yaml``
    written; the preview; the zip unpacking's refusals; and that the bundle
    passes the platform's lint.

Dependencies:
    - pytest: Test framework
    - motet_sdk.skills_import: the import
    - motet.core.bundles.bundle_lint: the platform's lint gate

Usage:
    pytest tests/unit/sdk/test_skills_import.py

Notes:
    - Sources are built in a temporary directory; nothing is fetched.
"""

from __future__ import annotations

import io
import stat
import zipfile
from pathlib import Path
from typing import Dict

import pytest
import yaml

from motet.core.bundles.bundle_lint import _lint_bundle
from motet_sdk.skills_import import ImportRefused, import_skills, single_top_folder, unpack_zip

PDF = b"---\nname: pdf\ndescription: Fill PDF forms.\nlicense: Apache-2.0\n---\nRun `uv run scripts/fill.py`.\n"
FILL = b'# /// script\n# dependencies = ["pypdf>=5"]\n# ///\nimport pypdf\n'
XLSX = b"---\nname: xlsx\ndescription: Spreadsheets.\n---\nSee `../pdf/SKILL.md`.\n"


def _tree(root: Path, files: Dict[str, bytes]) -> Path:
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _repo(tmp_path: Path) -> Path:
    return _tree(tmp_path / "repo", {
        "README.md": b"skills\n",
        "skills/pdf/SKILL.md": PDF, "skills/pdf/scripts/fill.py": FILL, "skills/pdf/LICENSE.txt": b"Apache\n",
        "skills/spreadsheets/SKILL.md": XLSX,
        "skills/pdf/examples/inner/SKILL.md": b"---\nname: inner\ndescription: An example.\n---\nAn example skill.\n",
        "skills/.hidden/SKILL.md": b"---\nname: hidden\ndescription: x\n---\n",
        "skills/broken/SKILL.md": b"no frontmatter\n",
        "skills/dupe/SKILL.md": PDF,
    })


def test_every_skill_under_a_path_imports_unchanged_under_its_name(tmp_path: Path) -> None:
    result = import_skills(_repo(tmp_path), path="skills", name="office", source={"kind": "git", "url": "https://x"})
    assert result.files["skills/pdf/SKILL.md"] == PDF
    assert result.files["skills/pdf/scripts/fill.py"] == FILL
    assert result.files["skills/pdf/examples/inner/SKILL.md"].startswith(b"---")  # a skill inside a skill is its file
    assert result.files["skills/xlsx/SKILL.md"] == XLSX  # placed under its SKILL.md name
    assert not any(p.startswith("skills/hidden/") or p.startswith("skills/inner/") for p in result.files)
    names = [s["name"] for s in result.preview["skills"]]
    assert names == ["pdf", "xlsx"]
    skipped = {s["folder"]: s["reason"] for s in result.preview["skipped"]}
    assert "frontmatter" in skipped["skills/broken"] and "already imports the name 'pdf'" in skipped["skills/dupe"]
    xlsx = next(s for s in result.preview["skills"] if s["name"] == "xlsx")
    assert xlsx["renamed"] and xlsx["folder"] == "skills/spreadsheets"


def test_one_folder_imports_alone(tmp_path: Path) -> None:
    result = import_skills(_repo(tmp_path), path="skills/pdf", name="pdf-tools")
    assert [s["name"] for s in result.preview["skills"]] == ["pdf"]


def test_the_written_files_and_the_preview(tmp_path: Path) -> None:
    source = {"kind": "git", "url": "https://github.com/acme/skills", "ref": "main", "commit": "a" * 40, "path": "skills"}
    result = import_skills(_repo(tmp_path), path="skills", name="office", namespace="acme-office", version="2.0.0",
                           network={"hosts": ["api.example.com"]}, source=source)
    manifest = yaml.safe_load(result.files["manifest.yaml"])
    assert manifest["type"] == "skills" and manifest["name"] == "office" and manifest["namespace"] == "acme-office"
    assert manifest["version"] == "2.0.0" and manifest["permissions"] == {}
    assert yaml.safe_load(result.files["config/exec.yaml"]) == {"base_image_stack": "code",
                                                                "network": {"hosts": ["api.example.com"]}}
    assert yaml.safe_load(result.files["config/source.yaml"]) == source
    pdf = result.preview["skills"][0]
    assert pdf["license"] == "Apache-2.0" and pdf["license_files"] == ["LICENSE.txt"]
    assert pdf["scripts"] == [{"path": "scripts/fill.py", "dependencies": ["pypdf>=5"], "requires_python": "",
                               "problems": []}]
    assert result.preview["skills"][1]["links"] == ["pdf"]


def test_the_network_defaults_to_none(tmp_path: Path) -> None:
    result = import_skills(_repo(tmp_path), path="skills/pdf", name="pdf-tools")
    assert yaml.safe_load(result.files["config/exec.yaml"])["network"] == "none"


def test_the_imported_bundle_passes_the_platforms_lint(tmp_path: Path) -> None:
    result = import_skills(_repo(tmp_path), path="skills", name="office")
    passed, errors = _lint_bundle(result.files)
    assert passed, [e.message for e in errors if e.severity == "error"]


@pytest.mark.parametrize("kwargs, reason", [
    ({"path": "../elsewhere"}, "leaves the source"),
    ({"path": "missing"}, "not a folder"),
    ({"name": "Bad.Name"}, "lowercase"),
    ({"network": "everything"}, "network must be"),
])
def test_what_an_import_refuses(tmp_path: Path, kwargs: Dict, reason: str) -> None:
    args = {"path": "skills", "name": "office", **kwargs}
    with pytest.raises(ImportRefused, match=reason):
        import_skills(_repo(tmp_path), **args)


def test_no_skill_left_is_refused_with_the_reasons(tmp_path: Path) -> None:
    root = _tree(tmp_path / "r", {"a/SKILL.md": b"no frontmatter\n"})
    with pytest.raises(ImportRefused, match="no skill to import: a: its SKILL.md has no frontmatter"):
        import_skills(root, name="x")


def test_a_folder_with_a_link_is_skipped(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "skills/pdf/secret").symlink_to(tmp_path)
    result = import_skills(root, path="skills", name="office")
    skipped = {s["folder"]: s["reason"] for s in result.preview["skipped"]}
    assert "symbolic link (secret)" in skipped["skills/pdf"]
    assert not any(p.endswith("/secret") for p in result.files)
    # The other folder with the same skill name takes it once the first is skipped.
    assert next(s for s in result.preview["skills"] if s["name"] == "pdf")["folder"] == "skills/dupe"


# --- archives ---

def _zip(entries: Dict[str, bytes], *, link: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
    return buf.getvalue()


def test_an_archive_unpacks_and_imports(tmp_path: Path) -> None:
    unpack_zip(_zip({"skills-main/pdf/SKILL.md": PDF, "skills-main/pdf/scripts/fill.py": FILL}), tmp_path / "u")
    top = single_top_folder(tmp_path / "u")
    assert top.name == "skills-main"
    assert [s["name"] for s in import_skills(top, name="pdfs").preview["skills"]] == ["pdf"]


@pytest.mark.parametrize("entries, link, reason", [
    ({"../evil.txt": b"x"}, "", "leaves its folder"),
    ({"/abs/evil.txt": b"x"}, "", "leaves its folder"),
    ({"ok.txt": b"x"}, "link", "holds a link"),
])
def test_an_archive_that_escapes_or_links_is_refused(tmp_path: Path, entries: Dict[str, bytes], link: str, reason: str) -> None:
    with pytest.raises(ImportRefused, match=reason):
        unpack_zip(_zip(entries, link=link), tmp_path / "u")


def test_something_that_is_not_a_zip_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ImportRefused, match="not a zip"):
        unpack_zip(b"not a zip", tmp_path / "u")


def test_the_catalog_records_where_an_import_came_from(tmp_path: Path) -> None:
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    source = {"kind": "git", "url": "https://github.com/acme/skills", "ref": "main", "commit": "a" * 40, "path": "skills"}
    result = import_skills(_repo(tmp_path), path="skills", name="office", source=source)
    assert _extract_bundle_catalog("office", result.files)["source"] == source
    assert "source" not in _extract_bundle_catalog("office", {k: v for k, v in result.files.items()
                                                              if k != "config/source.yaml"})


def test_a_long_description_imports_with_a_warning_and_a_capped_catalog_entry(tmp_path: Path) -> None:
    """Published sets run past the format's 1024 (anthropics/skills' claude-api is 1068): warn, cap the catalog."""
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    words = ("Reference for the API. " * 60).strip()
    long = f"---\nname: long\ndescription: {words}\n---\nbody\n".encode()
    root = _tree(tmp_path / "r", {"pdf/SKILL.md": PDF, "long/SKILL.md": long})
    result = import_skills(root, name="set")
    assert [s["name"] for s in result.preview["skills"]] == ["long", "pdf"] and result.preview["skipped"] == []
    assert result.files["skills/long/SKILL.md"] == long
    passed, errors = _lint_bundle(result.files)
    assert passed and any("'description' exceeds 1024" in e.message for e in errors if e.severity == "warning")
    entry = next(s for s in _extract_bundle_catalog("set", result.files)["skills"] if s["name"] == "long")
    assert len(entry["description"]) <= 1024 and entry["description"].endswith("…")
    kept = entry["description"][:-1]
    assert words.startswith(kept) and words[len(kept)] in " ."  # cut at a word, not inside one


def test_a_name_past_the_formats_limit_is_skipped(tmp_path: Path) -> None:
    name = "a" * 65
    root = _tree(tmp_path / "r", {"pdf/SKILL.md": PDF, f"{name}/SKILL.md": f"---\nname: {name}\ndescription: x\n---\nb\n".encode()})
    result = import_skills(root, name="set")
    assert [s["name"] for s in result.preview["skills"]] == ["pdf"]
    assert "name is longer than 64 characters" in result.preview["skipped"][0]["reason"]


def test_the_folder_the_source_names_is_not_a_rename(tmp_path: Path) -> None:
    root = _tree(tmp_path / "fetched", {"SKILL.md": PDF})
    assert import_skills(root, name="pdf-tools").preview["skills"][0]["renamed"] is False


def test_frontmatter_reads_as_the_platform_reads_it(tmp_path: Path) -> None:
    """CRLF line ends and an unquoted value holding ': ' import, as the platform's skill parser loads them."""
    from motet.core.skills.parser import parse_skill_markdown_text

    crlf = b"---\r\nname: crlf\r\ndescription: Line ends from Windows.\r\n---\r\nBody.\r\n"
    colon = b"---\nname: colon\ndescription: Use when: the user asks about PDFs\n---\nBody.\n"
    root = _tree(tmp_path / "r", {"crlf/SKILL.md": crlf, "colon/SKILL.md": colon})
    result = import_skills(root, name="set")
    by_name = {s["name"]: s for s in result.preview["skills"]}
    assert sorted(by_name) == ["colon", "crlf"] and not result.preview["skipped"]
    assert by_name["colon"]["description"] == "Use when: the user asks about PDFs"
    assert result.files["skills/crlf/SKILL.md"] == crlf  # the folder stays byte for byte
    for name, raw in (("crlf", crlf), ("colon", colon)):
        doc = parse_skill_markdown_text(raw.decode(), source_hint=name)
        assert (doc.name, doc.description) == (name, by_name[name]["description"])


def test_parse_network_and_slug() -> None:
    from motet_sdk.skills_import import parse_network, slug

    assert parse_network("") == "none" and parse_network(" open ") == "open"
    assert parse_network("hosts: a.example.com, b.example.com") == {"hosts": ["a.example.com", "b.example.com"]}
    for bad in ("everything", "hosts:"):
        with pytest.raises(ImportRefused, match="network must be none, open or hosts:"):
            parse_network(bad)
    assert slug(" My Skills.v2 ") == "my-skills-v2"


def test_zip_source_takes_the_path_in_the_archives_top_folder(tmp_path: Path) -> None:
    from motet_sdk.skills_import import zip_source

    data = _zip({"skills-main/skills/pdf/SKILL.md": PDF})
    folder, source, digest = zip_source(data, tmp_path, filename="s.zip", path="/skills/pdf/")
    assert folder == (tmp_path / "archive/skills-main/skills/pdf").resolve()
    assert source == {"kind": "zip", "filename": "s.zip", "archive_sha256": digest, "path": "skills/pdf"}
    with pytest.raises(ImportRefused, match="leaves the source"):
        zip_source(data, tmp_path / "again", filename="s.zip", path="../x")
