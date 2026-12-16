"""
Motet - Lockbox services: one reader of a service's definition, and an organization's narrowing of it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A service's definition says what a person's entry for it is: its
    title and description, the kinds of entry it takes (a token, a
    sign-in), how a person signs in (``sign_in``), where a workspace's
    proxy may send it (its proxy part), its revision and where it came
    from (``source``): the platform's template
    (``config/lockbox_templates.yaml``, ``SOURCE_PLATFORM``) or the
    organization's own definition (``SOURCE_ORGANIZATION``).
    ``service_definition(entry, tenant_id)`` is the one reader: the
    platform's template first, else the organization's definition.
    Everything that asks about a service asks here: the Lockbox, the
    OAuth manager, the Lockbox and Services APIs, the agent's Lockbox
    tools, a workspace's credentials, schedules and publish lint.

    An organization's own service ids all start with
    ``ORGANIZATION_PREFIX`` (``org_``), which no platform template may use
    (``lockbox_templates.load_templates`` refuses one), so a template the
    platform adds later never takes an organization's id. Screens show
    the title, not the id.

    The organization's record of its services is one row per service in
    ``catalog.tenant_services`` (the platform writes it, through the
    tenant catalog record, with the tenant's revision), projected to the
    hash ``{tenant}:tenant:catalog_services`` (service id to the record as
    JSON), which the tenant's worker seats read with no catalog login. A
    record holds the organization's narrowing of a platform service
    (``Narrowing``) and, for a service the organization defines itself,
    its definition in the template's shape (``definition``) and its
    revision.

    A remote MCP server that signs in has its sign-in as the organization's
    definition: setting the server up (``tenant_server_admin.prepare_sign_in``)
    writes what discovery found (``remote_definition``) under
    ``remote_entry_id(server)`` (``org_`` and the server's id), with
    ``mcp_server`` naming the server. It takes a sign-in and nothing else,
    and has no proxy part: a token from an MCP sign-in is made for that
    server's address. Its client is not in it: it stays the organization's
    vault row ``mcp_server:{server}:client``, which only the API reads to sign
    in, refresh and revoke. The definition is made with the server and
    removed with it. Its revision is raised when what it sends a credential
    to changes (``next_revision``: a sign-in's addresses, scopes, parameters
    or client id, a proxy part, a check's address), never for its title or
    help text.

    An organization's admin makes its own services from a form: a token
    service (``TokenService``) or a sign-in with the organization's own
    OAuth client (``SignInService``): exact https addresses (no address
    literal, no port, query or user), the scopes a sign-in may ask for,
    extra authorization parameters from ``SIGN_IN_PARAMS``, the client's id
    and how it authenticates, and the same exact hosts and header as a
    token service. The client's secret is not in the definition: it is the
    organization's lockbox's (``lockbox_org.sign_in_client_vault_id``). A
    definition read back is held to what its form makes
    (``token_definition_refusal``, ``sign_in_definition_refusal``), else
    it is never used. Such a sign-in has no server of its own
    (``own_server`` answers ""; ``is_own_sign_in``).

    ``Narrowing`` is four switches, each off by default: not offered in
    this organization, held to ``read``, not for the agent's own code, not
    for skills bundles. An organization narrows a platform service and
    never widens it. They are read where a use is judged
    (``Lockbox.state`` and ``use``): a narrowed use reads no value, and
    the answer's reason says the organization does not allow it. An MCP
    server or a tools bundle the organization installed is never narrowed
    here: not installing it, or turning it off, is how that is done.

Dependencies:
    - motet.core.security.lockbox_templates: the platform's templates and their models (the definition's shape)
    - motet.core.distributed.tenant_keys: the projected hash's key
    - motet.core.distributed.redis_manager: the portal-aware client, imported where the projection is read
    - motet_sdk.entry_rules: ``ProxyPart``, a service's proxy part

Usage:
    from motet.core.security.lockbox_services import (
        narrowing_of, proxy_part, remote_entry_id, service_definition, service_definitions,
    )

    found = service_definition("github", "acme")
    found.title, found.kinds, found.source        # "GitHub", ("token", "sign_in"), "platform"
    sorted(service_definitions("acme"))           # ["github", "google_workspace"]
    proxy_part("github", "acme").hosts            # ("github.com", "api.github.com", ...)
    narrowing_of("acme", "github").read_only      # False unless acme holds github to read
    remote_entry_id("supabase")                   # "org_supabase": the remote server's sign-in
    service_definition("org_supabase", "acme").mcp_server   # "supabase"
    Narrowing(not_for_agent_code=True).refusal("conversation:c1", skills=False)   # "organization_not_for_code"

Notes:
    - ``tenant_id`` None reads the platform's templates alone, for a
      question that has no organization (the platform's own MCP catalog).
    - A platform id is answered from the templates with no Valkey read.
      The organization's definitions are read from the projection; one
      that cannot be read is logged and answers none, so an organization's
      own service is unknown (and nothing is sent anywhere for it) until it
      can be read. A definition that does not validate, or whose id lacks
      the prefix, is logged and left out: a definition that is wrong is
      never half used.
    - ``narrowing_of`` raises when the projection cannot be read: a
      narrowing is a restriction, and one that cannot be read is never
      answered as none. A service with no record is not narrowed once the
      tenant's catalog projection is there (its revision marker). With no
      marker (after a Valkey flush, until the next catalog reconcile, at
      most 15 s) it raises ``NarrowingUnknown``, logged at warning, and a
      use the switches could govern is refused with the reason
      ``organization_services_unknown`` and no value read.
    - Platform templates have revision 0; an organization's definition
      carries the revision its record holds, 1 when first written, and a
      generation minted when it is made where there was none
      (``new_generation``). A use, a token or a sign-in keeps both
      (``ServiceStamp``) and holds only while they equal the definition's
      (``changed_since``), so a definition made again under its id is never
      the one anyone gave consent to.
    - A remote server's definition is validated with the endpoint rule for
      its sign-in's addresses (``lockbox_templates.REMOTE_SIGN_IN_CONTEXT``),
      so a local stack that allows private addresses may sign in over
      ``http``. One that names a proxy part is refused.
    - An organization's own sign-in is https only; saving it resolves every
      host and address and refuses a private one unless the stack allows
      private addresses (``sign_in_service_refusals``). Each request is held
      to the endpoint rule again at send time (``mcp.remote_oauth``).
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import structlog
from motet_sdk.entry_rules import ACCESS_READ, ProxyPart

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.redis_decode import redis_text

from . import lockbox_templates as templates
from .lockbox_templates import (
    KIND_SIGN_IN,
    REMOTE_SIGN_IN_CONTEXT,
    LockboxTemplate,
    TemplateCheck,
    TemplateExpiry,
    TemplateSignIn,
)

logger = structlog.get_logger(__name__)

#: Every id an organization makes starts with this; no platform template may (``lockbox_templates.load_templates``).
ORGANIZATION_PREFIX = templates.ORGANIZATION_PREFIX

#: Where a service's definition comes from.
SOURCE_PLATFORM = "platform"
SOURCE_ORGANIZATION = "organization"

#: The projected hash of the organization's services, under ``{tenant}:tenant:`` (readable by the tenant's seats).
SERVICES_LOGICAL = "tenant:catalog_services"

#: Why a use is refused because the organization narrows the service (``Lockbox`` answers ``needs_consent``).
REASON_NOT_OFFERED = "organization_not_offered"
REASON_NOT_FOR_CODE = "organization_not_for_code"
REASON_NOT_FOR_SKILLS = "organization_not_for_skills"
#: The organization's services are not projected yet (after a Valkey flush, until the next catalog reconcile), so a
#: use the switches could govern is refused until they are: a narrowing is never assumed away.
REASON_NOT_PROJECTED = "organization_services_unknown"
NARROWING_REASONS = (REASON_NOT_OFFERED, REASON_NOT_FOR_CODE, REASON_NOT_FOR_SKILLS, REASON_NOT_PROJECTED)

#: What the person and the agent are told for each reason; ``{name}`` is the service's title.
NARROWING_WORDS: Dict[str, str] = {
    REASON_NOT_OFFERED: "Your organization doesn't offer {name}",
    REASON_NOT_FOR_CODE: "Your organization doesn't let the agent's own code use {name}",
    REASON_NOT_FOR_SKILLS: "Your organization doesn't let skills use {name}",
    REASON_NOT_PROJECTED: "Your organization's settings for {name} can't be read just now. Try again in a minute",
}


class NarrowingUnknown(Exception):
    """The organization's services are not projected yet, so whether a service is narrowed is not known."""


