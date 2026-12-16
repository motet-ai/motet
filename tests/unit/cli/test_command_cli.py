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
