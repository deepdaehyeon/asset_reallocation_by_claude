from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from experiment_buy_the_dip_overlay import (  # noqa: E402
    simulate_reactive_portfolio,
    static_warehouse_returns,
)


class BuyTheDipExperimentTests(unittest.TestCase):
    def _crash_prices(self) -> pd.DataFrame:
        warmup = np.linspace(100.0, 110.0, 65)
        crash = np.array([100.0, 94.0, 88.0, 78.0, 70.0])
        recovery = np.linspace(72.0, 112.0, 25)
        path = np.concatenate([warmup, crash, recovery])
        idx = pd.bdate_range("2020-01-01", periods=len(path))
        s = pd.Series(path, index=idx)
        return pd.DataFrame({"SPY": s, "QQQ": s, "SOXX": s})

    def test_reactive_strategy_buys_after_crash_and_sells_after_recovery(self) -> None:
        risky = self._crash_prices()
        base = pd.Series(0.0, index=risky.index)
        cash = pd.Series(np.linspace(100.0, 100.2, len(risky)), index=risky.index)
        result = simulate_reactive_portfolio(base, risky, cash,
                                             allow_base_sales=False, tx_cost=0.0)
        self.assertGreater(sum(result.entries.values()), 0)
        self.assertGreater(sum(result.exits.values()), 0)
        self.assertGreater(sum(result.tranche_buys.values()), 0)
        self.assertEqual(result.base_sales_total, 0.0)
        self.assertEqual(len(result.returns), len(risky))

    def test_cash_only_respects_floor_while_sell_base_uses_base(self) -> None:
        risky = self._crash_prices()
        base = pd.Series(0.0, index=risky.index)
        cash = pd.Series(100.0, index=risky.index)
        cash_only = simulate_reactive_portfolio(base, risky, cash,
                                                allow_base_sales=False, tx_cost=0.0)
        sell_base = simulate_reactive_portfolio(base, risky, cash,
                                                allow_base_sales=True, tx_cost=0.0)
        # 5%는 매수 시점의 하한이다. 이후 다른 장부 가격 변화로 전체 대비 비율은
        # 소폭 움직일 수 있지만, 현금 전용 방식이 기본자산 매도 방식보다 더 보존한다.
        self.assertGreater(cash_only.min_warehouse_weight, 0.04)
        self.assertGreater(cash_only.min_warehouse_weight, sell_base.min_warehouse_weight)
        self.assertEqual(cash_only.base_sales_total, 0.0)
        self.assertGreater(sell_base.base_sales_total, 0.0)

    def test_flat_market_remains_in_static_and_cash(self) -> None:
        idx = pd.bdate_range("2020-01-01", periods=100)
        risky = pd.DataFrame(
            {ticker: np.linspace(100.0, 104.0, len(idx))
             for ticker in ("SPY", "QQQ", "SOXX")}, index=idx,
        )
        base = pd.Series(0.0, index=idx)
        cash = pd.Series(np.linspace(100.0, 101.0, len(idx)), index=idx)
        result = simulate_reactive_portfolio(base, risky, cash, allow_base_sales=False)
        expected = static_warehouse_returns(base, cash)
        self.assertEqual(sum(result.entries.values()), 0)
        self.assertTrue(np.allclose(result.returns.values, expected.values))

    def test_missing_ticker_fails_clearly(self) -> None:
        idx = pd.bdate_range("2020-01-01", periods=30)
        risky = pd.DataFrame({"SPY": 100.0, "QQQ": 100.0}, index=idx)
        base = pd.Series(0.0, index=idx)
        cash = pd.Series(100.0, index=idx)
        with self.assertRaisesRegex(ValueError, "SOXX"):
            simulate_reactive_portfolio(base, risky, cash, allow_base_sales=False)


if __name__ == "__main__":
    unittest.main()
