"""
Tests for the commands CLI: listing (via API).
"""

from unittest.mock import Mock


def test_command_list_shows_targeted_projects_from_metadata(monkeypatch):
    """Projects come from metadata.targeting.project_ids; no targeting means all projects."""
    from click.testing import CliRunner
    from motet_sdk.cli.commands import commands_group

    rows = [
        {"command_type": "a.one", "metadata": {"targeting": {"project_ids": ["m1", "m2"]}}},
        {"command_type": "b.two", "metadata": {}, "motet_compatibility": ["ignored"]},
    ]
    resp = Mock()
    resp.json.return_value = {"commands": rows}
    monkeypatch.setattr("motet_sdk.cli.commands.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.commands.api_request", lambda *a, **k: resp)
    result = CliRunner().invoke(commands_group, ["list", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert "Projects: m1, m2" in result.output
    assert "ignored" not in result.output
    assert "Projects: All (no restrictions)" in result.output


def test_command_list_and_info_show_where_a_command_may_be_named(monkeypatch):
    """Each row's open_to level is printed; info also says what the level means."""
    from click.testing import CliRunner
    from motet_sdk.cli.commands import commands_group

    rows = [
        {"command_type": "core.model_stream", "open_to": "members"},
        {"command_type": "core.finalize_turn", "open_to": "authors"},
        {"command_type": "core.gather", "open_to": "internal"},
    ]
    resp = Mock()
    monkeypatch.setattr("motet_sdk.cli.commands.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.commands.api_request", lambda *a, **k: resp)

    resp.json.return_value = {"commands": rows}
    listed = CliRunner().invoke(commands_group, ["list", "--api-url", "http://localhost:8000"])
    assert listed.exit_code == 0, listed.output
    for level in ("members", "authors", "internal"):
        assert f"Open to: {level}" in listed.output

    resp.json.return_value = rows[1]
    info = CliRunner().invoke(commands_group, ["info", "core.finalize_turn", "--api-url", "http://localhost:8000"])
    assert info.exit_code == 0, info.output
    assert "Open to: authors (a workflow step, a turn hook or bundle code)" in info.output
