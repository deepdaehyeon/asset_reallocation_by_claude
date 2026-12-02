"""예측 없는 고정 분산 + 단기채권 급락 대응 전략을 비교한다.

사전 합의된 네 셀:
  A. static+warehouse: Goldilocks 고정·vol OFF 85% + BIL 창고 15%
  B. reactive-cash-only: A와 같은 출발, 급락 시 BIL만 사용(5% 안전선)
  C. reactive-sell-base: B의 자금이 모자라면 고정 분산 자산을 비례 매도

현행 예측형 전략은 이미 동일 고정 4지표로 검증된 문서값을 참고선으로 사용한다. 이
스크립트에서 다시 돌리려면 --include-current를 명시한다(일별 모델 재학습으로 매우 느림).

후보 전략은 경기·금리·상승장·하락장을 예측하지 않는다. 확정된 종가로 실제 급락을
확인하고 다음 거래일 종가에 대응한다. 급락 매수분은 최초 신호 당시 고점의 95%까지
실제로 회복한 것이 확인된 다음 거래일에만 매도한다.
"""
from __future__ import annotations

import argparse
import copy
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "trading"))
sys.path.insert(0, str(ROOT / "backtest"))

warnings.filterwarnings("ignore", message="Model is not converging.*")

from data import load_all_prices  # noqa: E402
from engine import BacktestEngine  # noqa: E402
from fetcher import fetch_fred_history  # noqa: E402
from metrics import compute_metrics, recovery_duration, rolling_cagr  # noqa: E402


START = "2010-01-01"
END = "2026-11-30"
REFERENCE_END = "2025-04-30"
INITIAL_WAREHOUSE = 0.15
CASH_FLOOR = 0.05
USD_TX_COST = 0.005
# 세 번 모두 체결될 때 전체 계좌 대비 최대 SPY 7.5%, QQQ 5.5%, SOXX 3.0%.
TRANCHE_WEIGHTS = {"SPY": 0.025, "QQQ": 0.055 / 3.0, "SOXX": 0.01}


class StaticGoldilocksEngine(BacktestEngine):
    """레짐을 Goldilocks로 고정한다."""

    def _get_regime(self, *args, **kwargs):
        del args, kwargs
        return "Goldilocks", {"Goldilocks": 1.0}, "Goldilocks", 1.0, 1.0, 1.0


@dataclass
class ReactiveResult:
    returns: pd.Series
    entries: dict[str, int]
    exits: dict[str, int]
    tranche_buys: dict[str, int]
    tx_cost_total: float
    base_sales_total: float
    min_warehouse_weight: float


def _stress_inputs(prices: pd.Series) -> pd.DataFrame:
    """당일까지 관측된 가격만으로 급락 폭과 자산별 1차선을 계산한다."""
    p = prices.astype(float).ffill()
    high = p.rolling(63, min_periods=20).max()
    drawdown = 1.0 - p / high
    daily_vol = p.pct_change().rolling(20, min_periods=20).std()
    expected_20d_move = daily_vol * np.sqrt(20.0)
    first_level = pd.concat(
        [pd.Series(0.10, index=p.index), expected_20d_move], axis=1
    ).max(axis=1)
    return pd.DataFrame(
        {"price": p, "high": high, "drawdown": drawdown, "first_level": first_level}
    )


def static_warehouse_returns(base_returns: pd.Series, cash_prices: pd.Series) -> pd.Series:
    """85% 고정 분산 + 15% 단기채권으로 시작하고 둘 사이를 재조정하지 않는다."""
    idx = base_returns.index.intersection(cash_prices.dropna().index)
    base_value = (1.0 + base_returns.reindex(idx).fillna(0.0)).cumprod()
    cash_returns = cash_prices.reindex(idx).ffill().pct_change().fillna(0.0)
    cash_value = (1.0 + cash_returns).cumprod()
    total = (1.0 - INITIAL_WAREHOUSE) * base_value + INITIAL_WAREHOUSE * cash_value
    return total.pct_change().fillna(0.0)


