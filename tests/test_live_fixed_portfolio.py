from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "trading"))
sys.path.insert(0, str(ROOT / "backtest"))

from data import PROXY_MAP  # noqa: E402
from executor import _should_net_equivalent_orders  # noqa: E402
from portfolio import derive_account_weights, merge_to_total_weights  # noqa: E402
from run import _compute_trigger, _resolve_strategy_targets  # noqa: E402


class LiveFixedPortfolioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with open(ROOT / "trading" / "config.yaml") as file:
            cls.config = yaml.safe_load(file)

    def test_fixed_targets_are_the_approved_portfolio(self) -> None:
        fixed = self.config["fixed_portfolio"]
        self.assertTrue(fixed["enabled"])
        self.assertFalse(fixed["execution_enabled"])
        self.assertEqual(
            fixed["targets"],
            {
                "equity_etf": 0.60,
                "equity_semiconductor": 0.05,
                "equity_sector": 0.05,
                "bond_krw": 0.10,
                "cash": 0.05,
                "gold": 0.15,
            },
        )
        self.assertAlmostEqual(sum(fixed["targets"].values()), 1.0)

    def test_fixed_targets_ignore_regime_probabilities(self) -> None:
        resolved = _resolve_strategy_targets(self.config, {"Crisis": 1.0})
        self.assertEqual(resolved, self.config["fixed_portfolio"]["targets"])

    def test_dynamic_layers_and_drawdown_trigger_are_disabled(self) -> None:
        self.assertFalse(self.config["hmm"]["enabled"])
        self.assertFalse(self.config["vol_targeting"]["enabled"])
        self.assertFalse(self.config["core_satellite"]["enabled"])
        self.assertFalse(self.config["risk"]["drawdown_scaling_enabled"])
        self.assertFalse(self.config["risk"]["drawdown_emergency_trigger"])
        self.assertEqual(self.config["class_max_weight"], {})

    def test_six_percent_cumulative_drift_is_the_only_market_trigger(self) -> None:
        self.assertEqual(self.config["rebalancing"]["drift_threshold"], 0.06)
        self.assertEqual(self.config["rebalancing"]["per_ticker_drift_threshold"], 0.0)
        low = _compute_trigger(0.059, False, -0.25, None, self.config)
        high = _compute_trigger(0.061, False, -0.25, None, self.config)
        self.assertEqual(low, (False, "no_trigger(drift=5.9%)"))
        self.assertEqual(high, (True, "drift(6.1%)"))

    def test_live_routes_match_approved_ticker_weights(self) -> None:
        routing = self.config["asset_routing"]
        self.assertEqual(routing["equity_etf"], {"379800": 0.75, "379810": 0.25})
        self.assertEqual(routing["equity_semiconductor"], {"SOXX": 1.0})
        self.assertEqual(routing["equity_sector"], {"218420": 1.0})
        self.assertEqual(PROXY_MAP["381180"], "SOXX")

    def test_soxx_gets_usd_first_and_equity_gets_krw_first(self) -> None:
        targets = self.config["fixed_portfolio"]["targets"]
        usd, krw = derive_account_weights(targets, self.config, 0.30, 0.70)
        merged = merge_to_total_weights(usd, krw, 0.30, 0.70)
        self.assertAlmostEqual(merged["SOXX"], 0.05)
        domestic_equity = merged["379800"] + merged["379810"]
        overseas_equity = merged.get("SPY", 0.0) + merged.get("QQQ", 0.0)
        self.assertGreater(domestic_equity, overseas_equity)
        self.assertAlmostEqual(
            merged["379800"] / (merged["379800"] + merged["379810"]), 0.75
        )
        self.assertAlmostEqual(domestic_equity, 0.60)
        self.assertAlmostEqual(overseas_equity, 0.0)

    def test_account_role_transition_keeps_cross_account_orders(self) -> None:
        self.assertFalse(_should_net_equivalent_orders(self.config))
        rollback_config = {
            "fixed_portfolio": {
                "enabled": True,
                "preserve_existing_account_routes": True,
            }
        }
        self.assertTrue(_should_net_equivalent_orders(rollback_config))


if __name__ == "__main__":
    unittest.main()
