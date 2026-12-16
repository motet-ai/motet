"""
Motet SDK - What a skills bundle's config/exec.yaml asks the installing admin to approve

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A skills bundle's ``config/exec.yaml`` names its exec image and, here,
    what the tenant admin approves when installing it. ``network`` is what
    the bundle's skill scripts may reach:

    - ``network: none``: no network at all;
    - ``network: {hosts: [api.deepl.com, "*.deepl.com"]}``: only those
      hosts, in the device's host syntax (a name, ``*.`` for its
      subdomains, or an IP address; ``motet_sdk.link.device_home``), and
      only at public addresses;
    - ``network: open``: the public internet.

    A bundle that declares none gets ``none`` from another publisher and
    ``open`` when the installing tenant published it itself
    (``install_network``). The platform's lint, ``motet bundle check``,
    the catalog, the install screen and the workspace that enforces it all
    read the policy through this module.

    ``credentials`` are the bundle's credentialed upstreams: each names one
    of the bundle's declared secrets (manifest ``secrets:``), the one host it
    is sent to, the header that carries it and an optional scheme::

        credentials:
          - {name: deepl, host: api.deepl.com, header: Authorization, scheme: DeepL-Auth-Key}

    A script calls ``$MOTET_UPSTREAM_DEEPL/v2/translate``
    (``http://127.0.0.1:<port>/deepl/...``); the workspace's egress proxy
    sends it to ``https://api.deepl.com/v2/translate`` with
    ``Authorization: DeepL-Auth-Key <the tenant's secret>``. The script
    never holds the secret. The bundle's ``network`` must be a host list
    naming each credential's host (``credential_problems``). The installing
    admin approves them with the rest, and a version that adds or changes
    one asks again (``adds_credentials``).

    A credential may instead name a person's Lockbox entry
    (``EntryCredential``): the value is each caller's own, and the bundle
    has no secret for it::

        network:
          hosts: [pypi.org]
        credentials:
          - name: github
            entry: github          # a service the platform's Lockbox templates give a proxy part
            from: person           # each caller's own entry
            access: read           # read | write; write when it names none
            description: "Your GitHub account, to read pull requests"
          - name: google
            entry: google_workspace
            from: person
            scopes_needed:         # optional, for a service people sign in to: what the sign-in must hold
              - https://www.googleapis.com/auth/drive

    An author writes those six keys and nothing else. The service's proxy
    part supplies the rest: its hosts, its header rules, the placeholders a
    CLI needs and what ``read`` admits. Expanding is a pure function of the
    credential as written and that part (``EntryCredential.declared``): this
    module holds no table of parts. The caller that lints or publishes
    passes the parts it knows (``declared_credentials(..., parts=...)``),
    and an entry it has no part for is refused. The catalog records the
    credential expanded (``as_dict``: with ``intercept``, ``hosts``,
    ``rules``, ``env`` and ``levels``), so the part of a later release does
    not change what an installed version reaches. Such a bundle declares ``network`` as a host
    list, which may be empty: the skill's policy is its own hosts and each
    entry credential's (``credentialed_network``).

    A bundle secret that cannot be a header (a database password, a key
    file) may be delivered inside the sandbox instead
    (``DeliveredCredential``), one call at a time::

        credentials:
          - {name: db_password, delivery: env, env: PGPASSWORD}
          - {name: gcp_sa, delivery: file, path_env: GOOGLE_APPLICATION_CREDENTIALS,
             description: "The service account the reports read BigQuery as"}

    ``env`` is the variable that holds the value; ``path_env`` the variable
    that holds the path of a file with the value. Its scripts receive the
    secret, so the install screen flags it (``summary``'s
    ``receives_secret``). It names a declared secret, needs no host list,
    and is never a person's entry: ``delivery`` beside ``entry`` or
    ``from`` is refused.

    ``x-seat: {size_class: medium}`` asks for a larger workspace for the
    bundle's skills: ``small`` (the default), ``medium`` or ``large``
    (``WORKSPACE_SIZE_CLASSES``, the skills row of
    ``motet_sdk.seat_resources``' class table; the platform maps each to
    memory, vCPUs and a ``/scratch`` size). The installing admin approves it with the
    rest, and a version that raises it asks again (``raises_size_class``).

Dependencies:
    - motet_sdk.link.device_home: the host syntax (``check_exec_network_hosts``) and the listed-host rule
      (``host_allowed``)
    - motet_sdk.process.egress_proxy: the name, host and header rules of a credentialed upstream
    - motet_sdk.process.delivered: the delivery kinds and the rule for a delivered secret's variable
    - motet_sdk.entry_rules: the access levels and the ``ProxyPart`` a credential that names an entry expands to
    - motet_sdk.seat_resources: the ``x-seat`` keys and the skills size classes and default

Usage:
    from motet_sdk.exec_config import declared_network, install_network

    declared = declared_network({"network": {"hosts": ["api.deepl.com"]}})   # NetworkPolicy("hosts", ...)
    declared_network({})                                                     # None: the bundle declares none
    policy = install_network(declared, own=False)                            # what a third party's install gets
    policy.widens(NetworkPolicy.none())                                      # True: the admin is asked again
    policy.describe()                                                        # "only api.deepl.com"
    declared_size_class({"x-seat": {"size_class": "medium"}})                # "medium"
    raises_size_class("medium", "small")                                     # True: the admin is asked again
    creds = declared_credentials({"credentials": [{"name": "deepl", "host": "api.deepl.com",
                                                   "header": "Authorization", "scheme": "DeepL-Auth-Key"}]})
    credential_problems(creds, declared, secret_names=["deepl"])              # []: listed host, declared secret
    scopes_problem(["gmail.send"])                                            # "": a scopes_needed list that reads
    adds_credentials(creds, ())                                              # True: the admin is asked again
    (github,) = declared_credentials({"network": {"hosts": []}, "credentials": [
        {"name": "github", "entry": "github", "from": "person", "access": "read"}]},
        parts={"github": github_part})                                       # the parts the caller knows
    github.hosts                                                             # ("api.github.com", ...): its part's
    github.added_hosts(NetworkPolicy("hosts", ("github.com",)))              # its hosts but github.com
    credentialed_network(NetworkPolicy("hosts", ()), (github,)).hosts        # the skill's policy: the part's hosts
    credentials_from_list([github.as_dict()])                                # the catalog's expanded form, read back

Notes:
    - ``declared_network`` raises ``ValueError`` with the cause for a
      value it cannot read; lint reports it, publish refuses it.
    - ``as_dict`` is the catalog's and the wire's form,
      ``{"mode": ..., "hosts": [...]}``; ``from_dict`` reads it back and
      refuses anything else.
    - The catalog records a declared size class as ``exec.size_class`` and
      the credentials as ``exec.credentials`` (``as_dict`` each); a
      credential carries no value anywhere but the link request of a call.
    - ``widens`` compares two policies by what they reach: ``none`` <
      ``hosts`` < ``open``, and a host list widens another when it lists a
      host the other does not cover. An empty host list reaches what
      ``none`` reaches.
    - ``declared_credentials`` reads what an author writes;
      ``credentials_from_list`` reads the catalog's form, where a credential
      that names an entry is expanded.
    - ``declared_credentials`` with no ``parts`` reads bundle secrets'
      upstreams and refuses every credential that names an entry: nothing
      here guesses where an entry may be sent.
    - ``adds_credentials`` counts a delivered secret that the held version
      did not deliver; another variable or a file for a variable does not.
    - ``adds_credentials`` counts, for a credential that names an entry, a
      new rule, host or ``read`` matcher, another entry and a move from
      ``read`` to ``write``. A move to ``read``, a description and
      ``scopes_needed`` do not count.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Any, Callable, ClassVar, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from motet_sdk.bundle_types import TYPE_SKILLS
from motet_sdk.entry_rules import ACCESS_LEVELS, ACCESS_READ, ACCESS_WRITE, ProxyPart
from motet_sdk.link.device_home import check_exec_network_hosts, host_allowed
from motet_sdk.process.delivered import DELIVERIES, DELIVERY_ENV, DELIVERY_FILE, env_name_problem
from motet_sdk.process.egress_proxy import UPSTREAM_NAME, upstream_problem
from motet_sdk.seat_resources import SEAT_KEY, SIZE_CLASS_KEY, TYPE_DEFAULT_SIZE, TYPE_SIZE_CLASSES

NETWORK_KEY = "network"
NETWORK_NONE = "none"
NETWORK_HOSTS = "hosts"
NETWORK_OPEN = "open"
NETWORK_MODES: Tuple[str, ...] = (NETWORK_NONE, NETWORK_HOSTS, NETWORK_OPEN)
MAX_HOSTS = 64
_SHAPE = "network must be none, open, or {hosts: [api.example.com, \"*.example.com\"]}"


@dataclass(frozen=True)
class NetworkPolicy:
    """What a skill's scripts may reach: ``mode`` (none, hosts, open) and, for ``hosts``, the hosts."""

    mode: str
    hosts: Tuple[str, ...] = ()

    @classmethod
    def none(cls) -> "NetworkPolicy":
        return cls(NETWORK_NONE)

    @classmethod
    def open(cls) -> "NetworkPolicy":
        return cls(NETWORK_OPEN)

    @classmethod
    def from_dict(cls, raw: Any, *, allow_empty: bool = False) -> "NetworkPolicy":
        """The catalog's or the wire's ``{"mode", "hosts"}``; ValueError for anything else.

        ``allow_empty`` reads a host list with no hosts, which a catalog
        records for a bundle whose credentials supply every host it reaches.
        """
        if not isinstance(raw, Mapping):
            raise ValueError(f"not a network policy: {raw!r}")
        mode = raw.get("mode")
        if mode == NETWORK_HOSTS:
            return _hosts_policy(raw.get("hosts"), allow_empty=allow_empty)
        if mode in (NETWORK_NONE, NETWORK_OPEN) and not raw.get("hosts"):
            return cls(str(mode))
        raise ValueError(f"not a network policy: {raw!r}")

    def as_dict(self) -> Dict[str, Any]:
        return {"mode": self.mode, "hosts": list(self.hosts)}

    def widens(self, other: "NetworkPolicy") -> bool:
        """Whether this policy reaches something ``other`` does not."""
        mine, theirs = self._rank(), other._rank()
        if mine != theirs:
            return mine > theirs
        if self.mode != NETWORK_HOSTS:
            return False
        return any(not _covered(entry, other.hosts) for entry in self.hosts)

    def _rank(self) -> int:
        """Where the policy stands among the modes; a host list with no hosts reaches what ``none`` reaches."""
        if self.mode == NETWORK_HOSTS and not self.hosts:
            return NETWORK_MODES.index(NETWORK_NONE)
        return NETWORK_MODES.index(self.mode)

    def describe(self) -> str:
        """The policy in the admin's and the person's words."""
        if self.mode == NETWORK_OPEN:
            return "the internet"
        if self.mode == NETWORK_HOSTS:
            return "only " + ", ".join(self.hosts) if self.hosts else "no host of its own"
        return "no network"