def simulate_reactive_portfolio(
    base_returns: pd.Series,
    risky_prices: pd.DataFrame,
    cash_prices: pd.Series,
    *,
    allow_base_sales: bool,
    tx_cost: float = USD_TX_COST,
) -> ReactiveResult:
    """고정 분산·BIL·급락매수 세 장부를 합쳐 실제 자금 이동을 모사한다.

    신호는 전 거래일 종가로 만들고 거래는 오늘 종가로 체결한다. cash-only는 BIL이
    전체 자산의 5%에 닿으면 추가 매수를 멈춘다. sell-base는 부족액만 고정 분산 장부에서
    빼며, 회복 매도 시 원래 자금 출처 비율대로 고정 분산/BIL 장부에 돌려준다.
    """
    missing = set(TRANCHE_WEIGHTS) - set(risky_prices.columns)
    if missing:
        raise ValueError(f"missing risky prices: {sorted(missing)}")

    idx = base_returns.index.intersection(cash_prices.dropna().index)
    for ticker in TRANCHE_WEIGHTS:
        idx = idx.intersection(risky_prices[ticker].dropna().index)
    idx = idx.sort_values()
    if len(idx) < 2:
        return ReactiveResult(pd.Series(dtype=float), {}, {}, {}, 0.0, 0.0, 0.0)

    base_r = base_returns.reindex(idx).fillna(0.0)
    cash_p = cash_prices.reindex(idx).ffill()
    risky = risky_prices.reindex(idx).ffill()
    stress = {ticker: _stress_inputs(risky[ticker]).reindex(idx) for ticker in TRANCHE_WEIGHTS}

    base_value = 1.0 - INITIAL_WAREHOUSE
    cash_value = INITIAL_WAREHOUSE
    asset_values = {ticker: 0.0 for ticker in TRANCHE_WEIGHTS}
    base_funding = {ticker: 0.0 for ticker in TRANCHE_WEIGHTS}
    cash_funding = {ticker: 0.0 for ticker in TRANCHE_WEIGHTS}
    tranches = {ticker: 0 for ticker in TRANCHE_WEIGHTS}
    reference_peak = {ticker: np.nan for ticker in TRANCHE_WEIGHTS}
    entries = {ticker: 0 for ticker in TRANCHE_WEIGHTS}
    exits = {ticker: 0 for ticker in TRANCHE_WEIGHTS}
    tranche_buys = {ticker: 0 for ticker in TRANCHE_WEIGHTS}
    tx_paid = base_sales_total = 0.0
    min_warehouse_weight = INITIAL_WAREHOUSE
    values = [1.0]

    for i in range(1, len(idx)):
        date, prev_date = idx[i], idx[i - 1]
        base_value *= 1.0 + float(base_r.loc[date])
        cash_value *= float(cash_p.loc[date] / cash_p.loc[prev_date])
        for ticker in TRANCHE_WEIGHTS:
            asset_values[ticker] *= float(risky.loc[date, ticker] / risky.loc[prev_date, ticker])

        recovered: set[str] = set()
        for ticker in TRANCHE_WEIGHTS:
            sig = stress[ticker].loc[prev_date]
            if (
                tranches[ticker] > 0
                and np.isfinite(reference_peak[ticker])
                and float(sig["price"]) >= 0.95 * reference_peak[ticker]
            ):
                gross = asset_values[ticker]
                cost = gross * tx_cost
                net = gross - cost
                funding = base_funding[ticker] + cash_funding[ticker]
                base_share = base_funding[ticker] / funding if funding > 0 else 0.0
                base_value += net * base_share
                cash_value += net * (1.0 - base_share)
                tx_paid += cost
                asset_values[ticker] = 0.0
                base_funding[ticker] = cash_funding[ticker] = 0.0
                tranches[ticker] = 0
                reference_peak[ticker] = np.nan
                exits[ticker] += 1
                recovered.add(ticker)

        total = base_value + cash_value + sum(asset_values.values())
        requested: dict[str, tuple[float, int, float]] = {}
        for ticker, tranche_weight in TRANCHE_WEIGHTS.items():
            if ticker in recovered:
                continue
            sig = stress[ticker].loc[prev_date]
            if not (np.isfinite(sig["first_level"]) and np.isfinite(sig["drawdown"])):
                continue
            base_line = float(sig["first_level"])
            reached = sum(
                float(sig["drawdown"]) >= base_line * multiplier
                for multiplier in (1.0, 1.5, 2.0)
            )
            new_levels = reached - tranches[ticker]
            if new_levels > 0:
                requested[ticker] = (total * tranche_weight * new_levels, new_levels, float(sig["high"]))

        requested_total = sum(v[0] for v in requested.values())
        if requested_total > 0:
            cash_available = max(cash_value - CASH_FLOOR * total, 0.0)
            cash_to_use = min(cash_available, requested_total)
            base_to_use = 0.0
            if allow_base_sales:
                base_to_use = min(requested_total - cash_to_use, base_value)
            funded_total = cash_to_use + base_to_use
            fill_ratio = min(funded_total / requested_total, 1.0)

            if funded_total > 0:
                cash_value -= cash_to_use
                base_value -= base_to_use
                base_sales_total += base_to_use
                for ticker, (request, new_levels, peak) in requested.items():
                    funded = request * fill_ratio
                    share = request / requested_total
                    from_cash = cash_to_use * share
                    from_base = base_to_use * share
                    cost = funded * tx_cost
                    asset_values[ticker] += funded - cost
                    cash_funding[ticker] += from_cash
                    base_funding[ticker] += from_base
                    tx_paid += cost
                    if tranches[ticker] == 0:
                        entries[ticker] += 1
                        reference_peak[ticker] = peak
                    tranches[ticker] += new_levels
                    tranche_buys[ticker] += new_levels

        total = base_value + cash_value + sum(asset_values.values())
        min_warehouse_weight = min(min_warehouse_weight, cash_value / total if total > 0 else 0.0)
        values.append(total)

    value = pd.Series(values, index=idx)
    return ReactiveResult(
        returns=value.pct_change().fillna(0.0),
        entries=entries,
        exits=exits,
        tranche_buys=tranche_buys,
        tx_cost_total=tx_paid,
        base_sales_total=base_sales_total,
        min_warehouse_weight=min_warehouse_weight,
    )


