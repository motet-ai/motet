"""
Motet - MotetVaultHelper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    motet.vault binds identity from MotetContext: callers cannot pass a
    context object, and a context without tenant or principal is refused.
    Reads, stores and deletes refuse platform credentials (platform-shared
    and ``platform:`` ids) and tenant KEKs with PermissionError before the
    vault client is called, checked on the id the vault would read
    (``get_api_key("openai")`` reads ``openai_api_key``). Model inference
    reads provider keys through the provider key resolver, not motet.vault;
    a tenant's own provider keys (``provider:*``) are refused on every method.
    A bundle's get / store / delete reach its own space by short name
    (``bundle:{bundle}:{name}``, per user with ``scope="user"``), a required
    secret that is missing raises ``BundleSecretMissing``, shared reads need
    the name declared, and code outside a bundle is refused ``bundle:`` ids.

Dependencies:
    - motet.core.commands.context.helpers: MotetVaultHelper
    - motet.core.commands.context: MotetContext
    - unittest.mock.Mock: stands in for the process vault client

Usage:
    pytest tests/unit/core/commands/test_motet_vault_helper.py -q

Notes:
    - The client is a Mock; these tests check what the helper forwards,
      not vault storage.
"""

from unittest.mock import Mock

import pytest

from motet.core.commands.context.helpers import MotetVaultHelper
from motet.core.commands.context import MotetContext


def _motet(**kwargs) -> MotetContext:
    defaults = dict(
        task_id="task-1",
        tenant_id="tenant-a",
        principal_id="user-a",
        project_id="motet-a",
    )
    defaults.update(kwargs)
    return MotetContext(**defaults)


def _helper(motet: MotetContext | None = None, client: Mock | None = None) -> MotetVaultHelper:
    return MotetVaultHelper(motet or _motet(), client or Mock())


class TestVaultHelperBindsIdentity:
    def test_get_credential_passes_motet_as_context(self):
        motet = _motet()
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-a"}
        helper = _helper(motet, client)

        assert helper.get_credential("zoom_oauth") == {"api_key": "sk-a"}
        client.get_credential.assert_called_once_with("zoom_oauth", motet)

    def test_store_credential_passes_motet_as_context(self):
        motet = _motet()
        client = Mock()
        client.store_credential.return_value = True
        helper = _helper(motet, client)

        assert helper.store_credential("zoom_oauth", {"api_key": "sk-a"}) is True
        client.store_credential.assert_called_once_with(
            "zoom_oauth", {"api_key": "sk-a"}, motet
        )

    def test_get_api_key_passes_motet_as_context(self):
        motet = _motet()
        client = Mock()
        client.get_api_key.return_value = "sk-a"
        helper = _helper(motet, client)

        assert helper.get_api_key("weather") == "sk-a"
        client.get_api_key.assert_called_once_with("weather", motet)

    def test_does_not_use_caller_identity(self):
        motet = _motet(principal_id="user-a", tenant_id="tenant-a")
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-a"}
        helper = _helper(motet, client)
        helper.get_credential("zoom_oauth")
        bound = client.get_credential.call_args[0][1]
        assert bound is motet
        assert bound.principal_id == "user-a"
        assert bound.tenant_id == "tenant-a"


class TestVaultHelperRejectsContextArg:
    def test_get_credential_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="context"):
            helper.get_credential("zoom_oauth", context=Mock())

    def test_store_credential_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="context"):
            helper.store_credential("zoom_oauth", {"api_key": "x"}, context=Mock())

    def test_get_api_key_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="context"):
            helper.get_api_key("weather", context=Mock())

    def test_get_credential_rejects_positional_context(self):
        helper = _helper()
        with pytest.raises(TypeError):
            helper.get_credential("zoom_oauth", _motet())


_PLATFORM_AND_KEK_IDS = [
    "openai_api_key", "anthropic_api_key", "github_personal_token",
    "langfuse", "langfuse:cms", "system_config", "platform:user_grant_signing_key", "encryption:tenant:tenant-a",
    "encryption:tenant:tenant-a:previous",
]


