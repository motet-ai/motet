"""
Unit tests for MotetVaultHelper (ADR-0149).

Identity is MotetContext. Callers cannot pass a context object.
"""

from unittest.mock import Mock

import pytest

from motet.core.commands.context.helpers import MotetVaultHelper
from motet.core.commands.motet_context import MotetContext


def _motet(**kwargs) -> MotetContext:
    defaults = dict(
        task_id="task-1",
        tenant_id="tenant-a",
        principal_id="user-a",
        motet_id="motet-a",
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

        assert helper.get_credential("openai_api_key") == {"api_key": "sk-a"}
        client.get_credential.assert_called_once_with("openai_api_key", motet)

    def test_store_credential_passes_motet_as_context(self):
        motet = _motet()
        client = Mock()
        client.store_credential.return_value = True
        helper = _helper(motet, client)

        assert helper.store_credential("openai_api_key", {"api_key": "sk-a"}) is True
        client.store_credential.assert_called_once_with(
            "openai_api_key", {"api_key": "sk-a"}, motet
        )

    def test_get_api_key_passes_motet_as_context(self):
        motet = _motet()
        client = Mock()
        client.get_api_key.return_value = "sk-a"
        helper = _helper(motet, client)

        assert helper.get_api_key("openai") == "sk-a"
        client.get_api_key.assert_called_once_with("openai", motet)

    def test_does_not_use_caller_identity(self):
        motet = _motet(principal_id="user-a", tenant_id="tenant-a")
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-a"}
        helper = _helper(motet, client)
        helper.get_credential("openai_api_key")
        bound = client.get_credential.call_args[0][1]
        assert bound is motet
        assert bound.principal_id == "user-a"
        assert bound.tenant_id == "tenant-a"


class TestVaultHelperRejectsContextArg:
    def test_get_credential_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="does not take context"):
            helper.get_credential("openai_api_key", context=Mock())

    def test_store_credential_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="does not take context"):
            helper.store_credential("openai_api_key", {"api_key": "x"}, context=Mock())

    def test_get_api_key_rejects_context_kwarg(self):
        helper = _helper()
        with pytest.raises(TypeError, match="does not take context"):
            helper.get_api_key("openai", context=Mock())

    def test_get_credential_rejects_positional_context(self):
        helper = _helper()
        with pytest.raises(TypeError):
            helper.get_credential("openai_api_key", _motet())


class TestVaultHelperRequiresIdentity:
    def test_missing_tenant_raises(self):
        helper = _helper(_motet(tenant_id=""))
        with pytest.raises(ValueError, match="tenant_id"):
            helper.get_credential("openai_api_key")

    def test_missing_principal_raises(self):
        helper = _helper(_motet(principal_id=""))
        with pytest.raises(ValueError, match="principal_id"):
            helper.get_credential("openai_api_key")


class TestMotetContextVaultProperty:
    def test_wraps_worker_context_client(self):
        client = Mock()
        client.get_credential.return_value = {"api_key": "sk-a"}
        motet = MotetContext(
            task_id="task-1",
            tenant_id="tenant-a",
            principal_id="user-a",
            motet_id="motet-a",
            worker_context={"vault_client": client},
        )
        assert isinstance(motet.vault, MotetVaultHelper)
        assert motet.vault.get_credential("openai_api_key") == {"api_key": "sk-a"}
        client.get_credential.assert_called_once_with("openai_api_key", motet)

    def test_none_when_no_client(self):
        motet = _motet()
        assert motet.vault is None
