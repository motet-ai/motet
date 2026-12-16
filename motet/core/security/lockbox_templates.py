"""
Motet - Lockbox templates: the services a person can make an entry for

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    A known service has a template: its id (the entry's id), its title, the
    kinds of entry it accepts (a pasted token, a sign-in), the help text
    for making a token, the one request that checks a token and names the
    account it belongs to, how the provider reports the token's expiry,
    how a person signs in to it (``sign_in``), and its **proxy part**:
    where its entries may be used from a workspace (``proxy``).
    Templates are platform configuration, ``config/lockbox_templates.yaml``.
    A check's address and a proxy part's hosts come only from a template,
    never from a person or an organization, so a token is only ever sent
    to the service it is for.

    A service a person signs in to (``kinds`` has ``sign_in``) carries
    its sign-in: the provider's name, where the authorization, the token
    exchange, the revocation and the token check go, the scopes a
    sign-in asks for (which are also the most a reconnect may ask for),
    and the extra query parameters the provider's authorization takes
    (``params``). The addresses come only from a template and are https.
    A sign-in through an app the platform registers (a GitHub App) names
    its ``app`` (``TemplateApp``): what a sign-in reaches, where a person
    installs the app (``{slug}`` is the app's slug from the platform's
    client) and where the installations its token can use are listed. A
    service may take both kinds (``github``).
    An MCP server that uses the sign-in names the entry and defines none
    of this itself.

    A proxy part (``motet_sdk.entry_rules.ProxyPart``) names the hosts
    the service needs, the header each credentialed host takes,
    placeholder variables a command-line program has to see, and what
    the ``read`` access level admits. A workspace's egress proxy adds an
    entry's credential by it. ``proxy`` is written in the form
    ``ProxyPart.from_dict`` reads, without ``entry`` (the template's id).

    This module loads and validates the file and reads a provider's expiry
    value into the form every token row keeps (ISO, UTC, no offset). It is
    the platform's side of a service's definition: everything that asks
    about a service asks ``lockbox_services.service_definition``, which
    answers the platform's template first, else the organization's own
    definition. A platform template's id never starts with
    ``ORGANIZATION_PREFIX`` (``org_``), the organization's own id space;
    the loader refuses one that does.

Dependencies:
    - pydantic: the template models, validated when the file is loaded
    - yaml: the file's format
    - motet_sdk.entry_rules: ``ProxyPart``, the form of a proxy part and its validation

Usage:
    from motet.core.security.lockbox_templates import get_template, parse_expiry

    template = get_template("github")          # None for a service with no template
    template.accepts("token")                  # True
    template.check.url                         # "https://api.github.com/user"
    template.proxy.rule_for("api.github.com").header_value("ghp_...")   # "token ghp_..."
    get_template("google_workspace").sign_in.auth_url   # "https://accounts.google.com/o/oauth2/v2/auth"
    template.sign_in.app.install_link("motet")  # "https://github.com/apps/motet/installations/new"
    parse_expiry("2026-12-01 00:00:00 UTC")    # "2026-12-01T00:00:00"

Notes:
    - The file is ``MOTET_LOCKBOX_TEMPLATES`` when set, else
      ``/app/config/lockbox_templates.yaml`` (every image copies ``config/``
      there), else ``config/lockbox_templates.yaml`` of this checkout.
    - A rule's ``on`` key reads the same quoted or not, though YAML takes
      the bare word for ``true``.
    - A file that is missing answers no templates. A file that does not
      validate raises: a template that is wrong is never half used.
    - A check's URL must be ``https``; a template with any other scheme is
      refused when the file is loaded.
    - A template that takes a sign-in and has no ``sign_in`` block, one
      that has the block and does not take a sign-in, and a sign-in
      address that is not ``https`` are refused the same way. An
      organization's definition made from a remote MCP server's sign-in is
      validated with ``REMOTE_SIGN_IN_CONTEXT``: its addresses are held to
      the endpoint rule (``security.endpoint_urls``, without resolving),
      which takes ``http`` only on a stack that allows private addresses
      (``MOTET_MCP_REMOTE_ALLOW_PRIVATE``, local only).
    - An ``app`` whose ``install_url`` holds a placeholder other than
      ``{slug}`` or is not https, and an ``app`` on a template with no
      check (whose header its installations request uses), are refused the
      same way. ``install_link`` answers "" for a slug that is not letters,
      digits and dashes.
    - A ``proxy`` that names an entry of its own, a key the form does not
      have, or a placeholder that does not start with the placeholder
      prefix is refused the same way.
    - A template whose id starts with ``ORGANIZATION_PREFIX`` is refused
      the same way, and so is one whose sign-in names a client
      (``client_id``, ``client_auth``): only an organization's own sign-in
      carries its client's id, and the platform's client is its vault row. A template's id is the platform's, so an
      organization's own server may not take it
      (``bundles.deploy.tenant_server_id_refusal``).
    - Only ``lockbox_services`` reads templates directly;
      ``tests/unit/core/security/test_lockbox_services.py`` holds every
      other module to the reader.
    - Templates are read once per process; ``reload_templates`` reads the
      file again.
    - ``parse_expiry`` answers None for a value it cannot read; the caller
      records no expiry and logs it.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

import structlog
import yaml
from motet_sdk.entry_rules import ProxyPart
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

logger = structlog.get_logger(__name__)

KIND_SIGN_IN = "sign_in"
KIND_TOKEN = "token"
KINDS = (KIND_SIGN_IN, KIND_TOKEN)

#: Every id an organization makes for its own service starts with this; no platform template may use it.
ORGANIZATION_PREFIX = "org_"

TEMPLATES_ENV = "MOTET_LOCKBOX_TEMPLATES"
_IMAGE_PATH = Path("/app/config/lockbox_templates.yaml")
_CHECKOUT_PATH = Path(__file__).resolve().parents[3] / "config" / "lockbox_templates.yaml"

#: The longest a check request may take, whatever a template asks for.
MAX_CHECK_TIMEOUT_SECONDS = 15.0


class TemplateCheck(BaseModel):
    """The one request that says whose token it is."""

    method: str = Field(default="GET", description="The request's HTTP method")
    url: str = Field(..., description="The address the token is sent to; https only")
    auth_header: str = Field(default="Authorization", description="The header the token is sent in")
    auth_scheme: str = Field(default="Bearer", description="The word before the token; empty for the bare token")
    headers: Dict[str, str] = Field(default_factory=dict, description="Other headers the request sends")
    account_field: str = Field(default="", description="The field of the JSON answer that names the account")
    timeout_seconds: float = Field(default=5.0, gt=0, description="How long the one request may take")

    @field_validator("url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        return _https(value, "a check's url")

    @field_validator("method")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @property
    def timeout(self) -> float:
        """The request's timeout, never longer than ``MAX_CHECK_TIMEOUT_SECONDS``."""
        return min(self.timeout_seconds, MAX_CHECK_TIMEOUT_SECONDS)


