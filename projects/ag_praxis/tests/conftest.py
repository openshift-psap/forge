"""Fixtures for standalone Praxis tests that execute real Forge tasks."""

import pytest

from projects.core.dsl import script_manager


@pytest.fixture
def praxis_tasks(monkeypatch):
    # Other suites reset the global registry after pytest imports our toolboxes.
    from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis import main as dependencies
    from projects.ag_praxis.toolbox.praxis_standalone.prepare_praxis import main as gateway

    manager = script_manager.ScriptManager()
    monkeypatch.setattr(script_manager, "_script_manager", manager)
    for module in (dependencies, gateway):
        for function in vars(module).values():
            if getattr(function, "is_dsl_task", False):
                info = dict(function._task_info)
                manager.register_task(info, info["id"].rsplit(":", 1)[0])
