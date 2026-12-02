from __future__ import annotations

import sys
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from experiment_us_tilt_band_rebalancing import (  # noqa: E402
    ASSET_BANDS,
    GROUPS,
    TARGETS,
    breached_reasons,
    simulate,
    validate_policy,
)


class UsTiltBandRebalancingTests(unittest.TestCase):
    def test_policy_is_complete_and_valid(self) -> None:
        validate_policy()
        self.assertAlmostEqual(sum(TARGETS.values()), 1.0)
        self.assertEqual(set(TARGETS), set(ASSET_BANDS))
        self.assertEqual(set(TARGETS), set().union(*(x[0] for x in GROUPS.values())))

    def test_target_weights_do_not_trigger(self) -> None:
        self.assertEqual(breached_reasons(TARGETS), ())

    def test_asset_and_group_breaches_are_reported(self) -> None:
        weights = dict(TARGETS)
        weights["SPY"] = 0.38
        weights["BIL"] = 0.12
        self.assertIn("SPY", breached_reasons(weights))
        self.assertIn("BIL", breached_reasons(weights))
        self.assertIn("group:defense", breached_reasons(weights))

    def test_daily_band_resets_after_a_breach(self) -> None:
        dates = pd.date_range("2020-01-01", periods=3, freq="B")
        prices = pd.DataFrame(100.0, index=dates, columns=TARGETS)
        prices.loc[dates[1], "SOXX"] = 70.0
        prices.loc[dates[2], "SOXX"] = 70.0
        result = simulate(prices, "daily", True)
        self.assertTrue(result.frame.loc[dates[1], "rebalanced"])
        self.assertFalse(result.frame.loc[dates[2], "rebalanced"])
        self.assertIn("SOXX", result.triggers)

    def test_never_mode_does_not_trade(self) -> None:
        dates = pd.date_range("2020-01-01", periods=3, freq="B")
        prices = pd.DataFrame(100.0, index=dates, columns=TARGETS)
        prices.loc[dates[1]:, "QQQ"] = 200.0
        result = simulate(prices, "never", False)
        self.assertEqual(int(result.frame["rebalanced"].sum()), 1)
        self.assertEqual(result.frame["tx_cost"].sum(), 0.0)


if __name__ == "__main__":
    unittest.main()
