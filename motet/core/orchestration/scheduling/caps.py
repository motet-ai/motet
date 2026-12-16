"""
Motet - Schedule caps: how many schedules a person and an organization may have

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A person may have at most ``DEFAULT_PER_PERSON`` (50) schedules that can
    still fire (active or paused), and an organization at most
    ``DEFAULT_PER_ORGANIZATION`` (2,000). A bundle's declared schedules
    (``schedules/*.yaml``, one per name per install) are not counted.

    The operator's plan for an organization may set other caps
    (``schedules_per_person``, ``schedules_per_organization`` on its domain
    record, ``TenantDomainRegistry.set_plan``); the organization's tenant
    admin may lower either, down to zero, never above the plan
    (``set_schedule_limits``). ``caps`` is what applies; ``check`` refuses
    a create that would pass either, naming the count and the cap.

Dependencies:
    - motet.core.tenancy.tenant_domains: the organization's domain record (plan and limits)
    - motet.core.orchestration.scheduling.storage: ``count_live`` (the schedules that count)

Usage:
    from motet.core.orchestration.scheduling.caps import ScheduleCapReached, caps, check

    caps(domain)                       # ScheduleCaps(per_person=50, per_organization=2000, ...)
    check("acme", "ada", storage)      # raises ScheduleCapReached when either is full

Notes:
    - ``ScheduledCommandManager.schedule_command`` calls ``check`` for every
      schedule it stores but a bundle's declared ones, so every create
      surface (the API, ``core.schedule_command``, ``motet.schedules.create``,
      the CLI) is held to it.
    - Two creates at once may each see room for one: the count is read, not
      reserved, so a cap can be passed by the creates in flight together.
    - A domain record that cannot be read refuses the create
      (``TenantDomainLookupFailed``); an organization with no domain record
      gets the platform's caps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Tuple

DEFAULT_PER_PERSON = 50
DEFAULT_PER_ORGANIZATION = 2000


class ScheduleCapReached(ValueError):
    """A create would give a person or the organization more schedules than its cap."""


@dataclass(frozen=True)
class ScheduleCaps:
    """The caps that apply, the plan's, and the admin's lower limits (None when unset)."""

    per_person: int
    per_organization: int
    plan_per_person: int
    plan_per_organization: int
    limit_per_person: Optional[int] = None
    limit_per_organization: Optional[int] = None


def plan_caps(domain: Any) -> Tuple[int, int]:
    """(per person, per organization) the operator's plan gives: its own, else the platform's."""
    person = int(getattr(domain, "schedules_per_person", 0) or 0) if domain is not None else 0
    organization = int(getattr(domain, "schedules_per_organization", 0) or 0) if domain is not None else 0
    return person or DEFAULT_PER_PERSON, organization or DEFAULT_PER_ORGANIZATION


def caps(domain: Any) -> ScheduleCaps:
    """What applies to an organization with this domain record (None: the platform's caps)."""
    person, organization = plan_caps(domain)
    limit_person = getattr(domain, "schedules_per_person_limit", None) if domain is not None else None
    limit_organization = getattr(domain, "schedules_per_organization_limit", None) if domain is not None else None
    return ScheduleCaps(
        per_person=min(person, limit_person) if limit_person is not None else person,
        per_organization=min(organization, limit_organization) if limit_organization is not None else organization,
        plan_per_person=person, plan_per_organization=organization,
        limit_per_person=limit_person, limit_per_organization=limit_organization)


def check(tenant_id: str, owner: Optional[str], storage: Any) -> None:
    """Refuse (``ScheduleCapReached``) a new schedule of ``owner`` in ``tenant_id`` past either cap."""
    from motet.core.tenancy.tenant_domains import get_tenant_domain_or_raise

    applies = caps(get_tenant_domain_or_raise(tenant_id))
    in_organization = storage.count_live(tenant_id)
    if in_organization >= applies.per_organization:
        raise ScheduleCapReached(
            f"this organization has {in_organization} schedules that can still run, its most "
            f"({applies.per_organization}): delete one, or ask an admin")
    mine = storage.count_live(tenant_id, created_by=owner or "")
    if mine >= applies.per_person:
        raise ScheduleCapReached(
            f"{owner or 'this principal'} has {mine} schedules that can still run, the most a person may have here "
            f"({applies.per_person}): delete one first")


__all__ = ["DEFAULT_PER_ORGANIZATION", "DEFAULT_PER_PERSON", "ScheduleCapReached", "ScheduleCaps", "caps", "check",
           "plan_caps"]