def _covered(entry: str, listed: Tuple[str, ...]) -> bool:
    """Whether every host ``entry`` admits is admitted by ``listed`` too."""
    if entry in listed:
        return True
    if entry.startswith("*."):
        # *.a.example.com is covered by *.example.com, never by a plain name.
        return any(other.startswith("*.") and entry[1:].endswith(other[1:]) for other in listed)
    return host_allowed(entry, listed)


def _hosts_policy(raw: Any, *, allow_empty: bool = False) -> NetworkPolicy:
    if allow_empty and isinstance(raw, (list, tuple)) and not raw:
        return NetworkPolicy(NETWORK_HOSTS, ())
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("network hosts must be a non-empty list of host names; use network: none for no network")
    if len(raw) > MAX_HOSTS:
        raise ValueError(f"network lists {len(raw)} hosts; at most {MAX_HOSTS}")
    return NetworkPolicy(NETWORK_HOSTS, tuple(check_exec_network_hosts(raw)))


def declared_network(exec_config: Mapping[str, Any]) -> Optional[NetworkPolicy]:
    """The ``network`` a ``config/exec.yaml`` declares, or None when it declares none; ValueError with the cause.

    A host list may be empty only beside a credential that names an entry,
    whose service supplies its hosts.
    """
    if NETWORK_KEY not in exec_config or exec_config.get(NETWORK_KEY) is None:
        return None
    raw = exec_config[NETWORK_KEY]
    if raw in (NETWORK_NONE, NETWORK_OPEN):
        return NetworkPolicy(str(raw))
    if isinstance(raw, Mapping):
        if set(raw) != {NETWORK_HOSTS}:
            raise ValueError(_SHAPE)
        return _hosts_policy(raw[NETWORK_HOSTS], allow_empty=_names_an_entry(exec_config.get(CREDENTIALS_KEY)))
    raise ValueError(_SHAPE)