class TemplateExpiry(BaseModel):
    """How the provider reports when a token expires."""

    header: str = Field(default="", description="A response header of the check request that carries the expiry")


def _https(value: str, what: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"{what} must be an https address")
    return value


#: The validation context key of a definition made from a remote MCP server's sign-in (``lockbox_services``).
REMOTE_SIGN_IN_CONTEXT = "remote_sign_in"


def _sign_in_address(value: str, info: ValidationInfo) -> str:
    """A sign-in's address: https, or for a remote MCP server's sign-in whatever the endpoint rule takes."""
    if not (info.context or {}).get(REMOTE_SIGN_IN_CONTEXT):
        return _https(value, "a sign-in's address")
    from motet.core.mcp.remote_bridge import allow_private
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    refusal = endpoint_url_refusal(value, allow_private=allow_private(), resolve=False)
    if refusal:
        raise ValueError(f"a sign-in's address is refused: {refusal}")
    return value


#: The most scopes one sign-in asks for.
MAX_SIGN_IN_SCOPES = 64


class TemplateSignIn(BaseModel):
    """How a person signs in to the service: where each step goes and what the sign-in asks for."""

    provider: str = Field(default="", description="The provider's name, as the screens and the sign-in page say it")
    auth_url: str = Field(..., description="Where the person is sent to authorize; https only")
    token_url: str = Field(..., description="Where a code or a refresh token is exchanged; https only")
    revoke_url: str = Field(default="", description="Where a token is revoked when the entry is removed; https only")
    tokeninfo_url: str = Field(default="", description="Where an access token is checked; https only")
    scopes: List[str] = Field(default_factory=list, description="What a sign-in asks for, and the most a reconnect "
                              "may ask for")
    params: Dict[str, str] = Field(default_factory=dict, description="Extra query parameters the provider's "
                                   "authorization takes")
    app: Optional["TemplateApp"] = Field(default=None, description="For a sign-in through an app the platform "
                                         "registers: where the app is installed, which is all a sign-in reaches")
    client_id: str = Field(default="", description="An organization's own sign-in: the id of the organization's "
                           "OAuth client (its secret is an organization entry). Empty for the platform's, whose "
                           "client is the platform's vault row")
    client_auth: str = Field(default="", description="An organization's own sign-in: how its client authenticates "
                             "at the token address, client_secret_basic or client_secret_post")

    @field_validator("auth_url", "token_url")
    @classmethod
    def _required_https(cls, value: str, info: ValidationInfo) -> str:
        return _sign_in_address(value, info)

    @field_validator("revoke_url", "tokeninfo_url")
    @classmethod
    def _optional_https(cls, value: str, info: ValidationInfo) -> str:
        return _sign_in_address(value, info) if value else value

    @field_validator("scopes")
    @classmethod
    def _bounded_scopes(cls, value: List[str]) -> List[str]:
        if len(value) > MAX_SIGN_IN_SCOPES or any(not str(scope).strip() for scope in value):
            raise ValueError(f"a sign-in names at most {MAX_SIGN_IN_SCOPES} scopes, none of them empty")
        return [str(scope).strip() for scope in value]


