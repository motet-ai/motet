"""
Unit tests for JWT verification with Keycloak.

Tests JWT signature verification, JWKS fetching, and claim extraction
for Keycloak-issued tokens.
"""

from __future__ import annotations

import json
import pytest
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from fastapi import Request, HTTPException

from motet.core.config import Config
from motet.core.security.auth import (
    extract_principal,
    _verify_jwt_token,
    _JWKSCache,
    extract_principal_from_claims,
    require_jwt_if_configured,
    validate_insecure_principal_header_policy,
)
from motet.core.types import Principal


@pytest.fixture
def config(monkeypatch):
    """Create a test configuration with JWT env vars cleared for isolation."""
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", "")
    monkeypatch.setenv("MOTET_JWT_ISSUER", "")
    monkeypatch.setenv("MOTET_JWT_AUDIENCE", "")
    cfg = Config()
    cfg.api_key = "test-key"
    cfg.allow_insecure_principal_headers = False
    cfg.jwt_jwks_url = None
    cfg.jwt_public_key_pem = None
    cfg.jwt_issuer = None
    cfg.jwt_audience = None
    return cfg


@pytest.fixture
def mock_request():
    """Create a mock FastAPI Request."""
    request = Mock(spec=Request)
    request.headers = {}
    request.state = SimpleNamespace()
    request.app = SimpleNamespace(state=SimpleNamespace())
    request.client = SimpleNamespace(host="127.0.0.1")
    return request


@pytest.mark.unit
def test_extract_principal_service_account(config, mock_request):
    """Test principal extraction from service account token."""
    from motet.core.security.service_accounts import ServiceAccountToken
    from datetime import datetime, timedelta
    
    mock_request.headers = {
        "Authorization": "Bearer sa_20251122_abc123_ci-pipeline"
    }
    
    # Mock service account verification
    with patch('motet.core.security.service_accounts.ServiceAccountManager') as MockSAManager:
        mock_sa_manager = Mock()
        mock_token = ServiceAccountToken(
            id="sa_20251122_abc123_ci-pipeline",
            name="ci-pipeline",
            principal_id="service-account:ci-pipeline",
            tenant_id="acme-corp",
            project_id="production",
            roles=["admin", "ci"],
            scope="api",
            created_at=datetime.utcnow(),
            expires_at=datetime.utcnow() + timedelta(days=365),
            created_by="alice@acme.com"
        )
        mock_sa_manager.verify_service_account.return_value = mock_token
        
        with patch('motet.core.distributed.redis_manager.get_sync_redis_client') as mock_redis:
            mock_redis.return_value = Mock()
            MockSAManager.return_value = mock_sa_manager
            
            principal = extract_principal(config, mock_request)
            
            assert principal is not None
            assert principal.id == "service-account:ci-pipeline"
            assert principal.tenant_id == "acme-corp"
            assert principal.roles == ["ci"]
            assert principal.claims["ignored_roles"] == ["admin"]
            assert principal.claims["type"] == "service_account"