def narrowing_words(reason: str, name: str) -> str:
    """The sentence a card, a row or the agent says for a narrowing ``reason``; "" for any other reason."""
    words = NARROWING_WORDS.get(reason or "")
    return words.format(name=name) if words else ""


@dataclass(frozen=True)
class Narrowing:
    """An organization's four switches for one platform service, each off by default. They only narrow."""

    not_offered: bool = False
    read_only: bool = False
    not_for_agent_code: bool = False
    not_for_skills_bundles: bool = False

    @classmethod
    def from_dict(cls, raw: Any) -> "Narrowing":
        """The switches a record or a request holds; a missing switch is off, an unknown key is refused."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("a narrowing is a mapping of switches")
        unknown = set(raw) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"a narrowing has no switch {', '.join(sorted(str(k) for k in unknown))}")
        values = {}
        for name in cls.__dataclass_fields__:
            value = raw.get(name, False)
            if not isinstance(value, bool):
                raise ValueError(f"{name} is true or false")
            values[name] = value
        return cls(**values)

    def to_dict(self) -> Dict[str, bool]:
        return asdict(self)

    @property
    def narrowed(self) -> bool:
        """Whether any switch is on."""
        return any(asdict(self).values())

    @property
    def level_cap(self) -> str:
        """The highest access level a use may have: ``read`` when held to read, "" for no cap."""
        return ACCESS_READ if self.read_only else ""

    def refusal(self, consumer: str, *, skills: bool) -> str:
        """Why ``consumer`` may not use the service here (a ``REASON_*``), or "" when the narrowing allows it.

        The agent's own code (a chat, an own workspace, all chats) and a
        schedule's runs are code; ``skills`` says the consumer is a skills
        bundle. An MCP server and a tools bundle are never refused here.
        """
        from . import lockbox_uses as uses

        code = uses.is_workspace_code(consumer) or bool(uses.consumer_schedule(consumer))
        if not code and not skills:
            return ""
        if self.not_offered:
            return REASON_NOT_OFFERED
        if code and self.not_for_agent_code:
            return REASON_NOT_FOR_CODE
        if skills and self.not_for_skills_bundles:
            return REASON_NOT_FOR_SKILLS
        return ""


@dataclass(frozen=True)
class OrganizationRecord:
    """The organization's record of one service: its narrowing, and its own definition when it defines one.

    ``mcp_server`` names the remote MCP server whose sign-in the definition
    is ("" for any other): it is made and removed with that server.
    """

    service_id: str
    narrowing: Narrowing = field(default_factory=Narrowing)
    definition: Optional[Dict[str, Any]] = None
    revision: int = 0
    updated_by: str = ""
    updated_at: str = ""
    mcp_server: str = ""
    #: Minted when the definition is first made and kept across its changes (``new_generation``); "" for one stored
    #: before generations were kept.
    generation: str = ""

    @classmethod
    def from_json(cls, service_id: str, raw: Any) -> "OrganizationRecord":
        """A record as the projection or the catalog holds it (JSON text or a mapping); ``ValueError`` when wrong."""
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        if not isinstance(data, Mapping):
            raise ValueError(f"the record of {service_id} is not a mapping")
        definition = data.get("definition")
        if definition is not None and not isinstance(definition, Mapping):
            raise ValueError(f"the definition of {service_id} is not a mapping")
        return cls(service_id=service_id, narrowing=Narrowing.from_dict(data.get("narrowing")),
                   definition=dict(definition) if definition is not None else None,
                   revision=int(data.get("revision") or 0), updated_by=str(data.get("updated_by") or ""),
                   updated_at=str(data.get("updated_at") or ""), mcp_server=str(data.get("mcp_server") or ""),
                   generation=str(data.get("generation") or ""))

    def to_json(self) -> str:
        data: Dict[str, Any] = {"narrowing": self.narrowing.to_dict(), "revision": self.revision,
                                "updated_by": self.updated_by, "updated_at": self.updated_at}
        if self.definition is not None:
            data["definition"] = self.definition
        if self.mcp_server:
            data["mcp_server"] = self.mcp_server
        if self.generation:
            data["generation"] = self.generation
        return json.dumps(data, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class ServiceDefinition:
    """A service, as every reader sees it: the template-shaped definition, where it came from and its revision.

    ``mcp_server`` is the remote MCP server whose sign-in this is, "" for
    any other service: its sign-in goes through that server's own client.
    """

    template: LockboxTemplate
    source: str = SOURCE_PLATFORM
    revision: int = 0
    mcp_server: str = ""
    generation: str = ""

    @property
    def id(self) -> str:
        return self.template.id

    @property
    def title(self) -> str:
        return self.template.title

    @property
    def description(self) -> str:
        return self.template.description

    @property
    def kinds(self) -> Tuple[str, ...]:
        return tuple(self.template.kinds)

    @property
    def help(self) -> str:
        return self.template.help

    @property
    def sign_in(self) -> Optional[TemplateSignIn]:
        return self.template.sign_in

    @property
    def proxy(self) -> Optional[ProxyPart]:
        return self.template.proxy

    @property
    def check(self) -> Optional[TemplateCheck]:
        return self.template.check

    @property
    def expiry(self) -> TemplateExpiry:
        return self.template.expiry

    def accepts(self, kind: str) -> bool:
        """Whether an entry of ``kind`` can be made for this service."""
        return self.template.accepts(kind)


def services_key(tenant_id: str) -> str:
    """The tenant's projected hash of its services' records."""
    return tenant_key(tenant_id, SERVICES_LOGICAL)


def is_organization_id(entry: str) -> bool:
    """Whether ``entry`` is in the organization's id space (starts with ``ORGANIZATION_PREFIX``)."""
    return (entry or "").strip().startswith(ORGANIZATION_PREFIX)