def _run_engine(cls, config, universe_px, signal_px, fred_history):
    rb = config.get("rebalancing", {})
    return cls(
        config=config, universe_px=universe_px, signal_px=signal_px,
        start=START, end=END, rebal_freq="W-FRI", tx_cost=0.001,
        tx_cost_usd=USD_TX_COST,
        drift_threshold=float(rb.get("drift_threshold", 0.015)),
        cooldown_days=int(rb.get("min_rebalance_interval_days", 0)),
        fred_history=fred_history,
    ).run()


def metric_row(label: str, returns: pd.Series) -> dict[str, float]:
    m = compute_metrics(returns)
    r3 = rolling_cagr(returns, 3.0)
    r5 = rolling_cagr(returns, 5.0)
    rec = recovery_duration(returns)
    return {
        "strategy": label, "cagr": m.get("cagr", 0.0),
        "ulcer": m.get("ulcer", 0.0), "martin": m.get("martin", 0.0),
        "maxdd": m.get("max_drawdown", 0.0),
        "r3_worst": r3["worst"], "r3_median": r3["median"],
        "r5_worst": r5["worst"], "r5_median": r5["median"],
        "max_underwater": rec["max_underwater_days"],
        "maxdd_recovery": rec["maxdd_recovery_days"],
    }