#: The one placeholder an app's ``install_url`` may hold: the app's slug, from the platform's client.
APP_SLUG_PLACEHOLDER = "{slug}"


class TemplateApp(BaseModel):
    """A sign-in through an app the platform registers (a GitHub App). Its token reaches only the accounts and
    organizations the app is installed on, so the screens say where that is and how to install it elsewhere."""

    reach: str = Field(..., description="What the screens say a sign-in reaches, and why")
    install_url: str = Field(..., description="Where a person installs the app on an account or an organization; "
                             "https only. '{slug}' is the app's slug from the platform's client")
    installations_url: str = Field(..., description="Asked with the sign-in's token, as the template's check sends "
                                   "it, for the installations it can use; https only")
    list_field: str = Field(default="installations", description="The field of the JSON answer that lists them")
    account_field: str = Field(default="account.login", description="Each installation's account name, as a "
                               "dotted path")
    selection_field: str = Field(default="", description="Each installation's repository selection (all or "
                                 "selected), as a dotted path; empty when the provider has none")

    @field_validator("install_url")
    @classmethod
    def _install_url(cls, value: str) -> str:
        rest = value.replace(APP_SLUG_PLACEHOLDER, "slug")
        if "{" in rest or "}" in rest:
            raise ValueError(f"an app's install_url holds no placeholder but {APP_SLUG_PLACEHOLDER}")
        _https(rest, "an app's install_url")
        return value

    @field_validator("installations_url")
    @classmethod
    def _installations_url(cls, value: str) -> str:
        return _https(value, "an app's installations_url")

    def install_link(self, slug: str) -> str:
        """The install address for the app ``slug`` names; "" when the platform names no slug."""
        slug = (slug or "").strip()
        if APP_SLUG_PLACEHOLDER in self.install_url and (not slug or not slug.replace("-", "").isalnum()):
            return ""
        return self.install_url.replace(APP_SLUG_PLACEHOLDER, slug)