def remote_entry_id(server_id: str) -> str:
    """The id of the organization's definition that is the remote MCP server ``server_id``'s sign-in."""
    server = (server_id or "").strip()
    if not server:
        raise ValueError("a remote server's sign-in names its server")
    return f"{ORGANIZATION_PREFIX}{server}"


def remote_definition(server_id: str, record: Mapping[str, Any]) -> Dict[str, Any]:
    """The definition, in the template's shape, of a remote MCP server's sign-in from its sign-in record
    (``remote_oauth.sign_in_record``): where a person signs in, where a token is exchanged and revoked, and the
    scopes. The record's client is left out: it stays the organization's vault row."""
    title = server_id.replace("_", " ").title()
    sign_in: Dict[str, Any] = {
        "provider": title, "auth_url": str(record.get("authorization_endpoint") or ""),
        "token_url": str(record.get("token_endpoint") or ""),
        "scopes": [str(s) for s in record.get("scopes") or []],
    }
    if record.get("revocation_endpoint"):
        sign_in["revoke_url"] = str(record["revocation_endpoint"])
    return {"title": title, "description": str(record.get("resource") or ""), "kinds": [KIND_SIGN_IN],
            "sign_in": sign_in}


#: An organization's token service names at most this many hosts.
MAX_TOKEN_HOSTS = 5
#: The two header formats an organization's token service may use: ``Authorization: Bearer <token>``, or a header
#: of the service's own with the raw token.
HEADER_BEARER = "bearer"
HEADER_NAMED = "named"
HEADER_FORMATS = (HEADER_BEARER, HEADER_NAMED)
#: The part of an organization's service id after ``org_``: what an MCP server's id may be, so the two agree.
SERVICE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
#: The longest title, description and help an organization's service may have.
MAX_TITLE = 60
MAX_DESCRIPTION = 200
MAX_HELP = 2000
#: Headers a token service may not put a token in: the request's own framing, routing and cookies.
REFUSED_HEADERS = frozenset({
    "host", "cookie", "set-cookie", "connection", "content-length", "content-type", "transfer-encoding", "te",
    "trailer", "upgrade", "keep-alive", "proxy-authorization", "proxy-connection", "proxy-authenticate",
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via", "expect",
})
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def service_id_for(slug: str) -> str:
    """The organization's id for ``slug`` (``org_`` and the slug); ``ValueError`` for a slug that is not one."""
    text = (slug or "").strip().lower()
    if text.startswith(ORGANIZATION_PREFIX):
        text = text[len(ORGANIZATION_PREFIX):]
    if not SERVICE_SLUG_RE.match(text):
        raise ValueError("a service's id is 2 to 31 lower-case letters, digits and underscores, starting with a "
                         "letter")
    return f"{ORGANIZATION_PREFIX}{text}"


def slug_from_title(title: str) -> str:
    """A slug made from a title ("Acme CRM" → "acme_crm"); "" when the title has no letter to start one."""
    words = re.sub(r"[^a-z0-9]+", "_", (title or "").strip().lower()).strip("_")
    words = re.sub(r"^[^a-z]+", "", words)[:31].rstrip("_")
    return words if SERVICE_SLUG_RE.match(words) else ""


def host_refusal(host: str) -> str:
    """Why ``host`` is not an exact host name an organization's service may send a token to; "" when it is.

    A name of at least two labels, lower case, with no pattern, port, path
    or user, and no address literal.
    """
    text = (host or "").strip()
    if not text:
        return "a host is empty"
    if any(ch in text for ch in "*?[]"):
        return f"{text} is a pattern; name each host exactly"
    if any(ch in text for ch in "/:@ ") or text.endswith("."):
        return f"{text} is not a host name (no scheme, port, path or trailing dot)"
    if text != text.lower():
        return f"{text} is not lower case"
    try:
        ipaddress.ip_address(text)
        return f"{text} is an address; name the host"
    except ValueError:
        pass
    labels = text.split(".")
    if len(text) > 253 or len(labels) < 2 or not all(_LABEL_RE.match(label) for label in labels):
        return f"{text} is not a host name of at least two labels"
    if labels[-1].isdigit():
        return f"{text} is an address; name the host"
    return ""


