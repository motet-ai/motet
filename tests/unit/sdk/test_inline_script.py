"""
Motet - Inline Script Metadata (PEP 723) Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for how a skills bundle's ``# /// script`` blocks are read and
    held to what publish can build: the SDK reader
    (``motet_sdk.inline_script``), the platform lint (``_lint_inline_scripts``
    and the portability warning it quiets), the catalog's
    ``exec.inline_scripts`` and ``exec.inline_dependencies_sha256``, and the
    activation's list of scripts to run with ``uv run``.

Dependencies:
    - pytest: Test framework
    - motet_sdk.inline_script: the reader
    - motet.core.bundles.bundle_lint: the lint gate
    - motet.core.bundles.bundle_catalog: the catalog a publish stores
    - motet.core.skills.assembly: the activation text and payload

Usage:
    pytest tests/unit/sdk/test_inline_script.py

Notes:
    - Blocks are written as authors write them, including ones ``uv init
      --script`` generates.
"""

from __future__ import annotations

from typing import Dict, List

import pytest

from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.bundle_lint import _lint_bundle, _lint_inline_scripts, _lint_skill_portability
from motet_sdk import inline_script

BLOCK = """# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pypdf>=5",
#   "pdfplumber[image]>=0.11; python_version >= '3.9'",
# ]
# ///
"""

SKILL_MD = b"---\nname: pdf\ndescription: Fill PDF forms.\n---\nRun `uv run scripts/fill.py`.\n"
MANIFEST = b'format_version: "1"\ntype: skills\nnamespace: pdfs\nname: pdfs\nversion: "1.0.0"\ndescription: PDF skills\npermissions: {}\n'


def _bundle(**scripts: str) -> Dict[str, bytes]:
    files = {"manifest.yaml": MANIFEST, "skills/pdf/SKILL.md": SKILL_MD}
    files.update({f"skills/pdf/scripts/{name.replace('__', '.')}": text.encode() for name, text in scripts.items()})
    return files


def _messages(errors: List) -> List[str]:
    return [e.message for e in errors]


# --- the reader ---

def test_a_block_is_read_with_its_python_and_packages() -> None:
    found = inline_script.read_block("skills/pdf/scripts/fill.py", BLOCK + "import pypdf\n")
    assert found is not None and found.problems == ()
    assert found.requires_python == ">=3.11"
    assert found.dependencies == ("pypdf>=5", "pdfplumber[image]>=0.11; python_version >= '3.9'")
    assert found.block.startswith("# /// script\n") and found.block.endswith("# ///")
    assert "import pypdf" not in found.block


def test_a_script_without_a_block_is_none() -> None:
    assert inline_script.read_block("x.py", "import os\n") is None


def test_a_block_of_another_type_is_ignored() -> None:
    assert inline_script.read_block("x.py", "# /// pyproject\n# [run]\n# ///\n") is None


def test_uv_init_scripts_empty_block_reads() -> None:
    found = inline_script.read_block("x.py", '# /// script\n# requires-python = ">=3.13"\n# dependencies = []\n# ///\n')
    assert found is not None and found.dependencies == () and found.requires_python == ">=3.13"


@pytest.mark.parametrize("block, problem", [
    (BLOCK + "\n" + BLOCK, "more than one"),
    ("# /// script\n# dependencies = [\n# ///\n", "not valid TOML"),
    ('# /// script\n# requires-python = 3.11\n# ///\n', "requires-python must be a string"),
    ('# /// script\n# dependencies = "pypdf"\n# ///\n', "list of strings"),
    ('# /// script\n# dependencies = ["pypdf @ https://example.com/pypdf.whl"]\n# ///\n', "plain package requirement"),
    ('# /// script\n# dependencies = ["./vendor/pypdf"]\n# ///\n', "plain package requirement"),
    ('# /// script\n# dependencies = ["-e git+https://x"]\n# ///\n', "plain package requirement"),
    ('# /// script\n# dependencies = []\n# [tool.uv]\n# index-url = "https://mirror"\n# ///\n', "index-url"),
    ('# /// script\n# dependencies = []\n# [tool.uv.sources]\n# pypdf = { git = "https://x" }\n# ///\n', "sources"),
])
def test_what_publish_refuses_in_a_block(block: str, problem: str) -> None:
    found = inline_script.read_block("s.py", block)
    assert found is not None and any(problem in p for p in found.problems), found