TemplateSignIn.model_rebuild()


#: What a template's ``proxy`` may hold: ``ProxyPart.from_dict``'s form without ``entry``.
_PROXY_KEYS = frozenset({"reaches", "hosts", "rules", "env", "levels"})


def read_proxy(entry: str, raw: Any) -> ProxyPart:
    """A template's ``proxy`` block as the proxy part of ``entry``; ``ValueError`` with the cause otherwise.

    The form is ``ProxyPart.from_dict``'s without ``entry``.
    """
    if not isinstance(raw, Mapping):
        raise ValueError(f"the proxy of {entry} is a mapping")
    if set(raw) - _PROXY_KEYS:
        unknown = ", ".join(sorted(str(key) for key in set(raw) - _PROXY_KEYS))
        raise ValueError(f"the proxy of {entry} has {unknown}, which a proxy part does not have (its entry is the "
                         "template's id)")
    return ProxyPart.from_dict({**raw, "entry": entry, "rules": [_yaml_rule(rule) for rule in raw.get("rules") or ()]})


def _yaml_rule(rule: Any) -> Any:
    """A rule as the file wrote it: YAML reads an unquoted ``on`` key as ``true``, and a rule's ``on`` is never lost."""
    if not isinstance(rule, Mapping) or True not in rule:
        return rule
    return {("on" if key is True else key): value for key, value in rule.items()}