@dataclass(frozen=True)
class TokenService:
    """What an organization's admin says of a token service: the form behind its definition.

    ``header_format`` is ``bearer`` (``Authorization: Bearer <token>``) or
    ``named`` (``header_name: <token>``). The token goes to ``hosts`` and
    nowhere else; ``read`` admits GET and HEAD on them. ``check_url`` is an
    optional GET on one of the hosts that says whose a token is.
    """

    title: str
    hosts: Tuple[str, ...]
    description: str = ""
    help: str = ""
    header_format: str = HEADER_BEARER
    header_name: str = ""
    check_url: str = ""
    account_field: str = ""

    @property
    def header(self) -> str:
        """The header the token goes in."""
        return "Authorization" if self.header_format == HEADER_BEARER else self.header_name.strip()

    def refusals(self) -> List[str]:
        """Every way the form breaks the limits of an organization's token service, without looking up a name;
        [] when it keeps them."""
        found: List[str] = []
        if not self.title.strip() or len(self.title.strip()) > MAX_TITLE:
            found.append(f"a title is 1 to {MAX_TITLE} characters")
        if len(self.description) > MAX_DESCRIPTION:
            found.append(f"a description is at most {MAX_DESCRIPTION} characters")
        if len(self.help) > MAX_HELP:
            found.append(f"help is at most {MAX_HELP} characters")
        if not self.hosts:
            found.append("name at least one host the token is sent to")
        if len(self.hosts) > MAX_TOKEN_HOSTS:
            found.append(f"name at most {MAX_TOKEN_HOSTS} hosts")
        if len(set(self.hosts)) != len(self.hosts):
            found.append("a host is named twice")
        found.extend(why for why in (host_refusal(h) for h in self.hosts) if why)
        if self.header_format not in HEADER_FORMATS:
            found.append(f"the header format is one of {', '.join(HEADER_FORMATS)}")
        elif self.header_format == HEADER_NAMED:
            name = self.header_name.strip()
            if not _HEADER_NAME_RE.match(name):
                found.append("a header name is letters, digits and dashes")
            elif name.lower() in REFUSED_HEADERS:
                found.append(f"a token cannot go in the {name} header")
        if self.check_url:
            parts = urlsplit(self.check_url.strip())
            if parts.scheme != "https" or not parts.hostname:
                found.append("the check address is an https address")
            elif (parts.hostname or "").lower() not in self.hosts:
                found.append("the check address is on one of the service's hosts")
            elif parts.port not in (None, 443) or parts.username or parts.password or parts.query or parts.fragment:
                found.append("the check address has no port, user, query or fragment")
        if self.account_field and not re.match(r"^[A-Za-z0-9_.-]{1,64}$", self.account_field):
            found.append("the account field is a JSON field name")
        return found

    def definition(self) -> Dict[str, Any]:
        """The definition, in the template's shape, of this token service."""
        hosts = list(self.hosts)
        bearer = self.header_format == HEADER_BEARER
        rule_format: Any = {"scheme": "Bearer"} if bearer else "raw"
        definition: Dict[str, Any] = {
            "title": self.title.strip(), "description": self.description.strip(), "help": self.help.strip(),
            "kinds": [templates.KIND_TOKEN],
            "proxy": {"reaches": f"requests to {', '.join(hosts)}", "hosts": hosts,
                      "rules": [{"host": h, "header": self.header, "format": rule_format} for h in hosts],
                      "levels": {ACCESS_READ: [{"host": h, "methods": ["GET", "HEAD"]} for h in hosts]}},
        }
        if self.check_url:
            definition["check"] = {"method": "GET", "url": self.check_url.strip(), "auth_header": self.header,
                                   "auth_scheme": "Bearer" if bearer else "",
                                   "account_field": self.account_field.strip()}
        return definition

    @classmethod
    def from_definition(cls, definition: Mapping[str, Any]) -> "TokenService":
        """The form a stored token service's definition was made from (for changing it)."""
        proxy = dict(definition.get("proxy") or {})
        rules = list(proxy.get("rules") or [])
        first = dict(rules[0]) if rules else {}
        bearer = isinstance(first.get("format"), Mapping) and first["format"].get("scheme") == "Bearer"
        check = dict(definition.get("check") or {})
        return cls(title=str(definition.get("title") or ""), hosts=tuple(str(h) for h in proxy.get("hosts") or ()),
                   description=str(definition.get("description") or ""), help=str(definition.get("help") or ""),
                   header_format=HEADER_BEARER if bearer else HEADER_NAMED,
                   header_name="" if bearer else str(first.get("header") or ""),
                   check_url=str(check.get("url") or ""), account_field=str(check.get("account_field") or ""))


def token_service_refusals(service: TokenService, *, allow_private: bool = False,
                           resolver: Optional[Callable[..., Any]] = None) -> List[str]:
    """``service.refusals()`` and, unless the stack allows private addresses, every host and the check address
    resolving to public addresses only (``security.endpoint_urls``). Run when an admin saves the form; a use is
    held to the same addresses again by a workspace's proxy and the check's pinned connection."""
    found = service.refusals()
    if found or allow_private:
        return found
    import socket

    from motet.core.security.endpoint_urls import endpoint_url_refusal

    kwargs: Dict[str, Any] = {"resolver": resolver or socket.getaddrinfo}
    for host in service.hosts:
        why = endpoint_url_refusal(f"https://{host}/", **kwargs)
        if why:
            found.append(f"{host}: {why}")
    if service.check_url:
        why = endpoint_url_refusal(service.check_url.strip(), **kwargs)
        if why:
            found.append(f"the check address: {why}")
    return found


def token_definition_refusal(definition: Mapping[str, Any]) -> str:
    """Why a stored definition is not an organization's token service within its limits; "" when it is.

    Read back, a definition is held to what the form can make: a token
    only, no sign-in, exact hosts (at most ``MAX_TOKEN_HOSTS``), one rule
    per host in one of the two header formats, ``read`` as GET and HEAD,
    and a check on one of its hosts. A definition written any other way is
    never used.
    """
    try:
        form = TokenService.from_definition(definition)
    except (TypeError, ValueError, AttributeError) as exc:
        return f"it is not a token service ({exc})"
    problems = form.refusals()
    if problems:
        return "; ".join(problems)
    made = form.definition()
    if list(definition.get("kinds") or []) != [templates.KIND_TOKEN] or definition.get("sign_in") is not None:
        return "an organization's own service takes a token and nothing else"
    for key in ("proxy", "check"):
        if (definition.get(key) or None) != (made.get(key) or None):
            return f"its {key} is not one the form makes"
    return ""


#: How an organization's own sign-in's client authenticates at the token address.
CLIENT_SECRET_BASIC = "client_secret_basic"
CLIENT_SECRET_POST = "client_secret_post"
CLIENT_AUTH_METHODS = (CLIENT_SECRET_BASIC, CLIENT_SECRET_POST)
#: A scope as OAuth spells one (RFC 6749 3.3): printable ASCII with no space, quote or backslash.
_SCOPE_RE = re.compile(r'^[\x21\x23-\x5B\x5D-\x7E]{1,200}$')
#: A client id: printable ASCII, no space.
_CLIENT_ID_RE = re.compile(r"^[\x21-\x7E]{1,256}$")
#: The longest client secret the organization's lockbox keeps.
MAX_CLIENT_SECRET = 4096
_PROMPT_WORDS = frozenset({"none", "login", "consent", "select_account"})


def _prompt_value(value: str) -> bool:
    words = value.split(" ")
    return bool(words) and len(set(words)) == len(words) and all(w in _PROMPT_WORDS for w in words)


#: The extra authorization parameters an organization's own sign-in may send, each with the values it may take.
#: None of them can name where the person is sent back, the client, the state, the scopes or PKCE: those are the
#: sign-in's own and are never taken from here.
SIGN_IN_PARAMS: Dict[str, Callable[[str], bool]] = {
    "access_type": lambda v: v in ("online", "offline"),
    "prompt": _prompt_value,
    "include_granted_scopes": lambda v: v in ("true", "false"),
    "audience": lambda v: bool(re.match(r"^[A-Za-z0-9._:/-]{1,200}$", v)),
}


def sign_in_address_refusal(url: str, what: str) -> str:
    """Why ``url`` is not an address an organization's own sign-in may use as its ``what``; "" when it is: https on
    an exact host name (no address literal), no port, user, query or fragment. Saving resolves it as well."""
    text = (url or "").strip()
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname:
        return f"the {what} is an https address"
    why = host_refusal(parts.hostname)
    if why:
        return f"the {what}: {why}"
    try:
        port = parts.port
    except ValueError:
        return f"the {what} has a port that is not one"
    if port not in (None, 443) or parts.username or parts.password or parts.query or parts.fragment:
        return f"the {what} has no port, user, query or fragment"
    return ""


