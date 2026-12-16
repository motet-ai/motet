"""
Motet - CLI Authentication Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Unit tests for CLI authentication helper (_auth.py).
    Tests JWT, service account, and header-based authentication, and the
    credential store keyed by API URL: two stacks side by side, logout of
    one, URL normalization, and the running command's --api-url. Header
    auth requires MOTET_TENANT_ID; without a token or a tenant the helper
    raises a ClickException instead of guessing a tenant.

Dependencies:
    - pytest: Testing framework
    - unittest.mock: Mocking utilities
    - pathlib: File path handling

Usage:
    pytest tests/unit/cli/test_auth.py -v

Notes:
    - clean_env clears the token, principal, tenant, project and API key
      variables for each test.
"""

import os
import json
import pytest
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory

import click

from motet_sdk.cli._auth import (
    clear_credentials,
    forget_service_account_token,
    get_api_headers,
    get_credentials_path,
    get_stored_token,
    jwt_expired,
    jwt_expiry,
    stack_key,
    store_credentials,
    stored_stacks,
)


@pytest.fixture
def temp_credentials_dir():
    """Create a temporary directory for credentials testing."""
    with TemporaryDirectory() as tmpdir:
        with patch('motet_sdk.cli._auth.get_credentials_path') as mock_path:
            mock_path.return_value = Path(tmpdir) / ".motet" / "credentials.json"
            yield tmpdir


@pytest.fixture
def clean_env():
    """Clean environment variables before and after test."""
    # Save original values
    original = {}
    for key in ['MOTET_JWT_TOKEN', 'MOTET_SERVICE_ACCOUNT_TOKEN',
                'MOTET_PRINCIPAL_ID', 'MOTET_TENANT_ID', 'MOTET_PROJECT_ID',
                'MOTET_API_KEY']:
        original[key] = os.environ.get(key)
        if key in os.environ:
            del os.environ[key]
    
    yield
    
    # Restore original values
    for key, value in original.items():
        if value is not None:
            os.environ[key] = value
        elif key in os.environ:
            del os.environ[key]


@pytest.mark.unit
def test_get_api_headers_jwt_token(clean_env):
    """Test that JWT token from environment is used."""
    os.environ['MOTET_JWT_TOKEN'] = 'test-jwt-token'
    
    headers = get_api_headers()
    
    assert headers['Authorization'] == 'Bearer test-jwt-token'
    assert 'X-Principal-Id' not in headers
    assert 'X-Tenant-Id' not in headers


@pytest.mark.unit
def test_get_api_headers_service_account_token(clean_env):
    """Test that service account token from environment is used."""
    os.environ['MOTET_SERVICE_ACCOUNT_TOKEN'] = 'sa_test_token'
    
    headers = get_api_headers()
    
    assert headers['Authorization'] == 'Bearer sa_test_token'
    assert 'X-Principal-Id' not in headers
    assert 'X-Tenant-Id' not in headers


@pytest.mark.unit
def test_get_api_headers_jwt_priority_over_service_account(clean_env):
    """Test that JWT token takes priority over service account token."""
    os.environ['MOTET_JWT_TOKEN'] = 'jwt-token'
    os.environ['MOTET_SERVICE_ACCOUNT_TOKEN'] = 'sa-token'
    
    headers = get_api_headers()
    
    assert headers['Authorization'] == 'Bearer jwt-token'
    assert 'sa-token' not in headers['Authorization']


LOCAL = "http://localhost:8000"
REMOTE = "https://dev-ovh.example.test"


def _write_stacks(creds_path: Path, stacks: dict) -> None:
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_text(json.dumps({"stacks": stacks}))
    creds_path.chmod(0o600)


@pytest.mark.unit
def test_get_api_headers_stored_credentials(temp_credentials_dir, clean_env):
    """The sign-in stored for the API URL is used when env vars are not set."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"jwt_token": "stored-jwt-token"}})

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        headers = get_api_headers(LOCAL)

    assert headers['Authorization'] == 'Bearer stored-jwt-token'


@pytest.mark.unit
def test_get_api_headers_stored_service_account(temp_credentials_dir, clean_env):
    """A stored service account token is used for its API URL."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"service_account_token": "stored-sa-token"}})

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        headers = get_api_headers(LOCAL)

    assert headers['Authorization'] == 'Bearer stored-sa-token'


