"""
Motet - Lenient SKILL.md Loading Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Loading parses SKILL.md leniently, as the public client guide advises:
    departures from the public constraints become ``ParsedSkillDoc.issues``
    and the skill loads; only a missing description, unparseable YAML or a
    name that cannot be an id skips it. Bundle lint turns every issue into an
    error, so publishing stays strict, except non-string metadata, the
    length issues and an unquoted colon, which it warns about (quoted, the
    frontmatter gives no warning).

Dependencies:
    - pytest
    - motet.core.skills.parser: the parser
    - motet.core.bundles.bundle_reload: bundle skill registration on a worker
    - motet.core.bundles.deploy: publish lint

Usage:
    pytest tests/unit/core/skills/test_skill_parser_lenient.py -q

Notes:
    - The vendor-style fixture uses an unquoted ``description: Use this when: ...``,
      which strict YAML rejects.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet.core.skills.parser import parse_skill_markdown_text

VENDOR_COLON_SKILL = """---
name: colon-vendor
description: Use this skill when: the user asks about PDFs, forms or merging files
license: Proprietary. LICENSE.txt has complete terms
metadata:
  version: 1.0
---

# Colon vendor

Run `python3 scripts/extract.py`.
"""


def test_unquoted_colon_values_load_with_an_issue() -> None:
    doc = parse_skill_markdown_text(VENDOR_COLON_SKILL, source_hint="vendor")

    assert doc.name == "colon-vendor"
    assert doc.description == "Use this skill when: the user asks about PDFs, forms or merging files"
    assert doc.raw_frontmatter["license"] == "Proprietary. LICENSE.txt has complete terms"
    assert doc.metadata == {"version": "1.0"}
    assert any("unquoted values containing ': '" in issue for issue in doc.issues)
    assert "scripts/extract.py" in doc.body


def test_a_quoted_value_is_left_alone_by_the_retry() -> None:
    text = (
        "---\nname: quoted\ndescription: \"Already: quoted\"\n"
        "note: bad: value\n---\n\nBody\n"
    )
    doc = parse_skill_markdown_text(text)

    assert doc.description == "Already: quoted"
    assert doc.raw_frontmatter["note"] == "bad: value"


def test_the_retry_leaves_an_inline_comment_out_of_the_value() -> None:
    doc = parse_skill_markdown_text("---\nname: c\ndescription: Use when: forms  # tighten\n---\n\nBody\n")

    assert doc.description == "Use when: forms"


def test_dates_coerce_to_iso_text() -> None:
    doc = parse_skill_markdown_text(
        "---\nname: dated\ndescription: 2024-05-01\nmetadata:\n  released: 2024-05-01\n---\n\nBody\n"
    )

    assert doc.description == "2024-05-01"
    assert doc.metadata == {"released": "2024-05-01"}


def test_a_long_name_loads_with_an_issue() -> None:
    name = "a" * 70
    doc = parse_skill_markdown_text(f"---\nname: {name}\ndescription: Long name.\n---\n\nBody\n")

    assert doc.name == name
    assert any("exceeds 64 characters" in issue for issue in doc.issues)


def test_a_non_string_compatibility_is_dropped_with_an_issue() -> None:
    doc = parse_skill_markdown_text("---\nname: compat\ndescription: D.\ncompatibility: [python]\n---\n\nBody\n")

    assert doc.compatibility is None
    assert any("'compatibility' must be a string" in issue for issue in doc.issues)


def test_a_clean_skill_has_no_issues() -> None:
    doc = parse_skill_markdown_text(
        "---\nname: clean\ndescription: Clean.\ncompatibility: Python 3.11 with uv\n---\n\nBody\n"
    )

    assert doc.issues == ()
    assert doc.compatibility == "Python 3.11 with uv"


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("---\nname: no-description\n---\n\nBody\n", "requires non-empty 'description'"),
        ("---\nname: empty\ndescription: '  '\n---\n\nBody\n", "requires non-empty 'description'"),
        ("---\nname: broken\ndescription: [unclosed\n---\n\nBody\n", "Invalid YAML frontmatter"),
        ("---\nname: two words\ndescription: D.\n---\n\nBody\n", "it is the skill id and folder name"),
        ("---\nname: a.b\ndescription: D.\n---\n\nBody\n", "it is the skill id and folder name"),
        ("---\nname: ../up\ndescription: D.\n---\n\nBody\n", "it is the skill id and folder name"),
        ("No frontmatter here.\n", "must start with YAML frontmatter"),
    ],
)
def test_loading_skips_only_what_cannot_be_used(text: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_skill_markdown_text(text)


def test_a_vendor_skill_with_an_unquoted_colon_registers_on_bundle_load(tmp_path: Path) -> None:
    from motet.core.bundles.bundle_reload import _load_bundle_skills
    from motet.core.skills.registry import get_skill_registry

    bundle_id = "lenient-load-bundle"
    skill_dir = tmp_path / "skills" / "colon-vendor"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(VENDOR_COLON_SKILL, encoding="utf-8")
    reg = get_skill_registry()
    reg.unregister_bundle(bundle_id)
    try:
        registered = _load_bundle_skills(bundle_id, tmp_path, None, "v1", bundle_id)
        assert registered == [f"{bundle_id}.colon-vendor"]
        rec = reg.get(f"{bundle_id}.colon-vendor")
        assert rec is not None
        assert rec.description.startswith("Use this skill when: the user asks")
    finally:
        reg.unregister_bundle(bundle_id)


def test_bundle_lint_warns_on_an_unquoted_colon_and_nested_metadata() -> None:
    """The platform and the importer read both, so an imported vendor skill publishes; lint asks for quotes."""
    from motet.core.bundles.deploy import _collect_lint_errors

    errors = _collect_lint_errors({"skills/colon-vendor/SKILL.md": VENDOR_COLON_SKILL.encode("utf-8")})
    skill_errors = [e for e in errors if e.file == "skills/colon-vendor/SKILL.md" and e.severity == "error"]
    skill_warnings = [e for e in errors if e.file == "skills/colon-vendor/SKILL.md" and e.severity == "warning"]

    assert skill_errors == []
    [colon] = [e for e in skill_warnings if "unquoted values containing ': '" in e.message]
    assert "quote them so the skill reads as YAML outside Motet" in colon.message
    assert any("must be string-to-string" in e.message for e in skill_warnings)


def test_bundle_lint_gives_no_colon_warning_for_frontmatter_that_reads_as_strict_yaml() -> None:
    import yaml

    from motet.core.bundles.deploy import _collect_lint_errors

    quoted = VENDOR_COLON_SKILL.replace(
        "description: Use this skill when: the user asks about PDFs, forms or merging files",
        'description: "Use this skill when: the user asks about PDFs, forms or merging files"',
    ).replace("  version: 1.0", '  version: "1.0"')
    yaml.safe_load(quoted.split("---")[1])
    errors = [e for e in _collect_lint_errors({"skills/colon-vendor/SKILL.md": quoted.encode("utf-8"),
                                               "skills/colon-vendor/scripts/extract.py": b"print('ok')\n"})
              if e.file == "skills/colon-vendor/SKILL.md"]
    assert errors == []
    assert parse_skill_markdown_text(quoted, source_hint="vendor").issues == ()


def test_bundle_lint_still_refuses_a_name_that_breaks_the_format() -> None:
    from motet.core.bundles.deploy import _collect_lint_errors

    text = VENDOR_COLON_SKILL.replace("name: colon-vendor", "name: Colon_Vendor")
    errors = _collect_lint_errors({"skills/Colon_Vendor/SKILL.md": text.encode("utf-8")})
    assert any(e.severity == "error" and "'name'" in e.message for e in errors if e.file == "skills/Colon_Vendor/SKILL.md")


def test_a_long_description_or_compatibility_lints_as_a_warning_and_activation_keeps_it_whole() -> None:
    from motet.core.bundles.deploy import _collect_lint_errors
    from motet.core.skills.parser import catalog_description, parse_skill_markdown_text

    long = "word " * 230
    text = f"---\nname: long\ndescription: {long.strip()}\ncompatibility: {'c' * 501}\n---\nbody\n"
    errors = [e for e in _collect_lint_errors({"skills/long/SKILL.md": text.encode()}) if e.file == "skills/long/SKILL.md"]
    assert not [e for e in errors if e.severity == "error"]
    assert {e.message.split(" in ")[0] for e in errors if "exceeds" in e.message} == {
        "SKILL frontmatter field 'description' exceeds 1024 characters",
        "SKILL frontmatter field 'compatibility' exceeds 500 characters"}
    doc = parse_skill_markdown_text(text, source_hint="x")
    assert len(doc.description) > 1024
    capped = catalog_description(doc.description)
    assert len(capped) <= 1024 and capped.endswith("word…")
    assert catalog_description("short") == "short"
