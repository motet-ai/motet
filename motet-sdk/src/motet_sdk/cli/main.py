"""
Motet - CLI Main Entry Point

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Main entry point for the Motet CLI.
    Registers all CLI groups and provides a unified interface.

Dependencies:
    - click: CLI framework
    - All CLI modules (commands, chat, models, tools, memories, etc.)

Usage:
    motet version                      # Stack Motet versions (API + workers + siblings)
    motet command list                 # Command management (list/info/run)
    motet chat --message "Hello"       # Chat with AI
    motet models --provider openai     # List models
    motet tools call --name <tool>     # Execute tools
    motet skills list                  # List installed Agent Skills
    motet memories list                # Your memory facts and the project's
    motet memories remember --text ".." # Remember a fact
    motet traces list                  # List traces
    motet org use acme                 # The organization commands act in
    motet --org demo-org memories list # One command in another organization

Notes:
    - The root group is ``MotetGroup`` (``_output``): every command exits
      non-zero on failure, and with ``--json`` prints its failure as
      ``{"ok": false, "error": {...}}`` on stdout
    - Unified CLI structure aligned with API organization
    - All operations are grouped by domain
    - Product CLIs (e.g. app-builder) are separate packages — see
      docs/developer_onboarding/extending-the-cli.md
"""

from typing import Optional

import click

from motet_sdk._version import get_version

# Configure logging before any group module loads
from . import _logging  # noqa: F401 - configure logging before other imports
from ._output import MotetGroup

# Import all CLI groups using relative imports within motet_sdk.cli
from .commands import commands_group
from .deploy import deploy_group
from .bundle import bundle_group
from .chat import chat_command
from .models import models_group
from .tools import tools_group
from .skills import skills_group
from .memories import memories_group
from .traces import traces_group
from .service_accounts import service_account_group
from .artifacts import artifacts_group
from .schedules import schedules_group
from .vault import vault_group
from .workers import workers_group
from .workflows import workflows_group
from .conversations import conversations_group
from .events import events_group
from .identity import identity_group
from .org import org_group
from .cost import cost_group
from .providers import providers_group
from .model_endpoints import model_endpoints_group
from .auth import auth_group
from .setup import setup_group
from .debug import debug_group
from .local import local_group
from .agents import agents_group
from .audit import audit_group
from .cases import cases_group
from .support import support_group
from .tool_policy import approvals_group, tool_policy_group
from .action_record import action_record_group
from .checks import checks_group
from .privacy import privacy_group
from .grants import grants_group
from .health import health_group
from .people import people_command
from .services import services_command
from .mcp import mcp_group
from .lockbox import lockbox_group
from .docs import docs_group
from .device import device_group
from .tenants import tenants_group
from .seats import seats_group
from .logs import logs_command
from .handlers import handlers_group
from .webhooks import webhooks_group
from .surfaces import surfaces_group
from .identity_providers import identity_providers_group
from .tasks import tasks_group
from .version import version_command


@click.group("motet", cls=MotetGroup)
@click.version_option(version=get_version(), prog_name="motet")
@click.option("--org", "org", default=None, metavar="ORG",
              help="The organization this command acts in (X-Motet-Organization); default: MOTET_ORGANIZATION, "
                   "else 'motet org use'.")
def main_group(org: Optional[str]) -> None:
    """Motet - Distributed AI Command & Control."""
    pass


# Register all CLI groups and commands
main_group.add_command(commands_group)
main_group.add_command(deploy_group)
main_group.add_command(bundle_group)
main_group.add_command(chat_command)
main_group.add_command(models_group)
main_group.add_command(tools_group)
main_group.add_command(skills_group)
main_group.add_command(memories_group)
main_group.add_command(traces_group)
main_group.add_command(service_account_group)
main_group.add_command(artifacts_group)
main_group.add_command(schedules_group)
main_group.add_command(vault_group)
main_group.add_command(workers_group)
main_group.add_command(workflows_group)
main_group.add_command(conversations_group)
main_group.add_command(events_group)
main_group.add_command(identity_group)
main_group.add_command(org_group)
main_group.add_command(cost_group)
main_group.add_command(providers_group)
main_group.add_command(model_endpoints_group)
main_group.add_command(auth_group)
main_group.add_command(setup_group)
main_group.add_command(debug_group)
main_group.add_command(local_group)
main_group.add_command(agents_group)
main_group.add_command(audit_group)
main_group.add_command(cases_group)
main_group.add_command(support_group)
main_group.add_command(tool_policy_group)
main_group.add_command(action_record_group)
main_group.add_command(checks_group)
main_group.add_command(approvals_group)
main_group.add_command(privacy_group)
main_group.add_command(grants_group)
main_group.add_command(health_group)
main_group.add_command(people_command)
main_group.add_command(services_command)
main_group.add_command(mcp_group)
main_group.add_command(lockbox_group)
main_group.add_command(docs_group)
main_group.add_command(device_group)
main_group.add_command(tenants_group)
main_group.add_command(seats_group)
main_group.add_command(logs_command)
main_group.add_command(handlers_group)
main_group.add_command(webhooks_group)
main_group.add_command(surfaces_group)
main_group.add_command(identity_providers_group)
main_group.add_command(tasks_group)
main_group.add_command(version_command)


if __name__ == "__main__":
    main_group()

