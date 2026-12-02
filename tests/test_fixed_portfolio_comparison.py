from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from compare_fixed_portfolios_2026 import (  # noqa: E402
    SIMPLE_DIVERSIFIED,
    STATIC_SYSTEM_AVERAGE,
    make_fixed_config,
)


class FixedPortfolioComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with open(ROOT / "trading" / "config.yaml") as file:
            cls.base = yaml.safe_load(file)

    def test_targets_sum_to_one(self) -> None:
        self.assertAlmostEqual(sum(STATIC_SYSTEM_AVERAGE.values()), 1.0)
        self.assertAlmostEqual(sum(SIMPLE_DIVERSIFIED.values()), 1.0)

    def test_simple_bucket_totals_are_predeclared(self) -> None:
        equity = sum(v for k, v in SIMPLE_DIVERSIFIED.items() if k.startswith("equity"))
        bonds_cash = sum(SIMPLE_DIVERSIFIED[k] for k in ("bond_krw", "bond_tips", "cash"))
        alternatives = sum(SIMPLE_DIVERSIFIED[k] for k in ("gold", "commodity", "managed_futures"))
        self.assertAlmostEqual(equity, 0.50)
        self.assertAlmostEqual(bonds_cash, 0.30)
        self.assertAlmostEqual(alternatives, 0.20)

    def test_fixed_config_disables_dynamic_layers(self) -> None:
        config = make_fixed_config(self.base, SIMPLE_DIVERSIFIED)
        self.assertFalse(config["hmm"]["enabled"])
        self.assertFalse(config["vol_targeting"]["enabled"])
        self.assertFalse(config["core_satellite"]["enabled"])
        self.assertFalse(config["risk"]["drawdown_scaling_enabled"])
        self.assertEqual(config["class_max_weight"], {})
        targets = list(config["regime_targets"].values())
        self.assertTrue(all(target == targets[0] for target in targets[1:]))

    def test_invalid_target_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "sum to 1"):
            make_fixed_config(self.base, {"cash": 0.9})


if __name__ == "__main__":
    unittest.main()