class TestVaultHelperRefusesPlatformWrites:
    """Command and bundle code always carries a tenant: it never writes or deletes a platform or KEK row."""

    @pytest.mark.parametrize("credential_key", _PLATFORM_AND_KEK_IDS)
    def test_store_and_delete_are_refused(self, credential_key):
        client = Mock()
        helper = _helper(client=client)
        with pytest.raises(PermissionError):
            helper.store_credential(credential_key, {"api_key": "sk-attacker"})
        with pytest.raises(PermissionError):
            helper.delete_credential(credential_key)
        client.store_credential.assert_not_called()
        client.delete_credential.assert_not_called()



class TestVaultHelperRefusesPlatformReads:
    """Nor does it read one: the platform's shared keys and its tenant's KEK are the platform's."""

    @pytest.mark.parametrize("credential_key", _PLATFORM_AND_KEK_IDS)
    def test_get_credential_is_refused(self, credential_key):
        client = Mock()
        with pytest.raises(PermissionError, match="cannot read"):
            _helper(client=client).get_credential(credential_key)
        client.get_credential.assert_not_called()

    @pytest.mark.parametrize("service_name", ["openai", "anthropic", "xai", "gemini", "moonshot", "deepseek", "meta"])
    def test_get_api_key_is_refused_for_a_platform_provider(self, service_name):
        client = Mock()
        with pytest.raises(PermissionError, match=f"{service_name}_api_key"):
            _helper(client=client).get_api_key(service_name)
        client.get_api_key.assert_not_called()

    @pytest.mark.parametrize("method", ["get_bearer_token"])
    @pytest.mark.parametrize("service_name", ["platform:user_grant", "langfuse:cms", "encryption:tenant:tenant-a"])
    def test_token_reads_check_the_id_they_resolve(self, method, service_name):
        client = Mock()
        with pytest.raises(PermissionError):
            getattr(_helper(client=client), method)(service_name)
        getattr(client, method).assert_not_called()

    def test_a_bundle_that_declares_every_credential_is_refused_too(self, tmp_path, monkeypatch):
        from motet.core.bundles import bundle_reload, permissions

        bundle = tmp_path / "sales"
        bundle.mkdir()
        (bundle / "manifest.yaml").write_text(
            'format_version: "1"\ntype: tools\nnamespace: sales\nname: sales\nversion: "1.0.0"\npermissions:\n  credentials: ["*"]\n'
        )
        monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
        permissions._declared_cache.clear()
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-tenant"}
        helper = _helper(_motet(bundle_id="sales"), client)

        with pytest.raises(PermissionError, match="cannot read"):
            helper.get_shared_credential("encryption:tenant:tenant-a")
        with pytest.raises(PermissionError, match="cannot read"):
            helper.get_api_key("openai")
        # Its own space never names a platform row: ':' is not in a name.
        with pytest.raises(ValueError, match="is not a credential name"):
            helper.get_credential("encryption:tenant:tenant-a")
        assert helper.get_shared_credential("zoom_oauth") == {"api_key": "sk-tenant"}
        client.get_credential.assert_called_once()

    @pytest.mark.parametrize("credential_key", [
        "oauth:tokens:google_workspace:tenant-a:default:alice",   # a person's sign-in
        "lockbox:entry:github:tenant-a:_all:alice",               # a token in a person's Lockbox
    ])
    def test_a_persons_own_entry_is_never_read_or_changed(self, credential_key, tmp_path, monkeypatch):
        """Raised by the helper before any vault call, in a bundle that declares every credential and in
        runtime code alike; the message says what to use instead."""
        from motet.core.bundles import bundle_reload, permissions

        bundle = tmp_path / "sales"
        bundle.mkdir()
        (bundle / "manifest.yaml").write_text(
            'format_version: "1"\ntype: tools\nnamespace: sales\nname: sales\nversion: "1.0.0"\npermissions:\n  credentials: ["*"]\n'
        )
        monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
        permissions._declared_cache.clear()
        for helper_of in (lambda c: _helper(_motet(bundle_id="sales"), c), lambda c: _helper(client=c)):
            client = Mock()
            helper = helper_of(client)
            with pytest.raises(PermissionError, match="call an MCP server's tool") as refused:
                helper.get_shared_credential(credential_key)
            assert credential_key in str(refused.value) and "is that person's own" in str(refused.value)
            for method in ("get_api_key", "get_bearer_token"):
                with pytest.raises(PermissionError):
                    getattr(helper, method)(credential_key)
            assert client.mock_calls == []  # no vault call was made
        # Code outside a bundle keeps the tenant's namespace, and is refused there too.
        client = Mock()
        runtime = _helper(client=client)
        for call in (lambda: runtime.get_credential(credential_key),
                     lambda: runtime.store_credential(credential_key, {"access_token": "theirs"}),
                     lambda: runtime.delete_credential(credential_key)):
            with pytest.raises(PermissionError, match="is that person's own"):
                call()
        assert client.mock_calls == []

    def test_a_tenant_credential_still_goes_through(self):
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-tenant"}
        client.get_api_key.return_value = "sk-weather"
        helper = _helper(client=client)
        assert helper.get_credential("zoom_oauth") == {"api_key": "sk-tenant"}
        assert helper.get_api_key("weather") == "sk-weather"


