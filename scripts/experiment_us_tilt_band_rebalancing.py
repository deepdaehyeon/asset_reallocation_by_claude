"""미국 중심 70/15/15 고정 포트폴리오의 일별 밴드 리밸런싱을 비교한다.

목표 비중과 허용 범위는 실험 전에 사용자와 확정했으며 결과에 맞춰 조정하지 않는다.
레짐·변동성 조절·추가 낙폭 방어는 사용하지 않고 가격 변화로 생긴 비중 이탈만 본다.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "backtest"))

from data import download_prices  # noqa: E402
from metrics import compute_metrics, recovery_duration, rolling_cagr  # noqa: E402


START = "2010-01-01"
END = "2025-04-30"
TX_COST = 0.001

TARGETS = {
    "SPY": 0.45,
    "QQQ": 0.15,
    "SOXX": 0.05,
    "XLE": 0.05,
    "IEF": 0.10,
    "BIL": 0.05,
    "GLD": 0.15,
}

ASSET_BANDS = {
    "SPY": (0.40, 0.50),
    "QQQ": (0.12, 0.18),
    "SOXX": (0.04, 0.06),
    "XLE": (0.04, 0.06),
    "IEF": (0.08, 0.12),
    "BIL": (0.03, 0.07),
    "GLD": (0.12, 0.18),
}

GROUPS = {
    "equity": (frozenset(("SPY", "QQQ", "SOXX", "XLE")), (0.65, 0.75)),
    "defense": (frozenset(("IEF", "BIL")), (0.12, 0.18)),
    "gold": (frozenset(("GLD",)), (0.12, 0.18)),
}


@dataclass(frozen=True)
class SimulationResult:
    frame: pd.DataFrame
    triggers: tuple[str, ...]


def validate_policy() -> None:
    if abs(sum(TARGETS.values()) - 1.0) > 1e-12:
        raise ValueError("targets must sum to one")
    if set(TARGETS) != set(ASSET_BANDS):
        raise ValueError("targets and bands must contain the same assets")
    for ticker, target in TARGETS.items():
        low, high = ASSET_BANDS[ticker]
        if not low < target < high:
            raise ValueError(f"target must be inside band: {ticker}")
    grouped = set().union(*(assets for assets, _ in GROUPS.values()))
    if grouped != set(TARGETS):
        raise ValueError("every asset must belong to exactly one declared group")
    if sum(len(assets) for assets, _ in GROUPS.values()) != len(grouped):
        raise ValueError("groups must not overlap")


def breached_reasons(weights: dict[str, float]) -> tuple[str, ...]:
    reasons: list[str] = []
    for ticker, (low, high) in ASSET_BANDS.items():
        weight = weights.get(ticker, 0.0)
        if weight < low or weight > high:
            reasons.append(ticker)
    for name, (assets, (low, high)) in GROUPS.items():
        weight = sum(weights.get(ticker, 0.0) for ticker in assets)
        if weight < low or weight > high:
            reasons.append(f"group:{name}")
    return tuple(reasons)


def _is_monitor_date(index: pd.DatetimeIndex, position: int, frequency: str) -> bool:
    if frequency == "daily":
        return True
    if frequency == "monthly":
        return position == len(index) - 1 or index[position].month != index[position + 1].month
    if frequency == "annual":
        return position == len(index) - 1 or index[position].year != index[position + 1].year
    if frequency == "never":
        return False
    raise ValueError(f"unsupported frequency: {frequency}")


def simulate(prices: pd.DataFrame, frequency: str, use_bands: bool) -> SimulationResult:
    """종가로 확인하고 같은 종가에 목표비중 복귀한다고 가정한다."""
    validate_policy()
    prices = prices[list(TARGETS)].dropna()
    if len(prices) < 2:
        raise ValueError("at least two complete price rows are required")

    values = pd.Series(TARGETS, dtype=float)
    previous = prices.iloc[0]
    rows = [{"date": prices.index[0], "value": 1.0, "rebalanced": True, "tx_cost": 0.0}]
    all_triggers: list[str] = []

    for position in range(1, len(prices)):
        date = prices.index[position]
        current = prices.iloc[position]
        values = values * (current / previous)
        total = float(values.sum())
        weights = (values / total).to_dict()

        monitor = _is_monitor_date(prices.index, position, frequency)
        reasons = breached_reasons(weights) if monitor and use_bands else ()
        do_rebalance = monitor and (bool(reasons) if use_bands else True)
        cost = 0.0
        if do_rebalance:
            turnover = sum(abs(weights[t] - TARGETS[t]) for t in TARGETS) / 2.0
            cost = turnover * TX_COST
            total *= 1.0 - cost
            values = pd.Series({ticker: total * weight for ticker, weight in TARGETS.items()})
            all_triggers.extend(reasons or (f"calendar:{frequency}",))

        rows.append({
            "date": date,
            "value": total,
            "rebalanced": do_rebalance,
            "tx_cost": cost,
        })
        previous = current

    frame = pd.DataFrame(rows).set_index("date")
    frame["returns"] = frame["value"].pct_change().fillna(0.0)
    frame["drawdown"] = frame["value"] / frame["value"].cummax() - 1.0
    return SimulationResult(frame=frame, triggers=tuple(all_triggers))


def result_row(name: str, result: SimulationResult) -> dict[str, float]:
    returns = result.frame["returns"]
    metrics = compute_metrics(returns)
    r3 = rolling_cagr(returns, 3.0)
    r5 = rolling_cagr(returns, 5.0)
    recovery = recovery_duration(returns)
    return {
        "strategy": name,
        "r3_worst": r3["worst"],
        "r3_median": r3["median"],
        "r5_worst": r5["worst"],
        "r5_median": r5["median"],
        "ulcer": metrics["ulcer"],
        "recovery": recovery["maxdd_recovery_days"],
        "max_uw": recovery["max_underwater_days"],
        "martin": metrics["martin"],
        "cagr": metrics["cagr"],
        "maxdd": metrics["max_drawdown"],
        "cost": float(result.frame["tx_cost"].sum()),
        "rebalances": int(result.frame["rebalanced"].sum()) - 1,
    }


def print_results(rows: list[dict[str, float]]) -> None:
    header = (
        f"{'strategy':<20} {'3y최악':>8} {'3y중앙':>8} {'5y최악':>8} {'5y중앙':>8} "
        f"{'Ulcer':>7} {'회복':>6} {'최장UW':>7} {'Martin':>7} {'CAGR':>7} "
        f"{'MaxDD':>8} {'비용':>7} {'리밸':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['strategy']:<20} {row['r3_worst']:>7.1%} {row['r3_median']:>7.1%} "
            f"{row['r5_worst']:>7.1%} {row['r5_median']:>7.1%} {row['ulcer']:>7.2f} "
            f"{int(row['recovery']):>6} {int(row['max_uw']):>7} {row['martin']:>7.2f} "
            f"{row['cagr']:>7.1%} {row['maxdd']:>8.1%} {row['cost']:>7.2%} "
            f"{row['rebalances']:>6}"
        )


def main() -> None:
    print(f"가격 데이터 새 다운로드 [{START}~{END}]...")
    prices = download_prices(list(TARGETS), START, END, use_cache=False)
    variants = (
        ("buy-and-hold", "never", False),
        ("annual-calendar", "annual", False),
        ("monthly-band", "monthly", True),
        ("daily-band", "daily", True),
    )
    results = [(name, simulate(prices, frequency, use_bands)) for name, frequency, use_bands in variants]
    print_results([result_row(name, result) for name, result in results])
    for name, result in results:
        if "band" in name:
            counts = pd.Series(result.triggers).value_counts().to_dict()
            print(f"{name} 트리거: {counts}")


if __name__ == "__main__":
    main()
