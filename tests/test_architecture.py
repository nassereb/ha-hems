"""Keep household policy, battery control, and shared records independent."""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ArchitectureTests(unittest.TestCase):
    def test_domain_packages_do_not_import_other_context_implementations(self):
        forbidden = {
            "planning": {"control", "coordinator", "diagnostics", "homeassistant", "telemetry"},
            "control": {"coordinator", "diagnostics", "planning"},
            "models": {"control", "coordinator", "diagnostics", "homeassistant", "planning", "telemetry"},
        }
        for package, blocked in forbidden.items():
            for path in (ROOT / package).glob("*.py"):
                with self.subTest(path=path.name, package=package):
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Import):
                            imports = [alias.name for alias in node.names]
                        elif isinstance(node, ast.ImportFrom) and node.level != 1:
                            imports = [node.module] if node.module else [alias.name for alias in node.names]
                        else:
                            continue
                        for module in imports:
                            root = module.removeprefix("hems.").split(".", 1)[0]
                            self.assertNotIn(root, blocked, f"{path.name}:{node.lineno} imports {module}")