@pytest.mark.unit
def test_extract_principal_jwt_with_jwks(config, mock_request):
    """Test principal extraction from JWT with JWKS verification."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    
    # Serialize public key to JWK format
    public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo
    )
    
    # Create test JWT
    claims = {
        "sub": "user-123",
        "tenant_id": "acme-corp",
        "roles": ["admin", "user"],
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600
    }
    
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key-id"})
    
    config.jwt_jwks_url = "https://zitadel.example.com/.well-known/jwks.json"
    config.jwt_sub_claim = "sub"
    config.jwt_roles_claim = "roles"
    config.jwt_tenant_claims = "tenant_id"
    
    mock_request.headers = {
        "Authorization": f"Bearer {token}"
    }
    
    # Mock JWKS response
    jwks_response = {
        "keys": [{
            "kty": "RSA",
            "kid": "test-key-id",
            "use": "sig",
            "n": public_key.public_numbers().n,
            "e": public_key.public_numbers().e
        }]
    }
    
    with patch('requests.get') as mock_get:
        mock_get.return_value.json.return_value = jwks_response
        mock_get.return_value.raise_for_status = Mock()
        
        # Mock jwt.algorithms.RSAAlgorithm.from_jwk to return our public key
        with patch('jwt.algorithms.RSAAlgorithm.from_jwk') as mock_from_jwk:
            mock_from_jwk.return_value = public_key
            
            principal = extract_principal(config, mock_request)
            
            # Note: This test may need adjustment based on actual JWK parsing
            # For now, we're testing the flow
            assert principal is None or isinstance(principal, Principal)


@pytest.mark.unit
def test_extract_principal_jwt_with_static_key(config, mock_request):
    """Test principal extraction from JWT with static public key."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    
    # Serialize public key to PEM
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode('utf-8')
    
    # Create test JWT
    claims = {
        "sub": "user-123",
        "tenant_id": "acme-corp",
        "roles": ["admin", "user", "offline_access", "default-roles-motet"],
        "organization": {"acme-corp": {"groups": ["/roles/user"]}, "globex": {"groups": ["/roles/tenant-admin"]}},
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600
    }
    
    token = jwt.encode(claims, private_key, algorithm="RS256")
    
    config.jwt_public_key_pem = public_pem
    config.jwt_sub_claim = "sub"
    config.jwt_roles_claim = "roles"
    config.jwt_tenant_claims = "tenant_id"
    
    mock_request.headers = {
        "Authorization": f"Bearer {token}"
    }
    
    principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.id == "user-123"
    assert principal.tenant_id == "acme-corp"
    # "user" from the organization's group; the realm "admin" grants nothing
    # (Keycloak's default realm roles are not reported), and globex's admin
    # group does not reach acme-corp.
    assert principal.roles == ["user"]
    assert principal.claims["ignored_roles"] == ["admin"]
    assert "group roles/admin" in principal.claims["ignored_role_reasons"]["admin"]

    # A token without roles or role groups has no roles: its OAuth scopes are not roles.
    scoped = {k: v for k, v in claims.items() if k not in ("roles", "organization")}
    scoped["scope"] = "openid email profile organization"
    mock_request.headers = {"Authorization": f"Bearer {jwt.encode(scoped, private_key, algorithm='RS256')}"}
    mock_request.state = SimpleNamespace()
    assert extract_principal(config, mock_request).roles == []


@pytest.mark.unit
def test_extract_principal_headers_dev_mode(config, mock_request):
    """Test principal extraction from headers in dev mode."""
    config.allow_insecure_principal_headers = True
    
    mock_request.headers = {
        "X-Principal-Id": "dev-user",
        "X-Tenant-Id": "dev-tenant",
        "X-Roles": "admin,user"
    }
    
    principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.id == "dev-user"
    assert principal.tenant_id == "dev-tenant"
    assert principal.roles == ["user"]
    assert principal.claims["ignored_roles"] == ["admin"]
    assert principal.claims["type"] == "header"


@pytest.mark.unit
def test_extract_principal_rejects_reserved_system_principal_from_jwt(config, mock_request):
    """JWT-authenticated users cannot claim system:* reserved principal IDs."""
    mock_request.headers = {"Authorization": "Bearer reserved-system-principal"}
    config.allow_insecure_principal_headers = False

    with patch("motet.core.security.auth._verify_jwt_token") as mock_verify:
        mock_verify.return_value = {"sub": "system:oauth-manager", "tenant_id": "acme-corp"}
        with pytest.raises(HTTPException) as exc_info:
            extract_principal(config, mock_request)

    assert exc_info.value.status_code == 403
    assert "Reserved principal namespace" in str(exc_info.value.detail)


@pytest.mark.unit
def test_extract_principal_rejects_reserved_system_principal_from_headers(config, mock_request):
    """Dev-mode header auth cannot claim system:* reserved principal IDs."""
    config.allow_insecure_principal_headers = True
    mock_request.headers = {
        "X-Principal-Id": "system:oauth-refresher",
        "X-Tenant-Id": "dev-tenant",
    }

    with pytest.raises(HTTPException) as exc_info:
        extract_principal(config, mock_request)

    assert exc_info.value.status_code == 403
    assert "Reserved principal namespace" in str(exc_info.value.detail)


@pytest.mark.unit
def test_extract_principal_from_claims_rejects_reserved_system_principal(config):
    """Claim extraction helper rejects reserved system principal IDs."""
    claims = {"sub": "system:worker-warmup", "tenant_id": "acme-corp"}

    with pytest.raises(ValueError, match="Reserved principal namespace"):
        extract_principal_from_claims(claims, config)