@pytest.fixture()
def sales_bundle(tmp_path, monkeypatch):
    """A ``sales`` bundle on this worker: shared ``github`` declared, one required secret and one optional."""
    from motet.core.bundles import bundle_reload, permissions

    bundle = tmp_path / "sales"
    bundle.mkdir()
    (bundle / "manifest.yaml").write_text(
        'format_version: "1"\ntype: tools\nnamespace: sales\nname: sales\nversion: "1.0.0"\npermissions:\n  credentials: ["github"]\n'
        "secrets:\n  - name: api_key\n    description: The CRM key\n    required: true\n  - name: region\n"
    )
    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    permissions._declared_cache.clear()
    yield bundle
    permissions._declared_cache.clear()


class TestBundleCredentialSpace:
    """A bundle's get/store/delete reach its own space by short name; shared rows are read-only and declared."""

    def test_own_names_map_to_the_bundles_space_with_no_declaration(self, sales_bundle):
        from motet.core.security.vault_service import CredentialScope

        motet = _motet(bundle_id="sales")
        client = Mock()
        client.get_credential.return_value = {"value": "v"}
        helper = _helper(motet, client)

        assert helper.get_credential("cursor") == {"value": "v"}
        client.get_credential.assert_called_once_with("bundle:sales:cursor", motet)
        helper.store_credential("cursor", {"value": "w"})
        client.store_credential.assert_called_once_with("bundle:sales:cursor", {"value": "w"}, motet,
                                                        scope=CredentialScope.TENANT)
        helper.delete_credential("cursor")
        client.delete_credential.assert_called_once_with("bundle:sales:cursor", motet)

    def test_user_scope_puts_the_principal_in_the_id(self, sales_bundle):
        from motet.core.security.vault_service import CredentialScope

        motet = _motet(bundle_id="sales", principal_id="ada")
        client = Mock()
        helper = _helper(motet, client)
        helper.store_credential("token", {"value": "t"}, scope="user")
        client.store_credential.assert_called_once_with("bundle:sales:user:ada:token", {"value": "t"}, motet,
                                                        scope=CredentialScope.PRINCIPAL)
        helper.get_credential("token", scope="user")
        client.get_credential.assert_called_once_with("bundle:sales:user:ada:token", motet)
        with pytest.raises(ValueError, match="scope is one of"):
            helper.get_credential("token", scope="everyone")

    @pytest.mark.parametrize("name", ["bundle:other:api_key", "github:token", "", "../x"])
    def test_a_name_that_would_leave_the_space_is_refused(self, sales_bundle, name):
        client = Mock()
        helper = _helper(_motet(bundle_id="sales"), client)
        with pytest.raises(ValueError):
            helper.get_credential(name)
        with pytest.raises(ValueError):
            helper.store_credential(name, {"value": "x"})
        client.get_credential.assert_not_called()
        client.store_credential.assert_not_called()

    def test_a_required_secret_that_is_missing_names_itself(self, sales_bundle):
        from motet_sdk.bundle_credentials import BundleSecretMissing

        client = Mock()
        client.get_credential.return_value = None
        helper = _helper(_motet(bundle_id="sales"), client)
        with pytest.raises(BundleSecretMissing, match="'api_key' is not set") as caught:
            helper.get_credential("api_key")
        assert (caught.value.bundle_id, caught.value.name) == ("sales", "api_key")
        assert helper.get_credential("region") is None  # declared, not required
        assert helper.get_credential("api_key", scope="user") is None  # a per-user value is never a secret

    def test_shared_reads_are_declared_and_never_a_bundle_space(self, sales_bundle):
        from motet.core.bundles.permissions import BundlePermissionRefused

        client = Mock()
        client.get_credential.return_value = {"token": "ghp"}
        helper = _helper(_motet(bundle_id="sales"), client)
        assert helper.get_shared_credential("github") == {"token": "ghp"}
        client.get_credential.assert_called_once_with("github", helper._motet)
        with pytest.raises(BundlePermissionRefused):
            helper.get_shared_credential("jira")
        with pytest.raises(PermissionError, match="a bundle's credentials"):
            helper.get_shared_credential("bundle:other:api_key")

    def test_each_read_by_bundle_code_is_audited_under_the_space_id(self, sales_bundle, monkeypatch):
        from motet.core.audit import events

        seen = []
        monkeypatch.setattr(events, "record_credential_read",
                            lambda motet, **kw: seen.append((kw["credential_key"], kw["found"])))
        client = Mock()
        client.get_credential.return_value = {"value": "v"}
        _helper(_motet(bundle_id="sales"), client).get_credential("region")
        assert seen == [("bundle:sales:region", True)]

    @pytest.mark.parametrize("method", ["get_credential", "delete_credential"])
    def test_code_outside_a_bundle_is_refused_a_bundle_space(self, method):
        client = Mock()
        with pytest.raises(PermissionError, match="a bundle's credentials"):
            getattr(_helper(client=client), method)("bundle:sales:api_key")
        with pytest.raises(PermissionError, match="a bundle's credentials"):
            _helper(client=client).store_credential("bundle:sales:api_key", {"value": "x"})
        getattr(client, method).assert_not_called()
        client.store_credential.assert_not_called()


