"""Unit tests for AQL-style demo sampling helpers and dev DB reset guardrails."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agroscan.main import main
from agroscan.services.database import DbConfig
from agroscan.services.demo_reset import reset_demo_database
from agroscan.services.sampling import demo_rule_n, sample_positions


class TestSamplingHelpers(unittest.TestCase):
    def test_sample_positions_deterministic_and_distinct(self) -> None:
        first = sample_positions("agroscan-demo-v1-DEMO-F-03", 13, 3)
        second = sample_positions("agroscan-demo-v1-DEMO-F-03", 13, 3)
        other = sample_positions("agroscan-demo-v1-DEMO-F-99", 13, 3)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 3)
        self.assertEqual(len(set(first)), 3)
        self.assertTrue(all(1 <= p <= 13 for p in first))
        self.assertNotEqual(first, other)

    def test_demo_rule_n_boundaries(self) -> None:
        self.assertEqual(demo_rule_n(1), 1)
        self.assertEqual(demo_rule_n(3), 2)
        self.assertEqual(demo_rule_n(13), 3)
        self.assertEqual(demo_rule_n(20), 5)
        self.assertEqual(demo_rule_n(9999), 200)
        with self.assertRaises(ValueError):
            demo_rule_n(0)

    def test_main_accepts_reset_demo_db_flag(self) -> None:
        with patch.object(sys, "argv", ["agroscan", "--reset-demo-db"]), patch(
            "agroscan.main.reset_demo_database"
        ) as mock_reset:
            main()
        mock_reset.assert_called_once()

    def test_reset_demo_database_refuses_non_dev_db(self) -> None:
        non_dev = DbConfig(host="127.0.0.1", port=5432, dbname="agroscan_prod", user="agro_user", password="")
        with patch("agroscan.services.demo_reset.resolve_db_config", return_value=non_dev):
            with self.assertRaisesRegex(ValueError, "_dev"):
                reset_demo_database(None)


if __name__ == "__main__":
    unittest.main()