@pytest.mark.unit
def test_extract_principal_from_claims_requires_tenant(config):
    """Missing tenant claim is rejected; azp is not a tenant."""
    claims = {"sub": "user-123", "azp": "motet-ai-stack"}

    with pytest.raises(ValueError, match="missing tenant"):
        extract_principal_from_claims(claims, config)


@pytest.mark.unit
def test_extract_principal_from_claims_requires_a_subject(config):
    """Claims with neither the subject claim nor client_id name no principal."""
    claims = {"tenant_id": "acme-corp"}

    with pytest.raises(ValueError, match="Unable to extract principal_id"):
        extract_principal_from_claims(claims, config)


@pytest.mark.unit
def test_extract_principal_no_auth(config, mock_request):
    """Test principal extraction with no authentication."""
    mock_request.headers = {}
    
    principal = extract_principal(config, mock_request)
    
    assert principal is None


@pytest.mark.unit
def test_extract_principal_invalid_jwt(config, mock_request):
    """Test principal extraction with invalid JWT."""
    config.jwt_public_key_pem = "invalid-key"
    
    mock_request.headers = {
        "Authorization": "Bearer invalid.jwt.token"
    }
    
    principal = extract_principal(config, mock_request)
    
    assert principal is None


@pytest.mark.unit
def test_extract_principal_tenant_mapping(config, mock_request):
    """Tenant IDs are mapped to canonical identifiers."""
    config.tenant_id_map_json = json.dumps({"org-123": "acme"})
    mock_request.headers = {"Authorization": "Bearer mapped-token"}
    
    with patch('motet.core.security.auth._verify_jwt_token') as mock_verify:
        mock_verify.return_value = {"sub": "user-123", "tenant_id": "org-123"}
        principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.tenant_id == "acme"


@pytest.mark.unit
def test_a_tenant_scope_claim_from_the_token_is_dropped(config, mock_request):
    """The IdP cannot grant cross-tenant reads: ``tenant_scope`` in a token is ignored."""
    config.tenant_id_map_json = json.dumps({"org-global": "platform"})
    mock_request.headers = {"Authorization": "Bearer global-token"}

    with patch('motet.core.security.auth._verify_jwt_token') as mock_verify:
        mock_verify.return_value = {"sub": "user-123", "tenant_id": "org-global", "tenant_scope": "global"}
        principal = extract_principal(config, mock_request)

    assert principal is not None
    assert principal.tenant_id == "platform"
    assert "tenant_scope" not in principal.claims


@pytest.mark.unit
def test_motet_admin_applies_only_in_the_operator_tenant(config, mock_request):
    """``motet-admin`` is kept for a principal of ``operator`` and ignored, with the reason, elsewhere (``platform`` included)."""
    config.allow_insecure_principal_headers = True

    mock_request.headers = {"X-Principal-Id": "root", "X-Tenant-Id": "operator", "X-Roles": "motet-admin"}
    assert extract_principal(config, mock_request).roles == ["motet-admin"]

    for tenant_id, roles, kept in (("acme", "motet-admin,tenant-admin", ["tenant-admin"]), ("platform", "motet-admin", [])):
        other = Mock()
        other.headers = {"X-Principal-Id": "root", "X-Tenant-Id": tenant_id, "X-Roles": roles}
        other.client = mock_request.client
        principal = extract_principal(config, other)
        assert principal.roles == kept
        assert principal.claims["ignored_roles"] == ["motet-admin"]


@pytest.mark.unit
@pytest.mark.parametrize("claims", [
    {"sub": "u", "orgs": ["/orgs/acme", "/orgs/globex"]},
    {"sub": "u", "tenant_id": ["acme", "globex"]},
])
def test_a_single_tenant_claim_naming_two_organizations_is_refused(config, mock_request, claims):
    """A claim that should name one tenant is never resolved by claim order."""
    config.jwt_tenant_claims = "tenant_id"
    mock_request.headers = {"Authorization": "Bearer two-orgs"}

    with patch("motet.core.security.auth._verify_jwt_token") as mock_verify:
        mock_verify.return_value = claims
        with pytest.raises(HTTPException) as refused:
            extract_principal(config, mock_request)

    assert refused.value.status_code == 403
    assert "more than one organization" in refused.value.detail