class LockboxTemplate(BaseModel):
    """One known service: what its entry is called, what it accepts, how its token is checked and where its
    entries may be used from a workspace."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str = Field(..., description="The entry's id")
    title: str = Field(..., description="What the screens call the service")
    description: str = Field(default="", description="One line on what the service is for, shown in the Lockbox")
    kinds: List[str] = Field(default_factory=lambda: [KIND_TOKEN], description="The kinds of entry it accepts")
    help: str = Field(default="", description="How to make a token, shown beside the token field")
    check: Optional[TemplateCheck] = Field(default=None, description="The request that checks a token")
    expiry: TemplateExpiry = Field(default_factory=TemplateExpiry, description="How the provider reports expiry")
    sign_in: Optional[TemplateSignIn] = Field(default=None, description="How a person signs in to the service; "
                                              "present exactly when the service takes a sign-in")
    proxy: Optional[ProxyPart] = Field(default=None, description="Where the service's entries may be used from a "
                                       "workspace: its hosts, header rules, placeholders and what read admits")

    @model_validator(mode="before")
    @classmethod
    def _proxy_part(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and data.get("proxy") is not None and not isinstance(data["proxy"], ProxyPart):
            return {**data, "proxy": read_proxy(str(data.get("id") or ""), data["proxy"])}
        return data

    @field_validator("kinds")
    @classmethod
    def _known_kinds(cls, value: List[str]) -> List[str]:
        unknown = [kind for kind in value if kind not in KINDS]
        if unknown or not value:
            raise ValueError(f"kinds must be some of {', '.join(KINDS)}")
        return value

    @model_validator(mode="after")
    def _sign_in_matches_kinds(self) -> "LockboxTemplate":
        if (KIND_SIGN_IN in self.kinds) != (self.sign_in is not None):
            raise ValueError(f"the template {self.id} takes a sign-in exactly when it has a sign_in block")
        if self.sign_in is not None and self.sign_in.app is not None and self.check is None:
            raise ValueError(f"the template {self.id} names an app, whose installations are asked as its check asks")
        return self

    def accepts(self, kind: str) -> bool:
        """Whether an entry of ``kind`` can be made for this service."""
        return kind in self.kinds


_templates: Optional[Dict[str, LockboxTemplate]] = None


def templates_path() -> Optional[Path]:
    """The templates file this process reads, or None when there is none."""
    named = os.environ.get(TEMPLATES_ENV, "").strip()
    if named:
        return Path(named)
    for candidate in (_IMAGE_PATH, _CHECKOUT_PATH):
        if candidate.is_file():
            return candidate
    return None


def load_templates(path: Optional[Path] = None) -> Dict[str, LockboxTemplate]:
    """Read and validate a templates file: each template by its id. A missing file answers ``{}``."""
    source = path if path is not None else templates_path()
    if source is None or not source.is_file():
        logger.warning("lockbox_templates_file_missing", path=str(source) if source else None)
        return {}
    raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    blocks = raw.get("templates") if isinstance(raw, dict) else None
    if not isinstance(blocks, dict):
        raise ValueError(f"{source}: expected a 'templates' mapping")
    found: Dict[str, LockboxTemplate] = {}
    for template_id, block in blocks.items():
        if not isinstance(block, dict):
            raise ValueError(f"{source}: template {template_id!r} is not a mapping")
        if str(template_id).startswith(ORGANIZATION_PREFIX):
            raise ValueError(f"{source}: template {template_id!r} starts with {ORGANIZATION_PREFIX!r}, which only an "
                             "organization's own services use")
        template = LockboxTemplate(id=str(template_id), **block)
        if template.sign_in is not None and (template.sign_in.client_id or template.sign_in.client_auth):
            raise ValueError(f"{source}: template {template_id!r} names a client; the platform's client is its vault "
                             "row, never the file")
        found[str(template_id)] = template
    return found


def all_templates() -> Dict[str, LockboxTemplate]:
    """Every template, read once per process."""
    global _templates
    if _templates is None:
        _templates = load_templates()
    return _templates


def get_template(entry: str) -> Optional[LockboxTemplate]:
    """The template of the service ``entry`` names, or None when it has none."""
    return all_templates().get((entry or "").strip())


def reload_templates(path: Optional[Path] = None) -> Dict[str, LockboxTemplate]:
    """Read the file again (or ``path``) and keep the result for this process."""
    global _templates
    _templates = load_templates(path)
    return _templates


_EXPIRY_FORMATS = ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S")


def parse_expiry(value: Optional[str]) -> Optional[str]:
    """A provider's expiry value as ISO, UTC, with no offset; None when there is none or it cannot be read.

    Reads ``YYYY-MM-DD HH:MM:SS UTC``, the same with a numeric offset
    (``-0400``), ISO 8601 and an HTTP date.
    """
    text = (value or "").strip()
    if not text:
        return None
    parsed: Optional[datetime] = None
    candidate = text[:-3].strip() + " +0000" if text.upper().endswith("UTC") else text
    for fmt in _EXPIRY_FORMATS:
        try:
            parsed = datetime.strptime(candidate, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError):
                return None
    if parsed.tzinfo is not None:
        parsed = (parsed - (parsed.utcoffset() or timedelta(0))).replace(tzinfo=None)
    return parsed.replace(microsecond=0).isoformat()


def utc_now_iso() -> str:
    """Now, in the form a token row keeps its times in (ISO, UTC, no offset)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0).isoformat()


def check_is_due(template: Optional["LockboxTemplate"], checked_at: Any, after_seconds: float) -> bool:
    """Whether a token entry's check is due: its definition has a check, and the last one (``checked_at``, a row's
    time) is at least ``after_seconds`` old, was never made or cannot be read. A time with no offset is UTC, as
    ``utc_now_iso`` writes it."""
    if template is None or template.check is None:
        return False
    text = str(checked_at or "")
    if not text:
        return True
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - at).total_seconds() >= after_seconds


__all__ = [
    "check_is_due", "APP_SLUG_PLACEHOLDER", "KIND_SIGN_IN", "KIND_TOKEN", "KINDS", "LockboxTemplate", "MAX_CHECK_TIMEOUT_SECONDS",
    "ORGANIZATION_PREFIX", "REMOTE_SIGN_IN_CONTEXT", "TEMPLATES_ENV", "TemplateApp", "TemplateCheck", "TemplateExpiry", "TemplateSignIn",
    "all_templates", "get_template", "load_templates", "parse_expiry", "reload_templates",
    "templates_path", "utc_now_iso",
]
