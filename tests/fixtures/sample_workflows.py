"""
Motet - Sample Workflows Test Fixture

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Registers the sample workflows in ``tests/fixtures/workflows`` (one
    folder per namespace) in the WorkflowRegistry under their namespaced
    ids, as a tenant that installed a bundle with them sees them:
    ``playwright.navigate_screenshot`` (a browser workflow under a child
    conversation), ``google_workspace.web_to_workspace`` and
    ``google_workspace.research_to_sheets`` (transform steps between MCP
    calls). Tests of the workflow engine and of tool discovery use them.

Dependencies:
    - motet.core.workflow: Workflow, WorkflowRegistry
    - PyYAML: the workflow files

Usage:
    from tests.fixtures.sample_workflows import register_sample_workflows
    register_sample_workflows()   # {"playwright.navigate_screenshot": Workflow, ...}
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml

WORKFLOWS = Path(__file__).resolve().parent / "workflows"


def register_sample_workflows() -> Dict[str, Any]:
    """Register every sample workflow; their ids to the registered workflows."""
    from motet.core.workflow import Workflow, WorkflowRegistry

    registered: Dict[str, Any] = {}
    for folder in sorted(p for p in WORKFLOWS.iterdir() if p.is_dir()):
        for path in sorted(folder.glob("*.yaml")):
            raw = yaml.safe_load(path.read_text()) or {}
            raw["workflow_id"] = f"{folder.name}.{raw.get('workflow_id') or path.stem}"
            workflow = Workflow.from_dict(raw)
            WorkflowRegistry.register(workflow)
            registered[workflow.workflow_id] = workflow
    return registered