@dataclass(frozen=True)
class SignInService:
    """What an organization's admin says of a sign-in of the organization's own: its OAuth client and where a
    person signs in, and where a workspace's proxy sends the access token.

    ``auth_url`` and ``token_url`` (and ``revoke_url``, when given) are
    exact https addresses; ``scopes`` is the most a sign-in or a reconnect
    asks for; ``params`` the extra authorization parameters, from
    ``SIGN_IN_PARAMS``. ``hosts``, ``header_format`` and ``header_name``
    are a token service's (``TokenService``). ``check_url`` is an optional
    GET that says whose a sign-in is: on one of the hosts (sent as the proxy
    sends the token), or the provider's own address on the authorization or
    token address's host (sent as ``Authorization: Bearer``). The client's
    id is here; its secret is the organization's entry, never in the
    definition.
    """

    title: str
    hosts: Tuple[str, ...]
    auth_url: str
    token_url: str
    client_id: str
    scopes: Tuple[str, ...] = ()
    params: Tuple[Tuple[str, str], ...] = ()
    revoke_url: str = ""
    client_auth: str = CLIENT_SECRET_POST
    description: str = ""
    help: str = ""
    header_format: str = HEADER_BEARER
    header_name: str = ""
    check_url: str = ""
    account_field: str = ""

    def _token_part(self) -> TokenService:
        """The hosts and header as a token service has them (no check: a sign-in's check has rules of its own)."""
        return TokenService(title=self.title, hosts=self.hosts, description=self.description, help=self.help,
                            header_format=self.header_format, header_name=self.header_name)

    @property
    def provider_hosts(self) -> Tuple[str, ...]:
        """The hosts of the authorization and token addresses: where a person signs in."""
        found: List[str] = []
        for url in (self.auth_url, self.token_url):
            host = (urlsplit(url.strip()).hostname or "").lower()
            if host and host not in found:
                found.append(host)
        return tuple(found)

    def _check_on_hosts(self) -> bool:
        return (urlsplit(self.check_url.strip()).hostname or "").lower() in self.hosts

    def refusals(self) -> List[str]:
        """Every way the form breaks the limits of an organization's own sign-in, without looking up a name; []
        when it keeps them."""
        found = self._token_part().refusals()
        for url, what in ((self.auth_url, "authorization address"), (self.token_url, "token address")):
            why = sign_in_address_refusal(url, what)
            if why:
                found.append(why)
        if self.revoke_url.strip():
            why = sign_in_address_refusal(self.revoke_url, "revocation address")
            if why:
                found.append(why)
        if len(self.scopes) > templates.MAX_SIGN_IN_SCOPES:
            found.append(f"name at most {templates.MAX_SIGN_IN_SCOPES} scopes")
        if len(set(self.scopes)) != len(self.scopes):
            found.append("a scope is named twice")
        found.extend(f"{scope!r} is not a scope (no spaces or quotes)" for scope in self.scopes
                     if not _SCOPE_RE.match(scope))
        names = [name for name, _value in self.params]
        if len(set(names)) != len(names):
            found.append("a parameter is named twice")
        for name, value in self.params:
            judge = SIGN_IN_PARAMS.get(name)
            if judge is None:
                found.append(f"{name} is not a parameter a sign-in may send (one of {', '.join(SIGN_IN_PARAMS)})")
            elif not judge(value):
                found.append(f"{value!r} is not a value {name} takes")
        if not _CLIENT_ID_RE.match(self.client_id):
            found.append("a client id is 1 to 256 printable characters with no spaces")
        if self.client_auth not in CLIENT_AUTH_METHODS:
            found.append(f"the client authenticates with one of {', '.join(CLIENT_AUTH_METHODS)}")
        if self.check_url.strip():
            why = sign_in_address_refusal(self.check_url, "check address")
            host = (urlsplit(self.check_url.strip()).hostname or "").lower()
            if why:
                found.append(why)
            elif host not in self.hosts and host not in self.provider_hosts:
                found.append("the check address is on one of the service's hosts or the sign-in's own host")
        if self.account_field and not re.match(r"^[A-Za-z0-9_.-]{1,64}$", self.account_field):
            found.append("the account field is a JSON field name")
        return found

    def definition(self) -> Dict[str, Any]:
        """The definition, in the template's shape, of this sign-in."""
        made = self._token_part().definition()
        sign_in: Dict[str, Any] = {
            "provider": self.title.strip(), "auth_url": self.auth_url.strip(), "token_url": self.token_url.strip(),
            "scopes": list(self.scopes), "params": dict(sorted(self.params)), "client_id": self.client_id.strip(),
            "client_auth": self.client_auth,
        }
        if self.revoke_url.strip():
            sign_in["revoke_url"] = self.revoke_url.strip()
        definition: Dict[str, Any] = {"title": made["title"], "description": made["description"],
                                      "help": made["help"], "kinds": [KIND_SIGN_IN], "proxy": made["proxy"],
                                      "sign_in": sign_in}
        if self.check_url.strip():
            # On one of its hosts the token goes as the proxy sends it; at the provider's own address it is a bearer.
            on_hosts = self._check_on_hosts()
            bearer = self.header_format == HEADER_BEARER or not on_hosts
            definition["check"] = {"method": "GET", "url": self.check_url.strip(),
                                   "auth_header": self._token_part().header if on_hosts else "Authorization",
                                   "auth_scheme": "Bearer" if bearer else "",
                                   "account_field": self.account_field.strip()}
        return definition

    @classmethod
    def from_definition(cls, definition: Mapping[str, Any]) -> "SignInService":
        """The form a stored sign-in's definition was made from (for changing it)."""
        part = TokenService.from_definition(definition)
        sign_in = dict(definition.get("sign_in") or {})
        params = sign_in.get("params") or {}
        if not isinstance(params, Mapping):
            raise ValueError("a sign-in's params are a mapping")
        return cls(title=part.title, hosts=part.hosts, description=part.description, help=part.help,
                   header_format=part.header_format, header_name=part.header_name,
                   check_url=part.check_url, account_field=part.account_field,
                   auth_url=str(sign_in.get("auth_url") or ""), token_url=str(sign_in.get("token_url") or ""),
                   revoke_url=str(sign_in.get("revoke_url") or ""), client_id=str(sign_in.get("client_id") or ""),
                   client_auth=str(sign_in.get("client_auth") or ""),
                   scopes=tuple(str(s) for s in sign_in.get("scopes") or ()),
                   params=tuple(sorted((str(k), str(v)) for k, v in params.items())))