@pytest.mark.unit
def test_get_api_headers_fallback_to_headers(temp_credentials_dir, clean_env):
    """Test fallback to header-based auth when no tokens are available."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        os.environ['MOTET_PRINCIPAL_ID'] = 'test-principal'
        os.environ['MOTET_TENANT_ID'] = 'test-tenant'

        headers = get_api_headers()

        assert headers['X-Principal-Id'] == 'test-principal'
        assert headers['X-Tenant-Id'] == 'test-tenant'
        assert 'Authorization' not in headers


@pytest.mark.unit
def test_get_api_headers_without_token_or_tenant_fails(temp_credentials_dir, clean_env):
    """No token and no MOTET_TENANT_ID: the helper refuses instead of guessing a tenant."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        with pytest.raises(click.ClickException, match="MOTET_TENANT_ID"):
            get_api_headers()


@pytest.mark.unit
def test_get_api_headers_project_id_only_when_set(temp_credentials_dir, clean_env):
    """X-Project-Id is sent only when MOTET_PROJECT_ID is set; the principal defaults to cli-user."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        os.environ['MOTET_TENANT_ID'] = 'acme'
        headers = get_api_headers()
        assert headers['X-Tenant-Id'] == 'acme'
        assert headers['X-Principal-Id'] == 'cli-user'
        assert 'X-Project-Id' not in headers

        os.environ['MOTET_PROJECT_ID'] = 'research'
        assert get_api_headers()['X-Project-Id'] == 'research'


@pytest.mark.unit
def test_get_api_headers_names_the_project_with_a_token(clean_env):
    """MOTET_PROJECT_ID selects the project for a JWT or service-account request too."""
    os.environ['MOTET_JWT_TOKEN'] = 'test-jwt-token'
    assert 'X-Project-Id' not in get_api_headers()
    os.environ['MOTET_PROJECT_ID'] = 'research'
    headers = get_api_headers()
    assert headers['Authorization'] == 'Bearer test-jwt-token' and headers['X-Project-Id'] == 'research'


@pytest.mark.unit
def test_get_api_headers_api_key(clean_env):
    """Test that API key is included in headers."""
    os.environ['MOTET_API_KEY'] = 'test-api-key'
    os.environ['MOTET_JWT_TOKEN'] = 'test-jwt-token'

    headers = get_api_headers()

    assert headers['X-API-Key'] == 'test-api-key'


@pytest.mark.unit
def test_store_credentials_jwt(temp_credentials_dir):
    """A JWT is stored under its API URL, in a 0600 file."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        key = store_credentials(jwt_token="test-jwt-token", api_url=LOCAL + "/")

    assert key == LOCAL
    assert creds_path.stat().st_mode & 0o777 == 0o600
    assert json.loads(creds_path.read_text()) == {"stacks": {LOCAL: {"jwt_token": "test-jwt-token"}}}


@pytest.mark.unit
def test_store_credentials_service_account_keeps_the_jwt(temp_credentials_dir):
    """Storing a service account token keeps that URL's JWT."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"jwt_token": "existing-jwt"}})

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        store_credentials(sa_token="new-sa-token", api_url=LOCAL)

    assert json.loads(creds_path.read_text())["stacks"][LOCAL] == {
        "jwt_token": "existing-jwt", "service_account_token": "new-sa-token"}


@pytest.mark.unit
def test_two_stacks_side_by_side(temp_credentials_dir, clean_env):
    """Signing in to one stack keeps the other; each URL gets its own token; logout clears one."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        store_credentials(jwt_token="local-jwt", api_url=LOCAL)
        store_credentials(jwt_token="remote-jwt", api_url="HTTPS://Dev-OVH.example.test:443/")

        assert stored_stacks() == [LOCAL, REMOTE]
        assert get_api_headers(LOCAL)["Authorization"] == "Bearer local-jwt"
        assert get_api_headers(REMOTE)["Authorization"] == "Bearer remote-jwt"
        assert get_stored_token("http://LOCALHOST:8000") == "local-jwt"

        assert clear_credentials(REMOTE) is True
        assert clear_credentials(REMOTE) is False
        assert get_stored_token(REMOTE) is None
        assert get_stored_token(LOCAL) == "local-jwt"