def _names_an_entry(credentials: Any) -> bool:
    """Whether a ``credentials`` list, as written, has a credential that names an entry."""
    return isinstance(credentials, (list, tuple)) and any(
        isinstance(row, Mapping) and ENTRY_KEY in row for row in credentials)


# The workspace size classes a skills bundle may ask for, smallest first, and its default (seat_resources'
# table); the platform's seat roles give each its memory, vCPUs and /scratch size.
WORKSPACE_SIZE_CLASSES: Tuple[str, ...] = TYPE_SIZE_CLASSES[TYPE_SKILLS]
DEFAULT_SKILL_SIZE_CLASS = TYPE_DEFAULT_SIZE[TYPE_SKILLS]


def declared_size_class(exec_config: Mapping[str, Any]) -> Optional[str]:
    """The ``x-seat.size_class`` a ``config/exec.yaml`` asks for, or None when it asks none; ValueError with the cause."""
    seat = exec_config.get(SEAT_KEY)
    if seat is None:
        return None
    if not isinstance(seat, Mapping) or set(seat) - {SIZE_CLASS_KEY}:
        raise ValueError(f"{SEAT_KEY} takes only {SIZE_CLASS_KEY}, e.g. {{size_class: medium}}")
    raw = seat.get(SIZE_CLASS_KEY)
    if raw is None:
        return None
    if raw not in WORKSPACE_SIZE_CLASSES:
        raise ValueError(f"{SEAT_KEY}.{SIZE_CLASS_KEY} must be one of {', '.join(WORKSPACE_SIZE_CLASSES)}, not {raw!r}")
    return str(raw)


