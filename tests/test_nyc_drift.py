"""Offline tests for the NYC TLC time-series benchmark."""
from copy import deepcopy
from datetime import date, timedelta
import json
import sys
import unittest
from unittest.mock import patch

from faultline.analysis import anomaly
from faultline.evaluation import nyc_drift as nyc


class SeasonalDetectionTests(unittest.TestCase):
    def setUp(self):
        self.points = [
            {"date": day, "value": 100 if i % 7 < 5 else 35}
            for i, day in enumerate(nyc.DATES)
        ]

    def test_weekend_dips_and_weekday_spike(self):
        self.assertEqual(anomaly.detect_anomalies(self.points, "trips", seasonal_period=7), [])
        self.points[23]["value"] = 135
        alerts = anomaly.detect_anomalies(self.points, "trips", seasonal_period=7)
        self.assertEqual([a["date"] for a in alerts], [self.points[23]["date"]])
        alert = alerts[0]
        self.assertEqual(alert["value"], 135)
        self.assertEqual(alert["observed"], 135)
        self.assertEqual(alert["expected"], 100)
        self.assertEqual(alert["seasonal_baseline"], 100)
        self.assertEqual(alert["seasonal_residual"], 35)
        self.assertEqual(alert["direction"], "spike")

    def test_seasonal_alerts_are_prefix_invariant(self):
        k = 23
        self.points[2]["value"] = 101
        self.points[9]["value"] = 106
        self.points[k]["value"] = 135
        cutoff = self.points[k]["date"]

        def through_cutoff(points):
            alerts = anomaly.detect_anomalies(points, "trips", seasonal_period=7)
            return [a for a in alerts if a["date"] <= cutoff]

        prefix = through_cutoff(self.points[:k + 1])
        self.assertEqual(prefix[-1]["date"], cutoff)
        self.assertEqual(prefix[-1]["seasonal_baseline"], 101)
        self.assertEqual(prefix[-1]["seasonal_residual"], 34)
        self.assertEqual(through_cutoff(self.points), prefix)
        for i in range(k + 1, len(self.points)):
            self.points[i]["value"] = i ** 3
        self.assertEqual(through_cutoff(self.points), prefix)

    def test_invalid_seasonal_period(self):
        for period in (0, 1, -7, 7.0, "7", True):
            with self.subTest(period=period), self.assertRaises(ValueError):
                anomaly.detect_anomalies([], "trips", seasonal_period=period)


class NYCDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = nyc.RECORDING.read_text(encoding="utf-8")
        cls.recorded = json.loads(cls.text)
        cls.series = cls.recorded["series"]
        with patch.object(nyc, "extract_series", side_effect=AssertionError("offline replay")):
            cls.replay = nyc.run_benchmark()

    def test_daily_series(self):
        dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(60)]
        self.assertEqual([row["date"] for row in self.series], dates)
        for row in self.series:
            with self.subTest(day=row["date"]):
                self.assertEqual(set(row), {"date", "trips", "total_revenue_usd", "avg_fare_usd",
                                            "tip_rate", "zero_distance_rate"})
                self.assertIsInstance(row["trips"], int)
                self.assertTrue(50_000 < row["trips"] < 160_000)
                self.assertTrue(1_000_000 < row["total_revenue_usd"] < 5_000_000)
                self.assertTrue(10 < row["avg_fare_usd"] < 30)
                for key in ("tip_rate", "zero_distance_rate"):
                    self.assertTrue(0 < row[key] < 1)

    def test_source_rows(self):
        source = self.recorded["source"]
        self.assertEqual(source["files"], {
            "2024-01": {"raw_rows": 2_964_624, "filtered_rows": 2_964_609},
            "2024-02": {"raw_rows": 3_007_526, "filtered_rows": 3_007_522},
        })
        self.assertEqual(source["raw_rows"], 5_972_150)
        self.assertEqual(source["filtered_rows"], 5_972_131)
        self.assertEqual(source["excluded_rows"], 19)
        self.assertEqual(sum(row["trips"] for row in self.series), source["filtered_rows"])

    def test_independent_incidents(self):
        targets = {
            "join_inflation": ("2024-02-07", "total_revenue_usd", 1.35),
            "dropped_late_partition": ("2024-02-21", "trips", 0.72),
            "null_fare_coercion": ("2024-02-22", "avg_fare_usd", 0.70),
            "duplicate_batch_replay": ("2024-01-31", "trips", 1.18),
            "fare_scale_corruption": ("2024-02-27", "avg_fare_usd", 10.0),
        }
        self.assertEqual(len(nyc.INCIDENTS), 6)
        self.assertEqual({i["id"] for i in nyc.INCIDENTS}, set(targets) | {"utc_boundary_shift"})
        for incident in nyc.INCIDENTS:
            with self.subTest(incident=incident["id"]):
                original = deepcopy(self.series)
                expected = {row["date"]: row.copy() for row in original}
                if incident["id"] == "utc_boundary_shift":
                    first, second = expected["2024-01-24"], expected["2024-01-25"]
                    for key, digits in (("trips", None), ("total_revenue_usd", 2)):
                        moved = round(first[key] * 0.22, digits)
                        first[key] = round(first[key] - moved, digits)
                        second[key] = round(second[key] + moved, digits)
                else:
                    day, key, factor = targets[incident["id"]]
                    value = expected[day][key] * factor
                    if key == "trips":
                        value = round(value)
                    elif key == "total_revenue_usd":
                        value = round(value, 2)
                    expected[day][key] = value
                modified = nyc.inject_incident(original, incident)
                self.assertEqual(original, self.series)
                self.assertEqual(modified, list(expected.values()))
                self.assertTrue(all(isinstance(row["trips"], int) for row in modified))
                self.assertFalse(set(incident["dates"]) & nyc.HOLIDAYS.keys())

    def test_offline_reproducibility(self):
        self.assertEqual(self.recorded["method"]["seasonal_period"], 7)
        for task in ("incident_days", "baseline"):
            self.assertIn("seasonal_ensemble", self.recorded[task])
        try:
            from sklearn.ensemble import IsolationForest  # noqa: F401
        except ImportError:
            backend = "pure_python_fallback"
        else:
            backend = "sklearn"
        self.assertEqual(self.replay["isolation_forest_backend"], backend)
        recorded_backend = self.recorded["isolation_forest_backend"]
        self.assertIn(recorded_backend, {"sklearn", "pure_python_fallback"})
        if backend == recorded_backend:
            self.assertEqual(self.replay, self.recorded)
        else:
            for task in ("incident_days", "baseline"):
                for name in ("ewma_only", "mad_only"):
                    self.assertEqual(self.replay[task][name], self.recorded[task][name])
            if recorded_backend == "pure_python_fallback":
                with patch.dict(sys.modules, {"sklearn.ensemble": None}):
                    self.assertEqual(nyc.run_benchmark(), self.recorded)

    def test_incident_day_scores(self):
        self.assertEqual(set(self.replay["incident_days"]),
                         {"ensemble", "ewma_only", "mad_only", "isolation_forest_only",
                          "seasonal_ensemble"})
        for name, result in self.replay["incident_days"].items():
            with self.subTest(detector=name):
                tp, fp, fn, tn = (result[k] for k in ("tp", "fp", "fn", "tn"))
                self.assertEqual(tp + fn, 7)
                self.assertEqual(fp + tn, 353)
                self.assertEqual(result["precision"], tp / (tp + fp) if tp + fp else 0)
                self.assertEqual(result["recall"], tp / 7)
                self.assertEqual(result["f1"], 2 * tp / (2 * tp + fp + fn))
                self.assertEqual(result["false_positive_rate"], fp / 353)

    def test_latency_uses_first_hit_in_each_detected_window(self):
        result = nyc.score([
            (["2024-01-24", "2024-01-25"], {"2024-01-25"}),
            (["2024-02-07"], {"2024-02-07"}),
            (["2024-02-21"], {"2024-02-22"}),
        ])
        self.assertEqual(result["mean_detection_latency_days"], 0.5)
        self.assertEqual([result[k] for k in ("tp", "fp", "fn", "tn")], [2, 1, 2, 175])

    def test_natural_controls(self):
        self.assertEqual(set(self.replay["holidays"]), {"2024-01-01", "2024-01-15", "2024-02-19"})
        self.assertEqual(set(self.replay["baseline"]), set(nyc.DETECTORS))
        for name, result in self.replay["baseline"].items():
            with self.subTest(detector=name):
                self.assertEqual(result["tp"] + result["fn"], 0)
                self.assertEqual(result["tn"] + result["fp"], 60)
                self.assertEqual(result["false_positive_rate"], result["fp"] / 60)
                self.assertIsNone(result["mean_detection_latency_days"])
                calendar = result["calendar"]
                self.assertEqual({k: v["days"] for k, v in calendar.items()},
                                 {"holidays": 3, "ordinary_weekdays": 41, "weekends": 16})
                alerts = {d for group in calendar.values() for d in group["alert_dates"]}
                self.assertEqual(len(alerts), result["fp"])

    def test_no_local_paths(self):
        normalized = self.text.lower().replace(chr(92), "/")
        for token in ("c:/users", "c://users", ".t3", "adria/", "/home/", ".cache/"):
            self.assertNotIn(token, normalized)
        self.assertFalse(self.text.endswith("\n\n"))


if __name__ == "__main__":
    unittest.main()
