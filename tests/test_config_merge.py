"""Layered config merging never shares objects with the defaults or the layers it merges."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # config_fixtures

from config_fixtures import machine_config, project_config

from wpo.config_merge import merge_config
from wpo.machine import DEFAULTS as MACHINE_DEFAULTS
from wpo.machine import MachineConfig
from wpo.project import DEFAULTS as PROJECT_DEFAULTS
from wpo.project import Project, ProjectError


def containers(value: object) -> dict[int, object]:
    """Every dict and list reachable from `value`, by identity."""
    found: dict[int, object] = {}
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, (dict, list)) and id(item) not in found:
            found[id(item)] = item
            pending.extend(item.values() if isinstance(item, dict) else item)
    return found


class MergeConfigTests(unittest.TestCase):
    def assertSharesNothing(self, merged: object, *inputs: object) -> None:
        shared = containers(merged).keys() & set().union(*(containers(layer).keys() for layer in inputs))
        self.assertEqual(shared, set(), "the merged config shares nested objects with its inputs")

    def test_the_result_shares_no_object_with_any_layer(self) -> None:
        base = {"a": {"list": [1], "deep": {"x": 1}}, "untouched": {"items": [{"k": "v"}]}}
        middle = {"a": {"deep": {"y": [2]}}, "added": {"nested": [3]}}
        top = {"a": {"list": [4]}, "replaced": [{"k": "w"}]}
        merged = merge_config(base, middle, top)
        self.assertSharesNothing(merged, base, middle, top)

    def test_both_shipped_defaults_merge_into_independent_copies(self) -> None:
        for defaults in (MACHINE_DEFAULTS, PROJECT_DEFAULTS):
            with self.subTest(keys=sorted(defaults)[:3]):
                before = json.dumps(defaults, sort_keys=True, default=str)
                merged = merge_config(defaults, {})
                self.assertEqual(json.dumps(merged, sort_keys=True, default=str), before)
                self.assertSharesNothing(merged, defaults)

    def test_later_layers_win_and_objects_merge_per_key(self) -> None:
        base = {"keep": 1, "obj": {"a": 1, "b": {"c": 1, "d": 1}}, "list": [1, 2], "scalar_to_obj": 1, "obj_to_scalar": {"a": 1}}
        merged = merge_config(base, {"obj": {"b": {"c": 2}}, "list": [3]},
                              {"obj": {"b": {"d": 3}}, "scalar_to_obj": {"x": 1}, "obj_to_scalar": None, "new": "n"})
        self.assertEqual(merged, {"keep": 1, "obj": {"a": 1, "b": {"c": 2, "d": 3}}, "list": [3], "scalar_to_obj": {"x": 1},
                                  "obj_to_scalar": None, "new": "n"})
        self.assertEqual(base["obj"], {"a": 1, "b": {"c": 1, "d": 1}})


class LoadedConfigPrecedenceTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="wpo-config-merge-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_project_file_beats_machine_defaults_beats_shipped_defaults(self) -> None:
        machine_file = self.root / "machine.json"
        machine_file.write_text(json.dumps({"project_defaults": {
            "builder_skills": ["machine"], "audit": {"context_files": ["machine.md"], "schedule": {"time": "08:00"}}}}),
            encoding="utf-8")
        machine = MachineConfig.load(machine_file)
        (self.root / ".orchestration").mkdir()
        (self.root / ".orchestration" / "config.json").write_text(
            json.dumps({"audit": {"schedule": {"time": "07:00"}}, "gate": {"extra": ["project.md"]}}), encoding="utf-8")
        with mock.patch("wpo.project.main_checkout_of", return_value=self.root):
            project = Project.locate(self.root, machine.raw["project_defaults"])
        self.assertEqual(project.config["name"], self.root.name)
        self.assertEqual(project.config["builder_skills"], ["machine"])
        self.assertEqual(project.config["audit"]["context_files"], ["machine.md"])
        self.assertEqual(project.config["audit"]["schedule"]["time"], "07:00")
        self.assertEqual({key: project.config["audit"]["schedule"][key] for key in PROJECT_DEFAULTS["audit"]["schedule"]
                          if key != "time"},
                         {key: value for key, value in PROJECT_DEFAULTS["audit"]["schedule"].items() if key != "time"})
        self.assertEqual(project.config["gate"]["extra"], ["project.md"])
        project.config["audit"]["context_files"].append("mutated.md")
        project.machine_defaults["audit"]["context_files"].append("mutated-defaults.md")
        self.assertEqual(machine.raw["project_defaults"]["audit"]["context_files"], ["machine.md"])
        self.assertEqual(containers(machine.raw).keys() & containers(MACHINE_DEFAULTS).keys(), set())
        self.assertEqual(containers(project.config).keys() & containers(PROJECT_DEFAULTS).keys(), set())

    def test_validation_still_rejects_bad_machine_and_project_files(self) -> None:
        machine_file = self.root / "machine.json"
        machine_file.write_text(json.dumps({"execution_mode": "typo"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "execution_mode"):
            MachineConfig.load(machine_file)
        (self.root / ".orchestration").mkdir()
        project_file = self.root / ".orchestration" / "config.json"
        for override, message in (({"misspelled": 1}, "unknown keys"), ({"tracker": "jira"}, "tracker must be"),
                                  ({"github": {"auto_merge_fallback": "force"}}, "auto_merge_fallback")):
            with self.subTest(override=override):
                project_file.write_text(json.dumps(override), encoding="utf-8")
                with mock.patch("wpo.project.main_checkout_of", return_value=self.root), \
                     self.assertRaisesRegex(ProjectError, message):
                    Project.locate(self.root)


class TestConfigFixtureTests(unittest.TestCase):
    def test_fixture_configs_share_nothing_with_the_defaults_or_inputs(self) -> None:
        machine_overrides = {"dashboard": {"autostart": False, "allowed_hosts": ["127.0.0.1"]}}
        machine = machine_config(machine_overrides)
        self.assertFalse(machine.raw["dashboard"]["autostart"])
        self.assertEqual(machine.raw["dashboard"]["port"], MACHINE_DEFAULTS["dashboard"]["port"])

        project_overrides = {"name": "scratch", "lint": {"similarity_top": 9}, "builder_skills": ["a"]}
        project_replaced = {"autofix": {}, "gate": {"extra": ["r.md"]}}
        project = project_config(project_overrides, replace=project_replaced)
        self.assertEqual(project["lint"]["similarity_warn"], PROJECT_DEFAULTS["lint"]["similarity_warn"])
        self.assertEqual(project["autofix"], {})
        self.assertEqual(project["gate"], {"extra": ["r.md"]})

        for built, inputs in ((machine.raw, (MACHINE_DEFAULTS, machine_overrides)),
                              (project, (PROJECT_DEFAULTS, project_overrides, project_replaced))):
            shared = containers(built).keys() & set().union(*(containers(layer).keys() for layer in inputs))
            self.assertEqual(shared, set())

    def test_no_test_shallowly_copies_the_module_defaults(self) -> None:
        # Spreading or shallow-copying DEFAULTS (or one of its nested objects) keeps the module's own nested objects.
        default_names = {"DEFAULTS", "MACHINE_DEFAULTS", "PROJECT_DEFAULTS", "GITHUB_DEFAULTS"}

        def targets_defaults(node: ast.AST | None) -> bool:
            while isinstance(node, ast.Subscript):
                node = node.value
            return (isinstance(node, ast.Name) and node.id in default_names) or (
                isinstance(node, ast.Attribute) and node.attr in default_names
            )

        offenders: list[str] = []
        for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                shallow = (
                    (isinstance(node, ast.Dict) and any(k is None and targets_defaults(v) for k, v in zip(node.keys, node.values)))
                    or (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)
                        and (targets_defaults(node.left) or targets_defaults(node.right)))
                    or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"
                        and any(targets_defaults(arg) for arg in node.args))
                    or (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "copy"
                        and targets_defaults(node.func.value))
                )
                if shallow:
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [], "build test configs with config_fixtures.machine_config/project_config instead")


if __name__ == "__main__":
    unittest.main()