def raises_size_class(offered: str, held: str) -> bool:
    """Whether a version's workspace size class is larger than the one a tenant runs."""
    rank = WORKSPACE_SIZE_CLASSES.index
    return rank(offered) > rank(held)


CREDENTIALS_KEY = "credentials"
MAX_CREDENTIALS = 16
_CREDENTIAL_KEYS = frozenset({"name", "host", "header", "scheme"})
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,31}")
_CREDENTIALS_SHAPE = ("credentials is a list of {name, host, header, scheme}, "
                      "{name, entry, from: person, access, scopes_needed, description} or "
                      "{name, delivery: env, env, description} / {name, delivery: file, path_env, description}")

ENTRY_KEY = "entry"
FROM_KEY = "from"
#: Whose entry a credential that names one uses: each caller's own. The only value.
FROM_PERSON = "person"
MAX_SCOPES = 32
MAX_SCOPE_LENGTH = 256
MAX_DESCRIPTION_LENGTH = 200
#: What an author writes on a credential that names an entry.
_ENTRY_AUTHOR_KEYS = frozenset({"name", ENTRY_KEY, FROM_KEY, "access", "scopes_needed", "description"})
#: What the entry's service supplies. An author writes none of them; the catalog records the first five.
_ENTRY_PART_KEYS: Tuple[str, ...] = ("intercept", "hosts", "rules", "env", "levels", "host", "header", "scheme",
                                     "delivery")
_ENTRY_CATALOG_KEYS = _ENTRY_AUTHOR_KEYS | frozenset(_ENTRY_PART_KEYS[:5])
_SCOPE = re.compile(r"[\x21-\x7e]+")


@dataclass(frozen=True)
class UpstreamCredential:
    """A credentialed upstream: the bundle secret ``name``, sent to ``host`` only, as ``header: [scheme ]<value>``."""

    name: str
    host: str
    header: str
    scheme: str = ""

    #: A script reaches it only through ``$MOTET_UPSTREAM_<NAME>``; the proxy ends no TLS for it.
    intercept: ClassVar[bool] = False

    @classmethod
    def from_dict(cls, raw: Any) -> "UpstreamCredential":
        """One ``{name, host, header, scheme}``; ValueError with the cause for anything else."""
        if not isinstance(raw, Mapping) or set(raw) - _CREDENTIAL_KEYS:
            raise ValueError(_CREDENTIALS_SHAPE)
        name, host, header = raw.get("name"), raw.get("host"), raw.get("header")
        scheme = raw.get("scheme") or ""
        problem = upstream_problem(name, host, header)
        if problem:
            raise ValueError(problem)
        if scheme and (not isinstance(scheme, str) or not _SCHEME.fullmatch(scheme)):
            raise ValueError(f"credential {name}: scheme {scheme!r} is one word (Bearer, DeepL-Auth-Key)")
        return cls(str(name), str(host), str(header), str(scheme))

    def as_dict(self) -> Dict[str, str]:
        return {"name": self.name, "host": self.host, "header": self.header, "scheme": self.scheme}

    def summary(self) -> Dict[str, Any]:
        """What a screen and a tool answer show of it: all of it."""
        return dict(self.as_dict())

    def header_value(self, secret: str) -> str:
        """The header's value for ``secret``: the scheme, a space and the secret, or the secret alone."""
        return f"{self.scheme} {secret}" if self.scheme else secret

    def describe(self) -> str:
        """The credential in the admin's and the person's words."""
        return f"{self.host} with the secret {self.name} (in {self.header})"


DELIVERY_KEY = "delivery"
#: The key that names the variable a delivered secret is given in: the value itself, or the file's path.
_DELIVERY_VARIABLE = {DELIVERY_ENV: "env", DELIVERY_FILE: "path_env"}