def test_other_tool_settings_pass() -> None:
    found = inline_script.read_block(
        "s.py", '# /// script\n# dependencies = ["pypdf"]\n# [tool.uv]\n# exclude-newer = "2026-10-01T00:00:00Z"\n# ///\n')
    assert found is not None and found.problems == () and found.tool == {"uv": {"exclude-newer": "2026-10-01T00:00:00Z"}}


def test_which_files_are_scripts() -> None:
    files = {
        "skills/pdf/scripts/fill.py": BLOCK.encode(),
        "skills/pdf/scripts/run": b"#!/usr/bin/env -S uv run --script\n" + BLOCK.encode(),
        "skills/pdf/scripts/notes.sh": b"#!/bin/sh\n" + BLOCK.encode(),
        "skills/pdf/SKILL.md": BLOCK.encode(),
        "tools/x.py": BLOCK.encode(),
    }
    assert inline_script.skill_script_paths(files) == ["skills/pdf/scripts/fill.py", "skills/pdf/scripts/run"]


def test_a_lockfile_beside_a_script_is_part_of_it_and_of_the_hash() -> None:
    files = _bundle(fill__py=BLOCK)
    plain = inline_script.inline_dependencies_sha256(inline_script.inline_scripts(files), files)
    files["skills/pdf/scripts/fill.py.lock"] = b"version = 1\n"
    scripts = inline_script.inline_scripts(files)
    assert scripts[0].lockfile == "skills/pdf/scripts/fill.py.lock"
    locked = inline_script.inline_dependencies_sha256(scripts, files)
    files["skills/pdf/scripts/fill.py.lock"] = b"version = 2\n"
    assert len({plain, locked, inline_script.inline_dependencies_sha256(inline_script.inline_scripts(files), files)}) == 3


def test_the_hash_ignores_code_and_follows_the_block() -> None:
    a = _bundle(fill__py=BLOCK + "print(1)\n")
    b = _bundle(fill__py=BLOCK + "print(2)\n")
    c = _bundle(fill__py=BLOCK.replace("pypdf>=5", "pypdf>=6") + "print(1)\n")
    digest = lambda f: inline_script.inline_dependencies_sha256(inline_script.inline_scripts(f), f)  # noqa: E731
    assert digest(a) == digest(b) != digest(c)
    assert inline_script.inline_dependencies_sha256([]) == ""


# --- the lint gate ---

def test_lint_passes_a_good_block() -> None:
    assert _lint_inline_scripts(_bundle(fill__py=BLOCK)) == []


def test_lint_refuses_what_the_reader_refuses() -> None:
    errors = _lint_inline_scripts(_bundle(fill__py='# /// script\n# dependencies = ["x @ https://e.com/x.whl"]\n# ///\n'))
    assert [e.severity for e in errors] == ["error"] and "plain package requirement" in errors[0].message


@pytest.mark.parametrize("requires, ok", [(">=3.11", True), (">=3.10,<3.13", True), ("~=3.14.1", True),
                                          (">=3.13", True), ("==3.12.*", True), ("<3.12", False),
                                          ("~=3.11.4", False), (">=3.20", False)])
def test_lint_holds_requires_python_to_a_python_scripts_run_on(requires: str, ok: bool) -> None:
    """The stack's 3.14, or one publish installs (MOTET_SKILL_SCRIPT_PYTHONS, default 3.12 to 3.14)."""
    errors = _lint_inline_scripts(_bundle(fill__py=f'# /// script\n# requires-python = "{requires}"\n# ///\n'))
    assert (errors == []) is ok
    if not ok:
        assert "admits no Python skill scripts run on" in errors[0].message


