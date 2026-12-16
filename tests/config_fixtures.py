"""Machine and project configs for tests, layered over the defaults the way real configs load.

Build test configs here rather than spreading a module's `DEFAULTS` into a dict: a spread keeps the
module-level nested objects themselves, so a test that mutated one would change every later test.
"""

from __future__ import annotations

import copy

from wpo.config_merge import merge_config
from wpo.machine import DEFAULTS as MACHINE_DEFAULTS
from wpo.machine import MachineConfig
from wpo.project import DEFAULTS as PROJECT_DEFAULTS


def machine_config(overrides: dict | None = None) -> MachineConfig:
    """A machine config as `MachineConfig.load` would build it from a file holding `overrides`."""
    return MachineConfig(merge_config(MACHINE_DEFAULTS, overrides or {}))


def project_config(overrides: dict | None = None, *, replace: dict | None = None) -> dict:
    """A project config dict: the project defaults with `overrides` merged in per key.

    `replace` overwrites top-level defaults whole (copied), as `replace={"autofix": {}}` for no
    fixers at all, which a per-key merge cannot express.
    """
    return {**merge_config(PROJECT_DEFAULTS, overrides or {}), **copy.deepcopy(replace or {})}