@dataclass(frozen=True)
class DeliveredCredential:
    """The bundle secret ``name`` delivered inside the sandbox, for one call at a time.

    ``delivery: env`` sets the variable ``env`` to the value; ``delivery:
    file`` writes the value to a file in memory and sets ``env`` to its path
    (written ``path_env``). For a secret that cannot be a header (a database
    password, a key file). Its scripts receive the secret, so the install
    screen flags it; a person's entry is never delivered.
    """

    name: str
    delivery: str
    env: str
    description: str = ""

    #: The proxy plays no part: the value is in the call's environment or a file of the call's own.
    intercept: ClassVar[bool] = False

    @classmethod
    def from_dict(cls, raw: Any) -> "DeliveredCredential":
        """One ``{name, delivery, env | path_env, description}``, as written and as the catalog records it;
        ValueError with the cause for anything else."""
        if not isinstance(raw, Mapping):
            raise ValueError(_CREDENTIALS_SHAPE)
        name, delivery = raw.get("name"), raw.get(DELIVERY_KEY)
        if not isinstance(name, str) or not UPSTREAM_NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not a credential name (lowercase letters, digits and _, at most 64)")
        if FROM_KEY in raw or ENTRY_KEY in raw:
            raise ValueError(f"credential {name}: a person's entry is never delivered inside the sandbox; delivery "
                             "is for the bundle's own secret")
        if delivery not in DELIVERIES:
            raise ValueError(f"credential {name}: delivery is env or file, not {delivery!r}")
        variable_key = _DELIVERY_VARIABLE[str(delivery)]
        extra = sorted(set(raw) - {"name", DELIVERY_KEY, variable_key, "description"})
        if extra:
            raise ValueError(f"credential {name}: delivery: {delivery} takes name, {variable_key} and description; "
                             f"not {', '.join(extra)}")
        variable = raw.get(variable_key)
        if variable is None:
            raise ValueError(f"credential {name}: name the variable its scripts read "
                             f"({variable_key}: {'PGPASSWORD' if delivery == DELIVERY_ENV else 'GOOGLE_APPLICATION_CREDENTIALS'})")
        problem = env_name_problem(variable)
        if problem:
            raise ValueError(f"credential {name}: {variable_key} {problem}")
        description = raw.get("description")
        description = "" if description is None else description
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LENGTH or "\n" in description:
            raise ValueError(f"credential {name}: description is one line of at most {MAX_DESCRIPTION_LENGTH} characters")
        return cls(name=name, delivery=str(delivery), env=str(variable), description=description.strip())

    def as_dict(self) -> Dict[str, Any]:
        """The catalog's form, which is what the author wrote."""
        return {"name": self.name, DELIVERY_KEY: self.delivery, _DELIVERY_VARIABLE[self.delivery]: self.env,
                "description": self.description}

    def summary(self) -> Dict[str, Any]:
        """What a screen and a tool answer show of it: all of it, and that its scripts receive the secret."""
        return {**self.as_dict(), "receives_secret": True}

    def describe(self) -> str:
        """The credential in the admin's and the person's words."""
        if self.delivery == DELIVERY_FILE:
            return f"the secret {self.name} as a file whose path is in ${self.env}, for each command"
        return f"the secret {self.name} in ${self.env}, for each command"