@pytest.mark.unit
def test_get_api_headers_uses_the_running_commands_api_url(temp_credentials_dir, clean_env):
    """Without an argument the URL is the click command's --api-url."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"jwt_token": "local-jwt"}, REMOTE: {"jwt_token": "remote-jwt"}})

    @click.command()
    @click.option("--api-url", default=LOCAL)
    def show(api_url: str) -> None:
        click.echo(get_api_headers()["Authorization"])

    from click.testing import CliRunner

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        assert CliRunner().invoke(show, []).output.strip() == "Bearer local-jwt"
        assert CliRunner().invoke(show, ["--api-url", REMOTE + "/"]).output.strip() == "Bearer remote-jwt"


@pytest.mark.unit
def test_a_single_token_file_holds_no_sign_in(temp_credentials_dir, clean_env):
    """A file without ``stacks`` is read as empty; the next store writes the layout."""
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_text(json.dumps({"jwt_token": "old-single-token"}))

    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        assert get_stored_token(LOCAL) is None
        with pytest.raises(click.ClickException, match=f"Not signed in to {LOCAL}"):
            get_api_headers(LOCAL)
        store_credentials(jwt_token="new", api_url=LOCAL)

    assert json.loads(creds_path.read_text()) == {"stacks": {LOCAL: {"jwt_token": "new"}}}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("HTTP://LocalHost:8000", "http://localhost:8000"),
        ("https://dev-ovh.example.test:443/", "https://dev-ovh.example.test"),
        ("http://motet.example.test:80", "http://motet.example.test"),
        ("https://motet.example.test:8443", "https://motet.example.test:8443"),
        ("https://motet.example.test/motet/?x=1#y", "https://motet.example.test/motet"),
        ("localhost:8000", "http://localhost:8000"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_stack_key_normalizes_scheme_host_and_port(raw, key):
    assert stack_key(raw) == key


@pytest.mark.unit
def test_forget_service_account_token_only_for_that_stack(temp_credentials_dir):
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"service_account_token": "sa"}, REMOTE: {"service_account_token": "sa"}})
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        assert forget_service_account_token("other", LOCAL) is False
        assert forget_service_account_token("sa", LOCAL) is True
        assert stored_stacks() == [REMOTE]


@pytest.mark.unit
def test_get_stored_token_prefers_jwt(temp_credentials_dir):
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    _write_stacks(creds_path, {LOCAL: {"jwt_token": "jwt-token", "service_account_token": "sa-token"}})
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        assert get_stored_token(LOCAL) == 'jwt-token'


@pytest.mark.unit
def test_get_stored_token_nonexistent_or_corrupted(temp_credentials_dir):
    creds_path = Path(temp_credentials_dir) / ".motet" / "credentials.json"
    with patch('motet_sdk.cli._auth.get_credentials_path', return_value=creds_path):
        assert get_stored_token(LOCAL) is None
        creds_path.parent.mkdir(parents=True, exist_ok=True)
        creds_path.write_text("invalid json{")
        assert get_stored_token(LOCAL) is None
        assert clear_credentials(LOCAL) is False


@pytest.mark.unit
def test_jwt_expiry_reads_exp_without_verifying():
    import base64
    import time as _time

    def tok(claims):
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"e30.{body}.sig"

    assert jwt_expired(tok({"exp": _time.time() - 5}))
    assert not jwt_expired(tok({"exp": _time.time() + 3600}))
    assert jwt_expiry("not-a-jwt") is None
    assert not jwt_expired("not-a-jwt")


@pytest.mark.unit
def test_get_credentials_path():
    """Test that credentials path is in home directory."""
    path = get_credentials_path()
    
    assert path.parent.name == ".motet"
    assert path.name == "credentials.json"
    assert str(path).startswith(str(Path.home()))

