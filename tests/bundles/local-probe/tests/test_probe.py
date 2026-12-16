"""local-probe's own tests: `motet bundle test tests/bundles/local-probe` runs them inside its image."""
from __future__ import annotations

import os
from pathlib import Path

from motet_sdk.testing import LocalRuntime, MockMotetContext

BUNDLE = Path(os.environ.get("MOTET_BUNDLE_DIR") or Path(__file__).resolve().parents[1])


def test_probe_answers_and_is_refused_what_the_manifest_does_not_name() -> None:
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True, vault={"api_keys": {"github": "ghp_test"}}) as rt:
        run = rt.call("probe", {"text": "hi"})
    assert run.ok, run.error
    assert run.data["shouted"] == "HI" and run.data["doubled"] == 2 and run.data["github_key"] is True
    assert [u.method for u in run.refusals] == ["tools.execute"]


def test_double_with_the_mock_context() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("local_probe_commands", BUNDLE / "commands" / "probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.double(module.DoubleData(n=21), MockMotetContext()) == {"n": 42}


def test_tabulate_is_the_images() -> None:
    import tabulate

    assert "/opt/bundle" in tabulate.__file__
