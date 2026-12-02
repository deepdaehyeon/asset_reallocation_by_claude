from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "trading"))
sys.path.insert(0, str(ROOT / "backtest"))

from data import PROXY_MAP  # noqa: E402
from executor import _cap_orders_by_one_way, _should_net_equivalent_orders  # noqa: E402
from portfolio import derive_account_weights, merge_to_total_weights  # noqa: E402
from run import (  # noqa: E402
    _compute_trigger,
    _resolve_strategy_targets,
    _transition_remaining_caps,
)


class LiveFixedPortfolioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with open(ROOT / "trading" / "config.yaml") as file:
            cls.config = yaml.safe_load(file)

    def test_fixed_targets_are_the_approved_portfolio(self) -> None:
        fixed = self.config["fixed_portfolio"]
        self.assertTrue(fixed["enabled"])
        self.assertTrue(fixed["execution_enabled"])
        self.assertTrue(fixed["preserve_existing_account_routes"])
        self.assertEqual(fixed["transition"]["monthly_one_way_cap"], 0.10)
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

    def test_soxx_stays_usd_and_existing_account_routes_are_preserved(self) -> None:
        targets = self.config["fixed_portfolio"]["targets"]
        usd, krw = derive_account_weights(targets, self.config, 0.30, 0.70)
        merged = merge_to_total_weights(usd, krw, 0.30, 0.70)
        self.assertAlmostEqual(merged["SOXX"], 0.05)
        domestic_equity = merged["379800"] + merged["379810"]
        overseas_equity = merged.get("SPY", 0.0) + merged.get("QQQ", 0.0)
        self.assertAlmostEqual(domestic_equity + overseas_equity, 0.60)

    def test_preserved_account_routes_enable_equivalence_netting(self) -> None:
        self.assertTrue(_should_net_equivalent_orders(self.config))
        rollback_config = {
            "fixed_portfolio": {
                "enabled": True,
                "preserve_existing_account_routes": True,
            }
        }
        self.assertTrue(_should_net_equivalent_orders(rollback_config))

    def test_monthly_transition_cap_scales_buys_and_sells_separately(self) -> None:
        orders = [
            ("SELL", "USD", -80.0, "USD"),
            ("BUY1", "USD", 60.0, "USD"),
            ("BUY2", "USD", 40.0, "USD"),
        ]
        capped = _cap_orders_by_one_way(orders, 50.0, 40.0, 0.0)
        self.assertAlmostEqual(-sum(o[2] for o in capped if o[2] < 0), 40.0)
        self.assertAlmostEqual(sum(o[2] for o in capped if o[2] > 0), 50.0)

    def test_monthly_transition_cap_uses_only_remaining_budget(self) -> None:
        state = {
            "transition_month": "2026-12",
            "transition_usd_bought_krw": 30.0,
            "transition_usd_sold_krw": 70.0,
        }
        buy_cap, sell_cap = _transition_remaining_caps(
            self.config, state, "usd", 1_000.0, current_ym="2026-12"
        )
        self.assertAlmostEqual(buy_cap, 70.0)
        self.assertAlmostEqual(sell_cap, 30.0)

        exhausted = {
            "transition_month": "2026-12",
            "transition_usd_bought_krw": 100.0,
            "transition_usd_sold_krw": 100.0,
        }
        buy_cap, sell_cap = _transition_remaining_caps(
            self.config, exhausted, "usd", 1_000.0, current_ym="2026-12"
        )
        self.assertEqual((buy_cap, sell_cap), (0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