@dataclass(frozen=True)
class EntryCredential:
    """A credential that names a person's Lockbox entry: each caller's own ``entry``, at ``access``.

    ``part`` is where that entry may be used (its hosts, header rules,
    placeholders and what ``read`` admits), as the catalog recorded it at
    publish. The workspace's proxy adds the value; a script never holds it.
    """

    name: str
    entry: str
    part: ProxyPart
    access: str = ACCESS_WRITE
    scopes_needed: Tuple[str, ...] = ()
    description: str = ""

    #: The proxy ends the TLS for the part's rule hosts itself and sets the header there.
    intercept: ClassVar[bool] = True
    source: ClassVar[str] = FROM_PERSON

    @property
    def hosts(self) -> Tuple[str, ...]:
        """Every host the entry's service needs; the skill's policy gains them."""
        return self.part.hosts

    @property
    def rule_hosts(self) -> Tuple[str, ...]:
        """The hosts a request carries the person's credential to."""
        return tuple(rule.host for rule in self.part.rules)

    @classmethod
    def declared(cls, raw: Any, part: Optional[ProxyPart], *, known: Iterable[str] = ()) -> "EntryCredential":
        """What an author writes, expanded from ``part``, the proxy part of the entry it names.

        A pure function of the two: nothing is looked up. ``part`` is None
        when the caller has no part for the entry, which is refused;
        ``known`` names the entries it has parts for, for that message.
        ValueError with the cause.
        """
        name, entry = _entry_names(raw)
        if DELIVERY_KEY in raw:
            raise ValueError(f"credential {name}: a person's entry is never delivered inside the sandbox; remove "
                             f"delivery (the workspace's proxy adds the {entry} credential, and the scripts never "
                             "hold it)")
        written = [key for key in _ENTRY_PART_KEYS if key in raw]
        if written:
            raise ValueError(f"credential {name}: {', '.join(written)} cannot be written on a credential that names "
                             f"an entry; the {entry} service sets where and how it is sent")
        if set(raw) - _ENTRY_AUTHOR_KEYS:
            raise ValueError(_CREDENTIALS_SHAPE)
        if part is None:
            names = sorted(known)
            raise ValueError(f"credential {name}: {entry!r} is not a service a workspace can use a person's entry "
                             f"for{' (one of: ' + ', '.join(names) + ')' if names else ''}")
        if part.entry != entry:
            raise ValueError(f"credential {name}: it names the entry {entry}, and the proxy part given is "
                             f"the entry {part.entry}'s")
        # The words a screen says an entry reaches are the service's today, not part of what a version records.
        return cls(name=name, entry=entry, part=replace(part, reaches=""), **_entry_choices(name, raw))

    @classmethod
    def from_dict(cls, raw: Any) -> "EntryCredential":
        """The catalog's expanded form (``as_dict``); ValueError with the cause for anything else."""
        name, entry = _entry_names(raw)
        if set(raw) - _ENTRY_CATALOG_KEYS:
            raise ValueError(_CREDENTIALS_SHAPE)
        if raw.get("intercept") is not True:
            raise ValueError(f"credential {name}: a credential that names an entry is recorded with intercept: true")
        try:
            part = ProxyPart.from_dict({"entry": entry, "hosts": raw.get("hosts"), "rules": raw.get("rules"),
                                        "env": raw.get("env"), "levels": raw.get("levels")})
        except ValueError as exc:
            raise ValueError(f"credential {name}: {exc}") from None
        return cls(name=name, entry=entry, part=part, **_entry_choices(name, raw))

    def as_dict(self) -> Dict[str, Any]:
        """The catalog's form: what the author wrote and the part it expanded to."""
        part = self.part.as_dict()
        return {"name": self.name, ENTRY_KEY: self.entry, FROM_KEY: self.source, "access": self.access,
                "scopes_needed": list(self.scopes_needed), "description": self.description,
                "intercept": self.intercept, "hosts": part["hosts"], "rules": part["rules"], "env": part["env"],
                "levels": part["levels"]}

    def summary(self) -> Dict[str, Any]:
        """What a screen and a tool answer show of it: whose entry, the level and the hosts, never the rules.

        ``rule_hosts`` are the hosts a request carries the credential to;
        ``hosts`` are all the hosts the service needs.
        """
        return {"name": self.name, ENTRY_KEY: self.entry, FROM_KEY: self.source, "access": self.access,
                "scopes_needed": list(self.scopes_needed), "description": self.description,
                "intercept": self.intercept, "hosts": list(self.hosts), "rule_hosts": list(self.rule_hosts)}

    def added_hosts(self, own: "NetworkPolicy") -> Tuple[str, ...]:
        """The hosts this credential adds to a skill's ``own`` host list: its service's that the list does not cover."""
        if own.mode != NETWORK_HOSTS:
            return ()
        return tuple(host for host in self.hosts if not _covered(host, own.hosts))

    def describe(self) -> str:
        """The credential in the admin's and the person's words."""
        level = "to read" if self.access == ACCESS_READ else "to read and change"
        return f"{_and(self.rule_hosts)} as each person, with their own {self.entry} entry, {level}"

    def reaches_more_than(self, held: "EntryCredential") -> bool:
        """Whether this credential sends an entry somewhere, or lets it do something, that ``held`` does not."""
        if self.entry != held.entry or self.intercept != held.intercept:
            return True
        if self.access == ACCESS_WRITE and held.access != ACCESS_WRITE:
            return True
        if any(rule not in held.part.rules for rule in self.part.rules):
            return True
        if any(matcher not in held.part.read for matcher in self.part.read):
            return True
        return any(not _covered(host, held.hosts) for host in self.hosts)


#: A credential of a skills bundle: the bundle's own secret (sent as a header, or delivered into the sandbox), or
#: each person's Lockbox entry.
Credential = Union[UpstreamCredential, EntryCredential, DeliveredCredential]


def _and(names: Iterable[str]) -> str:
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _entry_names(raw: Any) -> Tuple[str, str]:
    """The ``name`` and ``entry`` of a credential that names an entry; ValueError with the cause."""
    if not isinstance(raw, Mapping):
        raise ValueError(_CREDENTIALS_SHAPE)
    name, entry = raw.get("name"), raw.get(ENTRY_KEY)
    if not isinstance(name, str) or not UPSTREAM_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a credential name (lowercase letters, digits and _, at most 64)")
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError(f"credential {name}: entry names a Lockbox service by its id (github)")
    return name, entry.strip()