def sign_in_service_refusals(service: SignInService, *, allow_private: bool = False,
                             resolver: Optional[Callable[..., Any]] = None) -> List[str]:
    """``service.refusals()`` and, unless the stack allows private addresses, every host and every address of the
    sign-in resolving to public addresses only (``security.endpoint_urls``). Run when an admin saves the form;
    each request is held to the same rule again when it is sent, through the pinned connect."""
    found = service.refusals()
    if found or allow_private:
        return found
    import socket

    from motet.core.security.endpoint_urls import endpoint_url_refusal

    kwargs: Dict[str, Any] = {"resolver": resolver or socket.getaddrinfo}
    for host in service.hosts:
        why = endpoint_url_refusal(f"https://{host}/", **kwargs)
        if why:
            found.append(f"{host}: {why}")
    for url, what in ((service.auth_url, "the authorization address"), (service.token_url, "the token address"),
                      (service.revoke_url, "the revocation address"), (service.check_url, "the check address")):
        if url.strip():
            why = endpoint_url_refusal(url.strip(), **kwargs)
            if why:
                found.append(f"{what}: {why}")
    return found


def sign_in_definition_refusal(definition: Mapping[str, Any]) -> str:
    """Why a stored definition is not an organization's own sign-in within its limits; "" when it is.

    Read back, a definition is held to what the form can make: a sign-in
    only, its addresses, scopes, parameters and client as the form makes
    them, exact hosts with one rule each, ``read`` as GET and HEAD, and a
    check where the form allows one. A definition written any other way is
    never used.
    """
    try:
        form = SignInService.from_definition(definition)
    except (TypeError, ValueError, AttributeError) as exc:
        return f"it is not a sign-in ({exc})"
    problems = form.refusals()
    if problems:
        return "; ".join(problems)
    made = form.definition()
    if list(definition.get("kinds") or []) != [KIND_SIGN_IN]:
        return "an organization's own sign-in takes a sign-in and nothing else"
    for key in ("sign_in", "proxy", "check"):
        if (definition.get(key) or None) != (made.get(key) or None):
            return f"its {key} is not one the form makes"
    return ""


def is_own_sign_in(definition: Optional["ServiceDefinition"]) -> bool:
    """Whether ``definition`` is a sign-in the organization's admin defined with its own client (not a remote MCP
    server's, not the platform's)."""
    return (definition is not None and definition.source == SOURCE_ORGANIZATION and not definition.mcp_server
            and definition.sign_in is not None)