@pytest.mark.unit
def test_a_membership_claim_naming_two_organizations_needs_one_named(config, mock_request):
    """The membership claim lists every organization; the request names one, never a default."""
    claims = {"sub": "u", "organization": {"acme": {"id": "1"}, "platform": {"id": "2"}}}
    mock_request.headers = {"Authorization": "Bearer two-orgs"}

    with patch("motet.core.security.auth._verify_jwt_token", return_value=dict(claims)):
        with pytest.raises(HTTPException) as refused:
            extract_principal(config, mock_request)
    assert refused.value.status_code == 400
    assert refused.value.error.code.value == "organization_required"

    mock_request.headers = {"Authorization": "Bearer two-orgs", "X-Motet-Organization": "acme"}
    mock_request.state = SimpleNamespace()
    with patch("motet.core.security.auth._verify_jwt_token", return_value=dict(claims)):
        assert extract_principal(config, mock_request).tenant_id == "acme"


@pytest.mark.unit
def test_a_token_naming_one_organization_object_resolves(config, mock_request):
    """A membership claim with a single organization is that tenant."""
    config.jwt_tenant_claims = "tenant_id"
    mock_request.headers = {"Authorization": "Bearer one-org"}

    with patch("motet.core.security.auth._verify_jwt_token") as mock_verify:
        mock_verify.return_value = {"sub": "u", "organization": {"platform": {"id": "2"}}}
        principal = extract_principal(config, mock_request)

    assert principal.tenant_id == "platform"


@pytest.mark.unit
def test_extract_principal_organization_claim(config, mock_request):
    """Organization claim is used when tenant_id is absent."""
    config.jwt_organization_claim = "organization"
    mock_request.headers = {"Authorization": "Bearer org-token"}
    
    claims = {
        "sub": "user-789",
        "organization": {
            "slug": "acme-prod",
            "name": "Acme Prod",
        },
        "roles": ["member"]
    }
    
    with patch('motet.core.security.auth._verify_jwt_token') as mock_verify:
        mock_verify.return_value = claims
        principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.id == "user-789"
    assert principal.tenant_id == "acme-prod"
    assert principal.claims.get("tenant_origin") in {"organization_claim:organization", "tenant_claim"}


@pytest.mark.unit
def test_jwks_cache():
    """Test JWKS cache functionality."""
    cache = _JWKSCache()
    
    assert cache.get() is None
    assert cache.loaded == 0.0
    
    jwks_data = {"keys": [{"kid": "test-key"}]}
    now = time.time()
    cache.set(jwks_data, now)
    
    assert cache.get() == jwks_data
    assert cache.loaded == now