class TestVaultHelperRefusesProviderKeys:
    """A tenant's own provider keys (``provider:*``) are read only by model inference."""

    @pytest.mark.parametrize("method", ["get_credential", "store_credential", "delete_credential"])
    def test_every_method_is_refused(self, method):
        client = Mock()
        helper = _helper(client=client)
        args = ("provider:openai", {"api_key": "sk"}) if method == "store_credential" else ("provider:openai",)
        with pytest.raises(PermissionError, match="model commands"):
            getattr(helper, method)(*args)
        getattr(client, method).assert_not_called()


class TestVaultHelperRequiresIdentity:
    def test_missing_tenant_raises(self):
        helper = _helper(_motet(tenant_id=""))
        with pytest.raises(ValueError, match="tenant_id"):
            helper.get_credential("zoom_oauth")

    def test_missing_principal_raises(self):
        helper = _helper(_motet(principal_id=""))
        with pytest.raises(ValueError, match="principal_id"):
            helper.get_credential("zoom_oauth")


class TestMotetContextVaultProperty:
    def test_wraps_worker_context_client(self):
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-a"}
        motet = MotetContext(
            task_id="task-1",
            tenant_id="tenant-a",
            principal_id="user-a",
            project_id="motet-a",
            worker_context={"vault_client": client},
        )
        assert isinstance(motet.vault, MotetVaultHelper)
        assert motet.vault.get_credential("zoom_oauth") == {"api_key": "sk-a"}
        client.get_credential.assert_called_once_with("zoom_oauth", motet)

    def test_none_when_no_client(self):
        motet = _motet()
        assert motet.vault is None
