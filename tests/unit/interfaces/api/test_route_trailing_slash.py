"""
Motet - A path routed with and without its trailing slash takes the same methods

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    When a router registers both ``/things`` and ``/things/``, a method
    routed at only one of them answers 405 at the other, because the path
    matches and so the framework never redirects. This walks every router
    in ``motet.interfaces.api.v1`` and fails on such a pair.

Dependencies:
    - motet.interfaces.api.v1: every module's APIRouter objects
    - fastapi.APIRouter: the routes and their methods

Usage:
    pytest tests/unit/interfaces/api/test_route_trailing_slash.py -q

Notes:
    - A path routed in one form only is fine: the other form redirects to it.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections import defaultdict
from typing import Dict, List, Set, Tuple

from fastapi import APIRouter

import motet.interfaces.api.v1 as v1

_IMPLIED = {"HEAD", "OPTIONS"}


def _methods_by_form() -> Dict[str, Dict[str, Set[str]]]:
    """For each path without its trailing slash: the methods routed at each written form."""
    forms: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    for module_info in pkgutil.iter_modules(v1.__path__):
        module = importlib.import_module(f"{v1.__name__}.{module_info.name}")
        for value in vars(module).values():
            if not isinstance(value, APIRouter):
                continue
            for route in value.routes:
                methods = set(getattr(route, "methods", None) or ()) - _IMPLIED
                if methods:
                    forms[route.path.rstrip("/")][route.path] |= methods
    return forms


def test_both_slash_forms_of_a_path_take_the_same_methods() -> None:
    forms = _methods_by_form()
    assert "/api/v1/schedules" in forms, "no routes were collected"
    uneven: List[Tuple[str, List[str], List[str]]] = []
    for path, written in sorted(forms.items()):
        bare, slashed = written.get(path, set()), written.get(path + "/", set())
        if bare and slashed and bare != slashed:
            uneven.append((path, sorted(bare), sorted(slashed)))
    assert uneven == [], f"a method is routed at only one slash form (it answers 405 at the other): {uneven}"


def test_schedules_are_listed_and_created_at_both_forms() -> None:
    written = _methods_by_form()["/api/v1/schedules"]
    assert written["/api/v1/schedules"] == written["/api/v1/schedules/"] == {"GET", "POST"}