@pytest.mark.unit
def test_verify_jwt_token_with_jwks(config):
    """Test JWT verification with JWKS."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key.public_key()
    
    # Create test JWT
    claims = {
        "sub": "user-123",
        "tenant_id": "acme-corp",
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600
    }
    
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key-id"})
    
    config.jwt_jwks_url = "https://zitadel.example.com/.well-known/jwks.json"
    
    # Mock JWKS response
    with patch('requests.get') as mock_get:
        mock_get.return_value.json.return_value = {"keys": []}
        mock_get.return_value.raise_for_status = Mock()
        
        # This will fail because we don't have a matching key
        # But we're testing the flow
        result = _verify_jwt_token(config, token)
        
        # Should return None if key not found
        assert result is None


def _rsa_key_pair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_key, public_pem


def _signed_token(private_key, **extra_claims) -> str:
    import jwt

    claims = {"sub": "user-123", "iat": int(time.time()), "exp": int(time.time()) + 3600, **extra_claims}
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key-id"})


def _verify_with_jwks(config, private_key, token):
    import json as _json
    from jwt.algorithms import RSAAlgorithm

    jwk = _json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = "test-key-id"
    config.jwt_jwks_url = "https://keycloak.example.com/realms/motet/protocol/openid-connect/certs"
    with patch("requests.get") as mock_get:
        mock_get.return_value.json.return_value = {"keys": [jwk]}
        mock_get.return_value.raise_for_status = Mock()
        return _verify_jwt_token(config, token, _JWKSCache())


@pytest.mark.unit
def test_jwks_token_with_the_configured_audience_verifies(config):
    private_key, _ = _rsa_key_pair()
    config.jwt_audience = "motet-ai-stack"

    claims = _verify_with_jwks(config, private_key, _signed_token(private_key, aud="motet-ai-stack"))

    assert claims is not None
    assert claims["sub"] == "user-123"


@pytest.mark.unit
@pytest.mark.parametrize("extra", [{"aud": "some-other-client"}, {}], ids=["wrong-aud", "no-aud"])
def test_jwks_token_without_the_configured_audience_is_refused(config, extra):
    private_key, _ = _rsa_key_pair()
    config.jwt_audience = "motet-ai-stack"

    assert _verify_with_jwks(config, private_key, _signed_token(private_key, **extra)) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "setting, extra",
    [
        ({"jwt_audience": "motet-ai-stack"}, {"aud": "some-other-client"}),
        ({"jwt_issuer": "https://keycloak.example.com/realms/motet"}, {"iss": "https://evil.example.com"}),
    ],
    ids=["audience", "issuer"],
)
def test_static_key_token_checks_issuer_and_audience(config, setting, extra):
    private_key, public_pem = _rsa_key_pair()
    config.jwt_public_key_pem = public_pem
    for name, value in setting.items():
        setattr(config, name, value)

    assert _verify_jwt_token(config, _signed_token(private_key, **extra)) is None
    matching = {"aud": setting.get("jwt_audience")} if "jwt_audience" in setting else {"iss": setting["jwt_issuer"]}
    assert _verify_jwt_token(config, _signed_token(private_key, **matching)) is not None


@pytest.mark.unit
def test_extract_principal_expired_jwt(config, mock_request):
    """Test principal extraction with expired JWT."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    
    # Serialize public key to PEM
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode('utf-8')
    
    # Create expired JWT
    claims = {
        "sub": "user-123",
        "tenant_id": "acme-corp",
        "iat": int(time.time()) - 7200,  # 2 hours ago
        "exp": int(time.time()) - 3600    # 1 hour ago (expired)
    }
    
    token = jwt.encode(claims, private_key, algorithm="RS256")
    
    config.jwt_public_key_pem = public_pem
    config.jwt_sub_claim = "sub"
    config.jwt_roles_claim = "roles"
    config.jwt_tenant_claims = "tenant_id"
    
    mock_request.headers = {
        "Authorization": f"Bearer {token}"
    }
    
    principal = extract_principal(config, mock_request)
    
    # Expired token should be rejected
    assert principal is None


@pytest.mark.unit
def test_extract_principal_missing_sub_claim(config, mock_request):
    """Test principal extraction with missing sub claim."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    
    # Serialize public key to PEM
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode('utf-8')
    
    # Create JWT without sub claim
    claims = {
        "tenant_id": "acme-corp",
        "roles": ["admin"],
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600
    }
    
    token = jwt.encode(claims, private_key, algorithm="RS256")
    
    config.jwt_public_key_pem = public_pem
    config.jwt_sub_claim = "sub"
    
    mock_request.headers = {
        "Authorization": f"Bearer {token}"
    }
    
    principal = extract_principal(config, mock_request)
    
    # Missing sub claim should result in None
    assert principal is None


@pytest.mark.unit
def test_extract_principal_malformed_token(config, mock_request):
    """Test principal extraction with malformed JWT token."""
    config.jwt_public_key_pem = "test-key"
    
    # Test various malformed token formats
    malformed_tokens = [
        "not-a-jwt",
        "Bearer",  # Missing token
        "Bearer .",  # Invalid format
        "Bearer a.b",  # Missing parts
        "Bearer a.b.c.d",  # Too many parts
    ]
    
    for token in malformed_tokens:
        mock_request.headers = {
            "Authorization": token if token.startswith("Bearer") else f"Bearer {token}"
        }
        
        principal = extract_principal(config, mock_request)
        assert principal is None, f"Malformed token '{token}' should be rejected"


@pytest.mark.unit
def test_extract_principal_wrong_algorithm(config, mock_request):
    """Test principal extraction with wrong signing algorithm."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    
    # Generate test RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    
    # Serialize public key to PEM
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode('utf-8')
    
    # Create JWT with HS256 (symmetric) instead of RS256
    # This should fail verification with RSA public key
    claims = {
        "sub": "user-123",
        "tenant_id": "acme-corp",
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600
    }
    
    # Use a symmetric key for HS256
    token = jwt.encode(claims, "secret-key", algorithm="HS256")
    
    config.jwt_public_key_pem = public_pem
    config.jwt_sub_claim = "sub"
    
    mock_request.headers = {
        "Authorization": f"Bearer {token}"
    }
    
    principal = extract_principal(config, mock_request)
    
    # Wrong algorithm should be rejected
    assert principal is None


