"""Local dictionary behavior, independent of network and vendor data."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from company_names import make_directory, write_directory


class SearchDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.identity = dict(name="Test Financial Corporation", exchange="NYSE", category="equity_candidate")
        self.items = {"s:XY": self.identity, "i:XY": dict(self.identity, category="index")}
        self.row = dict(self.identity, symbol="XY", source="test", zh="测试银行")

    def test_alias_order_and_disambiguation(self):
        rows = [self.row, dict(self.row, zh="测试"), self.row]
        directory, count = make_directory(self.items, rows, {"测试银行": "CSYH", "测试": "CS"}.get)
        self.assertEqual(count["named"], 1)
        self.assertEqual(count["aliases"], 2)
        self.assertEqual(list(directory["entries"]), ["s:XY"])
        self.assertEqual(directory["entries"]["s:XY"]["labels"], ["测试银行", "CSYH", "测试", "CS"])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "names.local.json"
            write_directory(path, directory)
            self.assertEqual(json.loads(path.read_bytes()), directory)

    def test_incorrect_identity_does_not_inherit_an_alias(self):
        records = [dict(self.row, **change) for change in
                   (dict(symbol="OTHER"), dict(name="Closed Fund"), dict(exchange="Nasdaq"), dict(category="unit"))]
        directory, counts = make_directory(self.items, records, lambda _: self.fail("无关代码"))
        self.assertFalse(directory["entries"])
        self.assertEqual(counts["stale"], 4)

    def test_missing_label_is_not_translated(self):
        directory, counts = make_directory(self.items, [dict(self.row, zh="")])
        self.assertEqual(directory["entries"]["s:XY"]["labels"], [])
        self.assertEqual(counts["named"], 0)
        for change in [dict(source=""), dict(zh="Unknown Corp"), dict(zh="<测试>"), dict(zh="名称�")]:
            with self.assertRaises(ValueError):
                make_directory(self.items, [dict(self.row, **change)])

    def test_romanization_when_builder_dependency_is_available(self):
        try:
            import pypinyin  # noqa: F401
        except ImportError:
            self.skipTest("仅构建名称词表需要 pypinyin")
        from company_names import initials
        for word, expected in {"英伟达": "YWD", "中国银行": "ZGYH", "伯克希尔 B": "BKXEB",
                               "标普５００": "BP500", "腾讯音乐": "TXYY", "台积电": "TJD"}.items():
            self.assertEqual(initials(word), expected)


if __name__ == "__main__":
    unittest.main()
