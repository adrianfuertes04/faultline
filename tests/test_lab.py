import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from faultline.evaluation.taxi_lab.cases import CASES
from faultline.evaluation.taxi_lab.grader import Warehouse, validated, grade
from faultline.evaluation.taxi_lab.run import repair, score, ROOT


class LabTests(unittest.TestCase):
    def test_contracts(self):
        for case in CASES:
            validated(case.broken)
            validated(case.reference)
        self.assertEqual(len({case.id for case in CASES}), len(CASES))

    def test_scope(self):
        for sql in ["DROP TABLE trips", "SELECT * FROM trips",
                    "SELECT vendor, COUNT(*) FROM other GROUP BY vendor",
                    "SELECT vendor, SUM(unknown) FROM trips GROUP BY vendor",
                    CASES[0].reference + "; SELECT 1"]:
            with self.assertRaises(ValueError):
                validated(sql)

    def test_group_matching(self):
        warehouse = Mock()
        warehouse.query.return_value = {1: 4.0, 3: 7}
        self.assertFalse(grade(warehouse, "", {1: 4, 2: 7})[0])
        self.assertTrue(grade(warehouse, "", {1: 4.00000001, 3: 7})[0])

    def test_budget_and_no_reference_in_prompt(self):
        warehouse, case = Mock(), CASES[0]
        warehouse.query.side_effect = lambda sql: {1: 2 if sql == case.reference else 1}
        def generate(messages):
            self.assertNotIn(case.reference, str(messages))
            return {"sql": case.broken, "raw": case.broken}
        self.assertEqual(len(repair(case, warehouse, generate)["attempts"]), 3)

    def test_stops_on_match(self):
        warehouse, case = Mock(), CASES[0]
        warehouse.query.side_effect = lambda sql: {1: 2 if sql == case.reference else 1}
        generate = Mock(return_value={"sql": case.reference, "raw": case.reference})
        self.assertEqual(len(repair(case, warehouse, generate)["attempts"]), 1)

    def test_run_consistency(self):
        a, b = [json.loads((ROOT / "reports" / name).read_text(encoding="utf-8"))
                for name in ("retry.json", "profile.json")]
        self.assertEqual(a["rows"], b["rows"])
        for x, y in zip(a["cases"], b["cases"], strict=True):
            self.assertEqual(x["attempts"][0]["sql"], y["attempts"][0]["sql"])

    @unittest.skipUnless((ROOT / ".cache/2.parquet").exists(), "run python -m faultline.evaluation.taxi_lab.fetch first")
    def test_replay(self):
        jan, feb = Warehouse(1), Warehouse(2)
        for path in (ROOT / "reports").glob("*.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            records = payload["cases"]
            self.assertEqual(payload["rows"], [jan.rows, feb.rows])
            original = [row["solved"] for row in records]
            for case, record in zip(CASES, records, strict=True):
                expected = jan.query(case.reference)
                self.assertFalse(grade(jan, case.broken, expected)[0])
                for a in record["attempts"]:
                    self.assertEqual(grade(jan, a["sql"], expected)[0], a["passed"])
            score(records, feb)
            self.assertEqual(original, [row["solved"] for row in records])
        jan.db.close()
        feb.db.close()