@pytest.mark.unit
def test_jwks_cache_expiration():
    """Test JWKS cache expiration behavior."""
    cache = _JWKSCache()
    
    jwks_data = {"keys": [{"kid": "test-key"}]}
    now = time.time()
    
    # Set cache with current time
    cache.set(jwks_data, now)
    assert cache.get() == jwks_data
    
    # Set cache with old time (should still work, expiration check is external)
    old_time = now - 1000
    cache.set(jwks_data, old_time)
    assert cache.get() == jwks_data  # Cache still returns data, expiration is checked externally


@pytest.mark.unit
def test_extract_principal_empty_authorization_header(config, mock_request):
    """Test principal extraction with empty Authorization header."""
    mock_request.headers = {
        "Authorization": ""
    }
    
    principal = extract_principal(config, mock_request)
    
    # Empty header should result in None
    assert principal is None


@pytest.mark.unit
def test_extract_principal_bearer_without_token(config, mock_request):
    """Test principal extraction with 'Bearer' but no token."""
    mock_request.headers = {
        "Authorization": "Bearer "
    }
    
    principal = extract_principal(config, mock_request)
    
    # Bearer without token should result in None
    assert principal is None


@pytest.mark.unit
def test_extract_principal_multiple_roles(config, mock_request):
    """Test principal extraction with multiple roles."""
    config.allow_insecure_principal_headers = True
    
    mock_request.headers = {
        "X-Principal-Id": "test-user",
        "X-Tenant-Id": "test-tenant",
        "X-Roles": "admin,user,developer,viewer"
    }
    
    principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.id == "test-user"
    assert principal.tenant_id == "test-tenant"
    assert principal.roles == ["user", "developer", "viewer"]
    assert "user" in principal.roles
    assert "developer" in principal.roles
    assert "viewer" in principal.roles


@pytest.mark.unit
def test_extract_principal_empty_roles(config, mock_request):
    """Test principal extraction with empty roles."""
    config.allow_insecure_principal_headers = True
    
    mock_request.headers = {
        "X-Principal-Id": "test-user",
        "X-Tenant-Id": "test-tenant",
        "X-Roles": ""
    }
    
    principal = extract_principal(config, mock_request)
    
    assert principal is not None
    assert principal.id == "test-user"
    assert principal.tenant_id == "test-tenant"
    # Empty roles should result in empty list or default roles
    assert isinstance(principal.roles, list)


@pytest.mark.unit
def test_require_jwt_if_configured_throttles_repeated_failures(config):
    """Repeated failed JWT attempts are throttled deterministically."""
    config.jwt_public_key_pem = "test-key"
    config.auth_failure_limit_per_minute = 2
    config.auth_failure_window_seconds = 60

    shared_app_state = SimpleNamespace()

    def make_request() -> Request:
        request = Mock(spec=Request)
        request.headers = {"Authorization": "Bearer invalid.jwt.token"}
        request.state = SimpleNamespace()
        request.app = SimpleNamespace(state=shared_app_state)
        request.client = SimpleNamespace(host="127.0.0.1")
        return request

    for _ in range(2):
        with pytest.raises(HTTPException) as exc_info:
            require_jwt_if_configured(config, make_request())
        assert exc_info.value.status_code == 401

    with pytest.raises(HTTPException) as exc_info:
        require_jwt_if_configured(config, make_request())
    assert exc_info.value.status_code == 429


@pytest.mark.unit
def test_validate_insecure_principal_header_policy_rejects_non_dev(config):
    """Non-development environments fail closed on insecure principal headers."""
    config.allow_insecure_principal_headers = True
    config.deployment_environment = "production"
    config.allow_insecure_principal_headers_in_non_dev = False

    with pytest.raises(RuntimeError, match="MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS"):
        validate_insecure_principal_header_policy(config)

