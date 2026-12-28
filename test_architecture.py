"""Check local dependencies, including imports deferred until a request."""
import ast
from graphlib import TopologicalSorter
from pathlib import Path
import unittest


class DependencyTests(unittest.TestCase):
    def test_business_modules_form_a_dag(self):
        modules = {p.stem: p for p in Path(__file__).parent.glob("*.py")
                   if not p.stem.startswith("test_")}
        dependencies = {}
        for name, path in modules.items():
            imports = set()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module.split(".")[0])
                elif isinstance(node, ast.Import):
                    imports.update(alias.name.split(".")[0] for alias in node.names)
            dependencies[name] = modules.keys() & imports
        self.assertEqual(set(TopologicalSorter(dependencies).static_order()), modules.keys())