def _where_it_goes(definition: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """What in a definition says where a credential is sent: a change to it asks each person again."""
    found = dict(definition or {})
    sign_in = dict(found.get("sign_in") or {})
    check = found.get("check") if isinstance(found.get("check"), Mapping) else {}
    return {
        # The client a person consents to is part of where a sign-in goes: another one asks each person again.
        "sign_in": {key: sign_in.get(key) for key in ("auth_url", "token_url", "revoke_url", "tokeninfo_url",
                                                      "params", "client_id")},
        "scopes": sorted(str(s) for s in sign_in.get("scopes") or []),
        # What a proxy part says in words (``reaches``) is not where it sends anything.
        "proxy": ({key: value for key, value in found["proxy"].items() if key != "reaches"}
                  if isinstance(found.get("proxy"), Mapping) else found.get("proxy")),
        "check": {key: check.get(key) for key in ("url", "method", "auth_header", "auth_scheme", "headers")}
        if check else None,
    }


#: The revision an organization's definition is first stored at, and the one a use record or a sign-in that names
#: none was given at.
FIRST_REVISION = 1
#: The fields of a use record and a token row (``service_*``), and of a sign-in's row (``_service_*``), that keep the
#: definition they were given at: its generation and its revision.
USE_REVISION_FIELD = "service_revision"
USE_GENERATION_FIELD = "service_generation"
SIGN_IN_REVISION_FIELD = "_service_revision"
SIGN_IN_GENERATION_FIELD = "_service_generation"
#: A use record's and a token row's stamp fields, as one pair.
STAMP_FIELDS = (USE_GENERATION_FIELD, USE_REVISION_FIELD)
#: The generation a stamp that names none carries. Every definition an organization makes gets a fresh generation
#: (``new_generation``), so a record that names none matches no definition made now and is asked again for one; a
#: platform service's stamp is ``PLATFORM_STAMP``. A revision a record does not name is ``FIRST_REVISION``
#: (``given_at``).
UNSTAMPED_GENERATION = ""
#: Why a use, or a sign-in, given at another definition of an organization's service needs the person again.
REASON_SERVICE_CHANGED = "organization_changed_service"
SERVICE_CHANGED_WORDS = "Your organization changed where {name} is sent"


def new_generation() -> str:
    """A fresh generation for a definition the organization creates: random, minted once and kept across its changes,
    so a definition removed and made again under the same id is never the one anyone gave consent to."""
    import secrets

    return secrets.token_hex(16)


def given_at(raw: Any) -> int:
    """The revision a use record or a sign-in was given at: its stored number, ``FIRST_REVISION`` when it names none."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return FIRST_REVISION
    return value if value >= FIRST_REVISION else FIRST_REVISION


@dataclass(frozen=True)
class ServiceStamp:
    """Which definition of a service something was given at: its generation and its revision. A platform service's
    is ``PLATFORM_STAMP`` and never asks again."""

    generation: str = UNSTAMPED_GENERATION
    revision: int = 0

    @classmethod
    def exact(cls, stored: Mapping[str, Any]) -> "ServiceStamp":
        """The stamp ``stored`` names in a use record's fields, as written: an OAuth state's, where a platform
        service's stamp (revision 0) must read back as itself."""
        return cls(generation=str(stored.get(USE_GENERATION_FIELD) or ""),
                   revision=int(stored.get(USE_REVISION_FIELD) or 0))

    def fields(self, *, sign_in: bool = False) -> Dict[str, Any]:
        """The stamp as a use record or a token row (``sign_in`` False) or a sign-in's row keeps it."""
        if sign_in:
            return {SIGN_IN_GENERATION_FIELD: self.generation, SIGN_IN_REVISION_FIELD: self.revision}
        return {USE_GENERATION_FIELD: self.generation, USE_REVISION_FIELD: self.revision}

    @classmethod
    def given(cls, stored: Optional[Mapping[str, Any]], *, sign_in: bool = False) -> "ServiceStamp":
        """The stamp ``stored`` (a use record, a token row, a sign-in's row) was given at; one that names none is
        ``UNSTAMPED_GENERATION`` at the first revision, which no organization's definition has."""
        found = stored or {}
        generation_field, revision_field = ((SIGN_IN_GENERATION_FIELD, SIGN_IN_REVISION_FIELD) if sign_in
                                            else (USE_GENERATION_FIELD, USE_REVISION_FIELD))
        return cls(generation=str(found.get(generation_field) or UNSTAMPED_GENERATION),
                   revision=given_at(found.get(revision_field)))


PLATFORM_STAMP = ServiceStamp()


def current_stamp(entry: str, tenant_id: Optional[str], *, redis: Optional[Any] = None) -> Optional[ServiceStamp]:
    """The definition a use of ``entry`` is held to now: ``PLATFORM_STAMP`` for a platform service, the
    organization's definition's generation and revision for its own, None for an organization's id with no
    definition that can be read (nothing is sent for it)."""
    if not is_organization_id(entry):
        return PLATFORM_STAMP
    found = service_definition(entry, tenant_id, redis=redis)
    return ServiceStamp(generation=found.generation, revision=found.revision) if found is not None else None


def service_changed_words(name: str) -> str:
    """The sentence a card, a row or the agent says for ``REASON_SERVICE_CHANGED``."""
    return SERVICE_CHANGED_WORDS.format(name=name)


def changed_since(stored: Optional[Mapping[str, Any]], current: Optional[ServiceStamp], *,
                  sign_in: bool = False) -> bool:
    """Whether ``stored`` (a use record, a token row, a sign-in's row) was given at another definition than
    ``current``: another generation (the service was removed and made again) or another revision. Any difference
    asks again, never only an older one. True when there is no definition to hold it to; False for a platform
    service."""
    if current is None:
        return True
    if current == PLATFORM_STAMP:
        return False
    return ServiceStamp.given(stored, sign_in=sign_in) != current


def generation_changed(stored: Optional[Mapping[str, Any]], current: Optional[ServiceStamp]) -> bool:
    """Whether a token row was saved for another generation of the service than ``current``'s, or for one that is
    gone: a token given to a service since removed is never used for the one made again under its id."""
    if current is None:
        return True
    return current != PLATFORM_STAMP and ServiceStamp.given(stored).generation != current.generation


def next_revision(existing: Optional[OrganizationRecord], definition: Mapping[str, Any]) -> int:
    """The revision ``definition`` is stored at: 1 for a first definition, the existing one raised when where a
    credential goes changes (a sign-in's addresses or scopes, the proxy part, the check's address), else kept."""
    if existing is None or existing.definition is None:
        return (existing.revision if existing is not None else 0) + 1
    if _where_it_goes(existing.definition) != _where_it_goes(definition):
        return existing.revision + 1
    return existing.revision


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("lockbox_services", sync_client=get_sync_redis_client("lockbox_services"))


def _tenant(tenant_id: Optional[str]) -> str:
    from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id

    tenant = normalize_tenant_id(tenant_id)
    return "" if not tenant or is_platform_tenant_id(tenant) else tenant


def organization_records(tenant_id: Optional[str], *, redis: Optional[Any] = None) -> Dict[str, OrganizationRecord]:
    """Every service record the organization keeps, by service id, from its projection. Raises when Valkey cannot be
    read; a record that does not parse is logged and left out."""
    tenant = _tenant(tenant_id)
    if not tenant:
        return {}
    raw: Dict[Any, Any] = (redis or _redis()).hgetall(services_key(tenant)) or {}
    found: Dict[str, OrganizationRecord] = {}
    for key, value in raw.items():
        service_id = redis_text(key)
        try:
            found[service_id] = OrganizationRecord.from_json(service_id, redis_text(value))
        except (ValueError, TypeError) as exc:
            logger.error("lockbox_service_record_unreadable", tenant_id=tenant, service_id=service_id,
                         error=str(exc)[:200], error_type=type(exc).__name__)
    return found


def organization_record(tenant_id: Optional[str], entry: str, *,
                        redis: Optional[Any] = None) -> Optional[OrganizationRecord]:
    """The organization's record of one service, or None. Raises when Valkey cannot be read, and when the stored
    record does not parse (a narrowing that cannot be read is never answered as none)."""
    tenant = _tenant(tenant_id)
    if not tenant:
        return None
    raw = (redis or _redis()).hget(services_key(tenant), (entry or "").strip())
    if raw is None:
        return None
    return OrganizationRecord.from_json((entry or "").strip(), redis_text(raw))


def narrowing_of(tenant_id: Optional[str], entry: str, *, redis: Optional[Any] = None) -> Narrowing:
    """The organization's narrowing of the service ``entry`` names; no switch on when the projection holds no record.

    A missing record means "not narrowed" only once the tenant's catalog
    projection is there: its revision marker (``{tenant}:tenant:catalog_rev``)
    is written in the same script as the services hash. With no marker (a
    flushed Valkey before the next reconcile) this raises
    ``NarrowingUnknown``. Raises too when the projection cannot be read or
    its record does not parse: the caller refuses the use rather than widen it.
    """
    tenant = _tenant(tenant_id)
    if not tenant:
        return Narrowing()
    client = redis or _redis()
    found = organization_record(tenant, entry, redis=client)
    if found is not None:
        return found.narrowing
    from motet.core.tenancy.tenant_projection import revision_key

    if not client.exists(revision_key(tenant)):
        logger.warning("lockbox_services_not_projected", tenant_id=tenant, entry=entry)
        raise NarrowingUnknown(f"the services of {tenant} are not projected yet")
    return Narrowing()


def _organization_definition(tenant: str, record: OrganizationRecord) -> Optional[ServiceDefinition]:
    """``record``'s own definition as a ``ServiceDefinition``; None when it has none or it is wrong (logged)."""
    if record.definition is None:
        return None
    if not is_organization_id(record.service_id) or templates.get_template(record.service_id) is not None:
        logger.error("lockbox_service_definition_bad_id", tenant_id=tenant, service_id=record.service_id,
                     prefix=ORGANIZATION_PREFIX)
        return None
    try:
        template = definition_template(record.service_id, record.definition, mcp_server=record.mcp_server)
    except (ValueError, TypeError) as exc:
        logger.error("lockbox_service_definition_invalid", tenant_id=tenant, service_id=record.service_id,
                     error=str(exc)[:300], error_type=type(exc).__name__)
        return None
    return ServiceDefinition(template=template, source=SOURCE_ORGANIZATION, revision=record.revision,
                             mcp_server=record.mcp_server, generation=record.generation)


def definition_template(service_id: str, definition: Mapping[str, Any], *, mcp_server: str = "") -> LockboxTemplate:
    """An organization's ``definition`` validated as a template; ``ValueError`` when it is not one.

    A remote MCP server's (``mcp_server``) takes a sign-in only, has no
    proxy part, and its sign-in's addresses are held to the endpoint rule.
    Any other is one its admin made: a sign-in (``SignInService``) or a
    token service (``TokenService``), each held to what its form makes.
    """
    if mcp_server:
        if definition.get("proxy") is not None:
            raise ValueError(f"the sign-in of the remote server {mcp_server} has no proxy part")
        if list(definition.get("kinds") or []) != [KIND_SIGN_IN]:
            raise ValueError(f"the sign-in of the remote server {mcp_server} takes a sign-in and nothing else")
    elif list(definition.get("kinds") or []) == [KIND_SIGN_IN]:
        # A sign-in its admin defined with the organization's own client: held to the form's limits.
        refused = sign_in_definition_refusal(definition)
        if refused:
            raise ValueError(f"{service_id} is not a sign-in within its limits: {refused}")
    else:
        # Any other definition an organization keeps is a token service its admin made: held to the form's limits.
        refused = token_definition_refusal(definition)
        if refused:
            raise ValueError(f"{service_id} is not a token service within its limits: {refused}")
    return LockboxTemplate.model_validate({**definition, "id": service_id},
                                          context={REMOTE_SIGN_IN_CONTEXT: True} if mcp_server else None)


def _organization_definitions(tenant_id: Optional[str], *, redis: Optional[Any] = None,
                              only: Optional[str] = None) -> Dict[str, ServiceDefinition]:
    """The organization's own definitions (``only``: that one id). One that cannot be read answers none, logged."""
    tenant = _tenant(tenant_id)
    if not tenant:
        return {}
    try:
        if only is not None:
            record = organization_record(tenant, only, redis=redis)
            records = {only: record} if record is not None else {}
        else:
            records = organization_records(tenant, redis=redis)
    except Exception as exc:
        # An organization's own service that cannot be read is unknown, so nothing is sent anywhere for it.
        logger.error("lockbox_service_definitions_unreadable", tenant_id=tenant, error=str(exc)[:200],
                     error_type=type(exc).__name__)
        return {}
    found: Dict[str, ServiceDefinition] = {}
    for service_id, record in records.items():
        definition = _organization_definition(tenant, record)
        if definition is not None:
            found[service_id] = definition
    return found


def service_definition(entry: str, tenant_id: Optional[str], *,
                       redis: Optional[Any] = None) -> Optional[ServiceDefinition]:
    """The service ``entry`` names, for ``tenant_id``: the platform's template, else the organization's own
    definition (an id with ``ORGANIZATION_PREFIX``); None when there is neither."""
    name = (entry or "").strip()
    template = templates.get_template(name)
    if template is not None:
        return ServiceDefinition(template=template, source=SOURCE_PLATFORM)
    if not is_organization_id(name):
        return None
    return _organization_definitions(tenant_id, redis=redis, only=name).get(name)


def service_definitions(tenant_id: Optional[str], *, redis: Optional[Any] = None) -> Dict[str, ServiceDefinition]:
    """Every service ``tenant_id`` has a definition for, by id: the platform's templates, then its own."""
    found = {entry: ServiceDefinition(template=template, source=SOURCE_PLATFORM)
             for entry, template in templates.all_templates().items()}
    for entry, definition in _organization_definitions(tenant_id, redis=redis).items():
        found.setdefault(entry, definition)
    return found


def sign_in(entry: str, tenant_id: Optional[str]) -> Optional[TemplateSignIn]:
    """How a person signs in to the service ``entry`` names; None for no definition or one with no sign-in."""
    found = service_definition(entry, tenant_id)
    return found.sign_in if found is not None else None


def scopes_on_offer(entry: str, scopes: Iterable[str], tenant_id: Optional[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """``scopes`` in two parts: the ones a sign-in to the service can ask for, and the ones it cannot.

    The definition's ``sign_in.scopes`` is the most a sign-in may ask for,
    so a service with no sign-in offers none.
    """
    found = sign_in(entry, tenant_id)
    listed = set(found.scopes) if found is not None else set()
    wanted = tuple(scopes)
    return tuple(s for s in wanted if s in listed), tuple(s for s in wanted if s not in listed)


def proxy_parts(tenant_id: Optional[str]) -> Dict[str, ProxyPart]:
    """The proxy part of every service ``tenant_id`` has that has one, by entry id: the entries a workspace's proxy
    can add."""
    return {entry: found.proxy for entry, found in service_definitions(tenant_id).items() if found.proxy is not None}


def proxy_part(entry: str, tenant_id: Optional[str]) -> Optional[ProxyPart]:
    """The proxy part of the service ``entry`` names; None for a service that has none."""
    found = service_definition(entry, tenant_id)
    return found.proxy if found is not None else None


def own_server(entry: str, tenant_id: Optional[str]) -> str:
    """The MCP server whose own sign-in the entry is: a remote server's definition names it; a platform service's
    is the server of the same id. "" for a service with no definition, and for a sign-in the organization's admin
    defined with its own client, which no server owns: every consumer of it asks."""
    found = service_definition(entry, tenant_id)
    if found is None or is_own_sign_in(found):
        return ""
    return found.mcp_server or found.id


__all__ = [
    "FIRST_REVISION", "HEADER_BEARER", "HEADER_FORMATS", "HEADER_NAMED", "MAX_TOKEN_HOSTS",
    "NARROWING_REASONS", "NARROWING_WORDS", "Narrowing", "NarrowingUnknown", "ORGANIZATION_PREFIX",
    "OrganizationRecord", "REASON_NOT_PROJECTED", "REASON_SERVICE_CHANGED", "REFUSED_HEADERS",
    "REASON_NOT_FOR_CODE", "REASON_NOT_FOR_SKILLS", "REASON_NOT_OFFERED", "SERVICES_LOGICAL",
    "SERVICE_CHANGED_WORDS", "STAMP_FIELDS", "SIGN_IN_GENERATION_FIELD", "SIGN_IN_REVISION_FIELD", "SOURCE_ORGANIZATION", "TokenService",
    "PLATFORM_STAMP", "ServiceStamp", "UNSTAMPED_GENERATION", "USE_GENERATION_FIELD", "USE_REVISION_FIELD",
    "current_stamp", "generation_changed", "new_generation",
    "SOURCE_PLATFORM", "ServiceDefinition", "changed_since", "definition_template", "given_at",
    "host_refusal", "is_organization_id", "narrowing_of",
    "narrowing_words", "next_revision", "organization_record", "organization_records", "own_server", "proxy_part",
    "proxy_parts", "remote_definition", "remote_entry_id", "scopes_on_offer", "service_changed_words",
    "service_definition", "service_definitions", "service_id_for", "services_key", "sign_in",
    "slug_from_title", "token_definition_refusal", "token_service_refusals",
    "CLIENT_AUTH_METHODS", "CLIENT_SECRET_BASIC", "CLIENT_SECRET_POST", "MAX_CLIENT_SECRET", "SIGN_IN_PARAMS",
    "SignInService", "is_own_sign_in", "sign_in_address_refusal", "sign_in_definition_refusal",
    "sign_in_service_refusals",
]
