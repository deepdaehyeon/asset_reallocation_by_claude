"""현행 참고값과 예측 없는 고정 포트폴리오 두 종류를 고정 4지표로 비교한다.

현행 시스템은 일별 HMM/RF 재학습 때문에 이 스크립트에서 다시 실행하지 않고, 동일 기간의
개별주 제거·drift 5% 검증값(docs/experiment_2026-07-04_voltarget_reduction_dest.md)을
참고선으로 표시한다. 고정 후보는 HMM·blend·vol targeting·core30·drawdown scaling·class caps를 끄고
현재 drift threshold/cooldown과 계좌 라우팅·거래비용만 유지한다.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "trading"))
sys.path.insert(0, str(ROOT / "backtest"))
sys.path.insert(0, str(ROOT / "scripts"))

from data import load_all_prices  # noqa: E402
from engine import BacktestEngine  # noqa: E402
from metrics import compute_metrics, recovery_duration, rolling_cagr  # noqa: E402
from compare_rule_timing_ab import crisis_maxdd  # noqa: E402


START = "2010-01-01"
END = "2025-04-30"
CRISIS_WINDOWS = {
    "COVID": ("2020-02-19", "2020-04-30"),
    "Bear22": ("2022-01-01", "2022-12-31"),
}

# 2026-06-14 풀 시스템의 시간평균 배분. 제거된 equity_individual 11.3%는 2026-07-04
# 라이브 결정과 동일하게 equity_etf로 합쳤다. 당시 표에서 0.5% 미만으로 생략된 해외주식은
# developed 0.5% + emerging 0.3%로 두어 총합을 100%로 맞췄다.
STATIC_SYSTEM_AVERAGE = {
    "equity_etf": 0.411,
    "cash": 0.162,
    "gold": 0.119,
    "bond_krw": 0.078,
    "commodity": 0.077,
    "managed_futures": 0.055,
    "equity_factor": 0.043,
    "bond_tips": 0.037,
    "equity_sector": 0.010,
    "equity_developed": 0.005,
    "equity_emerging": 0.003,
}

# 과거 수치 최적화 없이 정한 단순 분산안: 주식 50%, 채권·단기채 30%, 실물/대안 20%.
SIMPLE_DIVERSIFIED = {
    "equity_etf": 0.35,
    "equity_factor": 0.05,
    "equity_developed": 0.05,
    "equity_emerging": 0.05,
    "bond_krw": 0.15,
    "bond_tips": 0.05,
    "cash": 0.10,
    "gold": 0.10,
    "commodity": 0.05,
    "managed_futures": 0.05,
}


def make_fixed_config(base: dict, target: dict[str, float]) -> dict:
    """모든 예측·동적 위험조절을 제거하고 목표비중+drift만 남긴다."""
    if abs(sum(target.values()) - 1.0) > 1e-9:
        raise ValueError("fixed target must sum to 1")
    cfg = copy.deepcopy(base)
    regimes = list(cfg["regime_targets"])
    cfg["regime_targets"] = {regime: dict(target) for regime in regimes}
    cfg.setdefault("hmm", {})["enabled"] = False
    cfg.setdefault("vol_targeting", {})["enabled"] = False
    cfg.setdefault("core_satellite", {})["enabled"] = False
    cfg.setdefault("risk", {})["drawdown_scaling_enabled"] = False
    cfg["class_max_weight"] = {}
    return cfg


def run_fixed(config: dict, universe_px: pd.DataFrame, signal_px: pd.DataFrame) -> pd.DataFrame:
    rb = config.get("rebalancing", {})
    return BacktestEngine(
        config=config,
        universe_px=universe_px,
        signal_px=signal_px,
        start=START,
        end=END,
        rebal_freq="W-FRI",
        tx_cost=0.001,
        tx_cost_usd=0.005,
        drift_threshold=float(rb.get("drift_threshold", 0.015)),
        cooldown_days=int(rb.get("min_rebalance_interval_days", 0)),
        fred_history=pd.DataFrame(),
    ).run()


def result_row(label: str, result: pd.DataFrame) -> dict[str, float]:
    returns = result["returns"].dropna()
    metrics = compute_metrics(returns)
    r3 = rolling_cagr(returns, 3.0)
    r5 = rolling_cagr(returns, 5.0)
    recovery = recovery_duration(returns)
    return {
        "strategy": label,
        "r3_worst": r3["worst"],
        "r3_median": r3["median"],
        "r5_worst": r5["worst"],
        "r5_median": r5["median"],
        "ulcer": metrics.get("ulcer", 0.0),
        "recovery": recovery["maxdd_recovery_days"],
        "max_uw": recovery["max_underwater_days"],
        "martin": metrics.get("martin", 0.0),
        "cagr": metrics.get("cagr", 0.0),
        "maxdd": metrics.get("max_drawdown", 0.0),
        "tx": float(result["tx_cost"].sum()),
        "rebalances": int(result["rebalanced"].sum()),
        "covid": crisis_maxdd(returns, *CRISIS_WINDOWS["COVID"]),
        "bear22": crisis_maxdd(returns, *CRISIS_WINDOWS["Bear22"]),
    }


def print_weights(label: str, target: dict[str, float]) -> None:
    print(f"\n{label}")
    for asset_class, weight in sorted(target.items(), key=lambda item: -item[1]):
        print(f"  {asset_class:<20} {weight:>6.1%}")


def print_results(rows: list[dict[str, float]]) -> None:
    print("\n예측 없는 고정 포트폴리오 비교")
    header = (
        f"{'strategy':<24} {'3y최악':>8} {'3y중앙':>8} {'5y최악':>8} {'5y중앙':>8} "
        f"{'Ulcer':>7} {'회복':>6} {'최장UW':>7} {'Martin':>7} {'CAGR':>7} "
        f"{'MaxDD':>8} {'COVID':>8} {'Bear22':>8} {'tx':>7} {'리밸':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['strategy']:<24} {row['r3_worst']:>7.1%} {row['r3_median']:>7.1%} "
            f"{row['r5_worst']:>7.1%} {row['r5_median']:>7.1%} {row['ulcer']:>7.2f} "
            f"{int(row['recovery']):>6} {int(row['max_uw']):>7} {row['martin']:>7.2f} "
            f"{row['cagr']:>7.1%} {row['maxdd']:>8.1%} {row['covid']:>8.1%} "
            f"{row['bear22']:>8.1%} {row['tx']:>7.2%} "
            f"{row['rebalances']:>6}"
        )


def main() -> None:
    with open(ROOT / "trading" / "config.yaml") as file:
        base = yaml.safe_load(file)

    print(f"가격 데이터 새 다운로드 [{START}~{END}]...")
    universe_px, signal_px = load_all_prices(
        config=base, start=START, end=END, use_cache=False
    )
    print_weights("고정안 A: 현행 시스템 시간평균", STATIC_SYSTEM_AVERAGE)
    print_weights("고정안 B: 단순 분산 50/30/20", SIMPLE_DIVERSIFIED)

    rows = []
    for label, target in (
        ("fixed-system-average", STATIC_SYSTEM_AVERAGE),
        ("fixed-simple-50/30/20", SIMPLE_DIVERSIFIED),
    ):
        print(f"\n[{label}] 실행...")
        config = make_fixed_config(base, target)
        rows.append(result_row(label, run_fixed(config, universe_px, signal_px)))
    print_results(rows)


if __name__ == "__main__":
    main()