def _print_rows(rows: list[dict[str, float]], title: str) -> None:
    print(f"\n{title} — 장기보유자 고정 4지표")
    header = (
        f"{'strategy':<24} {'3y worst':>9} {'3y med':>8} {'5y worst':>9} "
        f"{'5y med':>8} {'Ulcer':>7} {'Martin':>7} {'회복일':>7} {'최장UW':>7} {'CAGR':>7}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        recovery = "미회복" if row["maxdd_recovery"] < 0 else str(row["maxdd_recovery"])
        print(
            f"{row['strategy']:<24} {row['r3_worst']:>8.1%} {row['r3_median']:>8.1%} "
            f"{row['r5_worst']:>8.1%} {row['r5_median']:>8.1%} "
            f"{row['ulcer']:>7.2f} {row['martin']:>7.2f} {recovery:>7} "
            f"{int(row['max_underwater']):>7} {row['cagr']:>7.1%}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--use-cache", action="store_true",
                        help="기존 parquet 가격 캐시 사용(기본은 새로 다운로드)")
    parser.add_argument("--include-current", action="store_true",
                        help="현행 예측형 기준선도 재실행(매우 느림)")
    args = parser.parse_args()

    with open(ROOT / "trading" / "config.yaml") as f:
        base = yaml.safe_load(f)
    data_config = copy.deepcopy(base)
    data_config["universe"]["SOXX"] = {
        "name": "iShares Semiconductor ETF", "currency": "USD",
        "exec_account": "USD", "asset_class": "dip_experiment_only",
    }

    print(f"가격 데이터 로딩 [{START} ~ {END}] (cache={args.use_cache})")
    universe_px, signal_px = load_all_prices(data_config, START, END, use_cache=args.use_cache)
    fred_history = fetch_fred_history(START, END) if args.include_current else pd.DataFrame()

    no_vol = copy.deepcopy(data_config)
    no_vol.setdefault("vol_targeting", {})["enabled"] = False
    current = None
    if args.include_current:
        print("현행 전략 실행...")
        current = _run_engine(BacktestEngine, data_config, universe_px, signal_px, fred_history)
    print("예측 없는 고정 분산 전략 실행...")
    static = _run_engine(StaticGoldilocksEngine, no_vol, universe_px, signal_px, fred_history)

    risky = pd.DataFrame({
        "SPY": signal_px["SPY"], "QQQ": universe_px["379810"],
        "SOXX": universe_px["SOXX"],
    })
    cash = universe_px["469830"]
    cash_only = simulate_reactive_portfolio(static["returns"], risky, cash,
                                            allow_base_sales=False)
    sell_base = simulate_reactive_portfolio(static["returns"], risky, cash,
                                             allow_base_sales=True)
    variants = {
        "static+warehouse": static_warehouse_returns(static["returns"], cash),
        "reactive-cash-only": cash_only.returns,
        "reactive-sell-base": sell_base.returns,
    }
    if current is not None:
        variants = {"current": current["returns"], **variants}
    _print_rows(
        [metric_row(label, returns.loc[:REFERENCE_END]) for label, returns in variants.items()],
        f"기존 검증기간 {START}~{REFERENCE_END}",
    )
    _print_rows(
        [metric_row(label, returns) for label, returns in variants.items()],
        f"확장기간 {START}~{END}",
    )

    print("\n급락 대응 작동 내역")
    for label, result in (("cash-only", cash_only), ("sell-base", sell_base)):
        print(
            f"{label:<10} 진입 {sum(result.entries.values()):>2}회 | "
            f"회복매도 {sum(result.exits.values()):>2}회 | "
            f"분할매수 {sum(result.tranche_buys.values()):>2}회 | "
            f"최저 창고 {result.min_warehouse_weight:.1%} | "
            f"기본자산 매도 {result.base_sales_total:.2%} | 비용 {result.tx_cost_total:.2%}"
        )
        print("  " + ", ".join(
            f"{ticker}: 진입{result.entries[ticker]}/매도{result.exits[ticker]}/분할{result.tranche_buys[ticker]}"
            for ticker in TRANCHE_WEIGHTS
        ))


if __name__ == "__main__":
    main()