def scopes_problem(scopes: Any) -> str:
    """What is wrong with a ``scopes_needed`` list, "" when nothing is: at most ``MAX_SCOPES`` scopes, each once,
    each text with no spaces of at most ``MAX_SCOPE_LENGTH`` characters. A credential that names an entry and a
    tools bundle's ``permissions.entries`` mapping are held to the same rule."""
    if not isinstance(scopes, (list, tuple)) or len(scopes) > MAX_SCOPES or len(set(map(str, scopes))) != len(scopes):
        return f"scopes_needed is a list of at most {MAX_SCOPES} scopes, each once"
    for scope in scopes:
        if not isinstance(scope, str) or len(scope) > MAX_SCOPE_LENGTH or not _SCOPE.fullmatch(scope):
            return f"{scope!r} is not a scope (text with no spaces, at most {MAX_SCOPE_LENGTH} characters)"
    return ""


def _entry_choices(name: str, raw: Mapping[str, Any]) -> Dict[str, Any]:
    """``access``, ``scopes_needed`` and ``description`` of a credential that names an entry, and its ``from``."""
    if raw.get(FROM_KEY) != FROM_PERSON:
        raise ValueError(f"credential {name}: from must be {FROM_PERSON} (each caller's own entry), "
                         f"not {raw.get(FROM_KEY)!r}")
    access = raw.get("access", ACCESS_WRITE)
    if access not in ACCESS_LEVELS:
        raise ValueError(f"credential {name}: access must be one of {', '.join(ACCESS_LEVELS)}, not {access!r}")
    scopes = raw.get("scopes_needed")
    scopes = [] if scopes is None else scopes
    problem = scopes_problem(scopes)
    if problem:
        raise ValueError(f"credential {name}: {problem}")
    description = raw.get("description")
    description = "" if description is None else description
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LENGTH or "\n" in description:
        raise ValueError(f"credential {name}: description is one line of at most {MAX_DESCRIPTION_LENGTH} characters")
    return {"access": str(access), "scopes_needed": tuple(scopes), "description": description.strip()}


def _credentials(raw: Any, read_entry: Callable[[Any], EntryCredential]) -> Tuple[Credential, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(_CREDENTIALS_SHAPE)
    if len(raw) > MAX_CREDENTIALS:
        raise ValueError(f"credentials lists {len(raw)}; at most {MAX_CREDENTIALS}")
    out: Tuple[Credential, ...] = tuple(_read_credential(row, read_entry) for row in raw)
    names = [c.name for c in out]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"credentials names {', '.join(twice)} more than once")
    entries = [c.entry for c in out if isinstance(c, EntryCredential)]
    twice = sorted({e for e in entries if entries.count(e) > 1})
    if twice:
        raise ValueError(f"credentials names the entry {', '.join(twice)} more than once; one credential per entry")
    return out


def _read_credential(row: Any, read_entry: Callable[[Any], EntryCredential]) -> Credential:
    """One row: a credential that names an entry, a delivered bundle secret, or a bundle secret's upstream."""
    if isinstance(row, Mapping) and ENTRY_KEY in row:
        return read_entry(row)
    if isinstance(row, Mapping) and DELIVERY_KEY in row:
        return DeliveredCredential.from_dict(row)
    return UpstreamCredential.from_dict(row)


def credentials_from_list(raw: Any) -> Tuple[Credential, ...]:
    """The catalog's ``exec.credentials``, names once; ValueError with the cause.

    ``{name, host, header, scheme}`` is a bundle secret's upstream; a row
    with ``entry`` is a credential that names a person's entry, expanded.
    """
    return _credentials(raw, EntryCredential.from_dict)


def declared_credentials(exec_config: Mapping[str, Any], *,
                         parts: Optional[Mapping[str, ProxyPart]] = None) -> Tuple[Credential, ...]:
    """The ``credentials`` a ``config/exec.yaml`` declares, () when none; ValueError with the cause.

    ``parts`` are the proxy parts the caller knows, by entry id. A
    credential that names an entry is expanded from the part given for it
    (``EntryCredential.declared``) and refused when there is none; with no
    ``parts`` every such credential is refused.
    """
    known: Mapping[str, ProxyPart] = parts if parts is not None else {}

    def read_entry(row: Any) -> EntryCredential:
        entry = row.get(ENTRY_KEY)
        part = known.get(entry.strip()) if isinstance(entry, str) else None
        return EntryCredential.declared(row, part, known=known)

    return _credentials(exec_config.get(CREDENTIALS_KEY), read_entry)