def test_the_offered_pythons_are_the_operators(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution.image_stacks import script_python

    assert script_python(">=3.13") == "" and script_python(">=3.11") == ""
    assert script_python(">=3.12,<3.14") == "3.13" and script_python(">=3.12,<3.13") == "3.12"
    assert script_python("<3.12") is None
    monkeypatch.setenv("MOTET_SKILL_SCRIPT_PYTHONS", "3.11,3.12")
    assert script_python(">=3.12,<3.14") == "3.12" and script_python("==3.13.*") is None
    assert script_python("<3.12") == "3.11"


def test_lint_names_a_requires_python_that_is_not_a_specifier() -> None:
    errors = _lint_inline_scripts(_bundle(fill__py='# /// script\n# requires-python = "three"\n# ///\n'))
    assert "not a version specifier" in errors[0].message


def test_the_full_gate_runs_the_rule() -> None:
    passed, errors = _lint_bundle(_bundle(fill__py='# /// script\n# requires-python = "<3.11"\n# ///\n'))
    assert not passed and any("admits no Python" in m for m in _messages(errors))


def test_a_script_with_a_block_gets_no_undeclared_import_warning() -> None:
    declared = _lint_skill_portability(_bundle(fill__py=BLOCK + "import pypdf\n"))
    undeclared = _lint_skill_portability(_bundle(fill__py="import pypdf\n"))
    assert not any("third-party" in m for m in _messages(declared))
    assert any("'# /// script' block" in m for m in _messages(undeclared))


# --- the catalog ---

def test_the_catalog_records_the_scripts_and_their_hash() -> None:
    files = _bundle(fill__py=BLOCK, read__py="print('no block')\n")
    exec_block = _extract_bundle_catalog("pdfs", files)["exec"]
    assert exec_block["inline_scripts"] == [{
        "path": "skills/pdf/scripts/fill.py", "requires_python": ">=3.11",
        "dependencies": ["pypdf>=5", "pdfplumber[image]>=0.11; python_version >= '3.9'"],
    }]
    assert exec_block["inline_dependencies_sha256"] == inline_script.inline_dependencies_sha256(
        inline_script.inline_scripts(files), files)


def test_a_bundle_without_blocks_gets_no_inline_fields() -> None:
    catalog = _extract_bundle_catalog("pdfs", _bundle(read__py="print(1)\n"))
    assert "inline_scripts" not in (catalog.get("exec") or {})


# --- the activation ---

def test_the_activation_names_the_scripts_to_run_with_uv_run(tmp_path) -> None:
    from motet.core.skills.assembly import activate_skill_record
    from motet.core.skills.registry import RegisteredSkill

    skill = tmp_path / "pdf"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(SKILL_MD)
    (skill / "scripts" / "fill.py").write_text(BLOCK + "import pypdf\n")
    (skill / "scripts" / "plain.py").write_text("print(1)\n")
    rec = RegisteredSkill(skill_id="pdfs.pdf", bundle_id="pdfs", name="pdf", description="Fill PDF forms.",
                          skill_md_path=skill / "SKILL.md", source="bundle", bundle_version="v1")
    message, _ref, payload = activate_skill_record(rec)
    assert "<uv_run_scripts><script>scripts/fill.py</script></uv_run_scripts>" in message.content
    assert "uv run scripts/fill.py" in message.content and "plain.py</script>" not in message.content
    assert payload["execution"]["uv_run_scripts"] == ["scripts/fill.py"]


def test_a_skill_without_blocks_gets_no_uv_run_list(tmp_path) -> None:
    from motet.core.skills.assembly import activate_skill_record
    from motet.core.skills.registry import RegisteredSkill

    skill = tmp_path / "pdf"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(SKILL_MD)
    (skill / "scripts" / "plain.py").write_text("print(1)\n")
    rec = RegisteredSkill(skill_id="pdfs.pdf", bundle_id="pdfs", name="pdf", description="Fill PDF forms.",
                          skill_md_path=skill / "SKILL.md", source="bundle", bundle_version="v1")
    message, _ref, payload = activate_skill_record(rec)
    assert "uv_run_scripts" not in message.content and "uv_run_scripts" not in payload["execution"]


def test_the_inline_build_audits_only_the_scripts_packages() -> None:
    """The throwaway environment's pip and setuptools never fail or clutter a script's audit."""
    from motet_sdk.bundle_build.build_inline_env import script_findings

    result = {"findings": [{"package": "pip", "id": "A"}, {"package": "PyPDF", "id": "B"}],
              "blocking": [{"package": "setuptools", "id": "C"}, {"package": "pypdf", "id": "D"}]}
    mine = script_findings(result, {"pypdf": "7.0.0"})
    assert [f["id"] for f in mine["findings"]] == ["B"] and [b["id"] for b in mine["blocking"]] == ["D"]
