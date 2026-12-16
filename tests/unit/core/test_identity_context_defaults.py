import pytest

from motet.core.types import Principal
from motet.interfaces.api.shared.identity import get_principal_context


def test_get_principal_context_requires_principal():
    with pytest.raises(ValueError, match="principal is required"):
        get_principal_context(None)


def test_get_principal_context_requires_tenant_on_principal():
    principal = Principal(id="u1", tenant_id=None, project_id="m1", roles=[], claims={})
    with pytest.raises(ValueError, match="tenant_id is required"):
        get_principal_context(principal)


def test_get_principal_context_rejects_empty_principal_id():
    principal = Principal(id="", tenant_id="t1", project_id="m1", roles=[], claims={})
    with pytest.raises(ValueError, match="principal.id is required"):
        get_principal_context(principal)