def credentialed_network(network: NetworkPolicy, credentials: Iterable[Credential]) -> NetworkPolicy:
    """The policy a skill runs: its own host list and the hosts of each credential that names an entry.

    Only a host list gains them. ``none`` and ``open`` are returned as
    they are; lint refuses either beside such a credential.
    """
    if network.mode != NETWORK_HOSTS:
        return network
    hosts = list(network.hosts)
    for credential in credentials:
        if isinstance(credential, EntryCredential):
            hosts.extend(host for host in credential.hosts if host not in hosts)
    return NetworkPolicy(NETWORK_HOSTS, tuple(hosts))


def credential_problems(credentials: Iterable[Credential], network: Optional[NetworkPolicy], *,
                        secret_names: Iterable[str]) -> List[str]:
    """What keeps declared ``credentials`` from working with the declared ``network`` and the manifest's secrets."""
    credentials = tuple(credentials)
    if not credentials:
        return []
    declared = set(secret_names)
    problems = [f"credential {credential.name}: declare it under secrets: in manifest.yaml, so an admin can set "
                "its value" for credential in credentials
                if isinstance(credential, DeliveredCredential) and credential.name not in declared]
    variables = [credential.env for credential in credentials if isinstance(credential, DeliveredCredential)]
    twice = sorted({v for v in variables if variables.count(v) > 1})
    if twice:
        problems.append(f"credentials deliver more than one secret in {', '.join(twice)}; one variable each")
    # A delivered secret needs no proxy, so no host list.
    credentials = tuple(credential for credential in credentials if not isinstance(credential, DeliveredCredential))
    if not credentials:
        return problems
    if network is None or network.mode != NETWORK_HOSTS:
        if all(isinstance(credential, EntryCredential) for credential in credentials):
            return [*problems, "credentials need network: {hosts: [...]} (an empty list will do: a credential that "
                    "names an entry adds its service's hosts); the proxy that adds the header serves a host list only"]
        return [*problems, "credentials need network: {hosts: [...]} naming each credential's host; the proxy that "
                "adds the header serves a host list only"]
    for credential in credentials:
        if not isinstance(credential, UpstreamCredential):
            continue  # an entry's hosts are its service's, and its value is each person's: no secret to declare
        if not host_allowed(credential.host, network.hosts):
            problems.append(f"credential {credential.name}: {credential.host} is not one of network's hosts")
        if credential.name not in declared:
            problems.append(f"credential {credential.name}: declare it under secrets: in manifest.yaml, "
                            "so an admin can set its value")
    reached = len(credentialed_network(network, credentials).hosts)
    if reached > MAX_HOSTS:
        problems.append(f"network's hosts and the credentials' hosts together list {reached}; at most {MAX_HOSTS}")
    return problems


def adds_credentials(offered: Iterable[Credential], held: Iterable[Credential]) -> bool:
    """Whether a version sends a credential somewhere, or lets one do something, that the one a tenant runs does not.

    A new credential; a bundle secret's upstream that changed; a credential
    that names another entry, or whose entry gained a rule, a host or a
    ``read`` matcher, or that moved from ``read`` to ``write``.
    """
    kept = {credential.name: credential for credential in held}
    return any(_adds(credential, kept.get(credential.name)) for credential in offered)


def _adds(offered: Credential, held: Optional[Credential]) -> bool:
    if held is None:
        return True
    if isinstance(offered, DeliveredCredential):
        # Its scripts receive a secret the held version only sent as a header: that is the change to approve. Another
        # variable, a file for a variable or a description is not.
        return not isinstance(held, DeliveredCredential)
    if isinstance(offered, EntryCredential):
        return not isinstance(held, EntryCredential) or offered.reaches_more_than(held)
    return offered != held


def install_network(declared: Optional[NetworkPolicy], *, own: bool) -> NetworkPolicy:
    """The policy an install runs: the declared one, else ``open`` for the tenant's own bundle and ``none`` for another publisher's."""
    if declared is not None:
        return declared
    return NetworkPolicy.open() if own else NetworkPolicy.none()


__all__ = [
    "CREDENTIALS_KEY", "Credential", "DEFAULT_SKILL_SIZE_CLASS", "DELIVERY_KEY", "DeliveredCredential", "ENTRY_KEY", "EntryCredential", "FROM_KEY",
    "FROM_PERSON", "MAX_CREDENTIALS", "MAX_HOSTS", "NETWORK_HOSTS", "NETWORK_KEY", "NETWORK_MODES", "NETWORK_NONE",
    "NETWORK_OPEN", "NetworkPolicy", "SEAT_KEY", "SIZE_CLASS_KEY", "UpstreamCredential", "WORKSPACE_SIZE_CLASSES",
    "adds_credentials", "credential_problems", "credentialed_network", "credentials_from_list",
    "declared_credentials", "declared_network", "declared_size_class", "install_network", "raises_size_class",
    "scopes_problem",
]
