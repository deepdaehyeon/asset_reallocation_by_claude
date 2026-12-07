"""자동 자산 배분 시스템 진입점.

모드:
  monitor  — 시장 분석 + 레짐 감지 + 계좌별 트리거 계산 → state.json 저장 (주문 없음)
  krw      — state.json의 trigger_krw 확인 → KRW 계좌(국장)만 리밸런싱 실행
  usd      — state.json의 trigger_usd 확인 → USD 계좌(미장)만 리밸런싱 실행

권장 cron (KST, 2026-06-19 변경 — 국장/미장이 서로 다른 시각의 모니터링 결과를 써서
drift가 어긋나던 문제 방지: 하루 한 번만 모니터링하고 양쪽이 그 결과를 같이 씀):
  월        05:00   python run.py --mode monitor   # 주말 동안 묵은 trigger 새로고침
                                                     #   (월 10:00 krw의 stale 방지용, 거래 없음)
  화~토     05:00   python run.py --mode monitor   # 미장 마감 1시간 전(비서머타임 기준)
            (직후)  python run.py --mode usd       # → 곧바로 미장 실행 (run_usd.sh가 체인)
  월~금     10:00   python run.py --mode krw       # 국장 실행 (그날 05:00 monitor 결과 사용)
"""
import argparse
import os
import sys
import warnings
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml
from sklearn.exceptions import ConvergenceWarning

from executor import KisRebalancer, load_state, save_state
from features import compute_feature_matrix, compute_features, compute_rolling_correlation
from fetcher import fetch_fred_data, fetch_signal_prices
from messenger import Messenger
from portfolio import (
    apply_class_caps,
    apply_dynamic_class_caps,
    apply_risk_controls,
    apply_core_satellite,
    apply_synthetic_reallocation,
    apply_vol_targeting,
    blend_regime_targets,
    compute_drift,
    compute_portfolio_ewma_vol,
    derive_account_weights,
    enforce_buffer_floor,
    merge_to_total_weights,
)
from regime import (
    DEFAULT_REGIME,
    REGIMES,
    AnomalyDetector,
    BalancedRFClassifier,
    HmmRegimeClassifier,
    RegimeFilter,
    apply_blend_smoothing,
    apply_corroboration_gate,
    compute_combined_confidence,
    compute_rule_confidence,
    detect_regime,
    ensemble_regime,
)
from settlement import SettlementTracker

BASE_DIR = Path(__file__).parent
LOCK_FILE = BASE_DIR / ".run.lock"

# hmmlearn EM 수렴 경고는 빈번하며, 실행 로그 가독성을 해친다.
warnings.filterwarnings("ignore", message="Model is not converging.*")


# ── 프로세스 락 ───────────────────────────────────────────────────────────────

def _acquire_lock() -> bool:
    """락 파일 획득. 이미 실행 중이면 False 반환."""
    if LOCK_FILE.exists():
        try:
            pid = int(LOCK_FILE.read_text().strip())
            # PID가 살아있으면 충돌
            os.kill(pid, 0)
            return False
        except (ValueError, ProcessLookupError, PermissionError):
            # PID 파일이 stale하면 덮어쓴다
            pass
    LOCK_FILE.write_text(str(os.getpid()))
    return True


def _release_lock() -> None:
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="자산 배분 자동화 시스템")
    parser.add_argument(
        "--mode",
        choices=["monitor", "krw", "usd"],
        required=True,
        help="monitor: 분석+트리거저장 / krw: 국장실행 / usd: 미장실행",
    )
    parser.add_argument("--dry-run", action="store_true", help="주문 없이 레짐/비중만 출력")
    parser.add_argument("--force", action="store_true", help="쿨다운 무시하고 즉시 실행 (수동 보정용)")
    parser.add_argument("--config", default=str(BASE_DIR / "config.yaml"))
    return parser.parse_args()


# ── 트리거 판단 ───────────────────────────────────────────────────────────────

def _compute_trigger(
    drift: float,
    regime_changed: bool,
    drawdown: float,
    last_rebalanced_at: Optional[str],
    config: dict,
    has_deferred: bool = False,
    has_failed_sell: bool = False,
) -> Tuple[bool, str]:
    """
    리밸런싱 트리거 여부를 결정한다.

    우선순위:
      1. 드로우다운 비상 (moderate 이하) → 쿨다운 무시하고 즉시 트리거
      2. 미완료 매도 존재 → 쿨다운 무시하고 즉시 트리거
      3. 미처리 지연 매수 존재 → 쿨다운 무시하고 즉시 트리거
      4. 쿨다운 미경과 → 스킵
      5. 레짐 전환 확정
      6. drift > drift_threshold
    """
    risk_cfg = config.get("risk", {})
    thresholds = risk_cfg["drawdown_thresholds"]
    if risk_cfg.get("drawdown_emergency_trigger", True) and drawdown <= thresholds["moderate"]:
        return True, f"drawdown_emergency({drawdown:.1%})"

    if has_failed_sell:
        return True, "failed_sells"

    if has_deferred:
        return True, "deferred_buys"

    min_days = int(config.get("rebalancing", {}).get("min_rebalance_interval_days", 7))
    if last_rebalanced_at:
        # 달력일 기준 — "1일 쿨다운"은 "다음 달력일까지 대기"를 의미
        days_since = (datetime.now().date() - datetime.fromisoformat(last_rebalanced_at).date()).days
        if days_since < min_days:
            return False, f"cooldown({days_since}d/{min_days}d)"

    if regime_changed and config.get("rebalancing", {}).get("regime_change_trigger", True):
        return True, "regime_change"

    threshold = float(config["rebalancing"]["drift_threshold"])
    if drift > threshold:
        return True, f"drift({drift:.1%})"

    return False, f"no_trigger(drift={drift:.1%})"


def _resolve_strategy_targets(config: dict, blend_probs: dict) -> dict:
    """고정 포트폴리오가 켜져 있으면 예측 결과를 무시하고 고정 목표를 반환한다."""
    fixed = config.get("fixed_portfolio", {}) or {}
    if fixed.get("enabled", False):
        targets = {k: float(v) for k, v in (fixed.get("targets") or {}).items()}
        if not targets:
            raise ValueError("fixed_portfolio.enabled=true but targets are empty")
        if abs(sum(targets.values()) - 1.0) > 1e-9:
            raise ValueError("fixed_portfolio targets must sum to 1")
        if any(weight < 0 for weight in targets.values()):
            raise ValueError("fixed_portfolio targets must be non-negative")
        return targets
    return blend_regime_targets(blend_probs, config)


def _compute_side_drifts(
    current_weights: Dict[str, float],
    target_usd: Dict[str, float],
    target_krw: Dict[str, float],
    total_usd_krw: float,
    total_krw_only: float,
    equivalence_groups: list | None = None,
) -> Tuple[float, float]:
    """
    전체 포트폴리오 기준 drift를 한 번만 계산해 KRW/USD 양쪽에 동일하게 적용한다
    (백테스트와 동일한 기준). 계좌별로 각자 총액 기준 재정규화해서 비교하면
    분모가 작아져 같은 절대 drift가 부풀려지고, 라이브가 백테스트보다 훨씬 자주
    트리거되는 원인이 된다.

    equivalence_groups: 경제적 동일 자산 묶음. 같은 나스닥(QQQ↔379810) 등을 통화만
    바꿔 재배치하는 것을 drift로 세지 않아 쓸데없는 통화 왕복 회전을 막는다(역합성 부작용).
    """
    merged_target = merge_to_total_weights(target_usd, target_krw, total_usd_krw, total_krw_only)
    drift = compute_drift(current_weights, merged_target, groups=equivalence_groups)
    return drift, drift


def _report_benchmark_alpha(state, rebalancer, total_all_krw, spy_prices=None) -> str:
    """S&P500(SPY) 벤치마크 대비 알파 계산·저장·출력. 리포트용 한 줄 반환(실패 시 '').

    spy_prices(signal DataFrame)에 SPY가 있으면 재사용, 없으면 SPY만 재조회.
    입출금(net_flow)은 rebalancer가 이번 실행에 감지한 값을 재사용(peak 보정과 동일 소스,
    processed_through로 같은 날 중복 방지). 매매 로직 미영향.
    """
    try:
        from benchmark import update_benchmark, format_alpha_line
        if spy_prices is None or "SPY" not in getattr(spy_prices, "columns", []):
            spy_prices = fetch_signal_prices(["SPY"], lookback_days=10)
        spy_usd = float(spy_prices["SPY"].dropna().iloc[-1])
        spy_krw = spy_usd * float(getattr(rebalancer, "usd_krw", 0.0) or 0.0)
        net_flow = float(getattr(rebalancer, "_last_net_flow_krw", 0.0) or 0.0)
        info = update_benchmark(state, float(total_all_krw), spy_krw, net_flow)
        if info:
            state["last_alpha"] = info
        line = format_alpha_line(info)
        if line:
            print(f"    📊 {line}")
        return line
    except Exception as e:
        print(f"    [벤치마크 스킵] {type(e).__name__}: {e}")
        return ""


# ── 파이프라인 단계 ───────────────────────────────────────────────────────────

def _run_market_analysis(config: dict, state: dict) -> dict:
    """
    단계 1-3: 시장 데이터 수집 → 피처 계산 → 레짐 감지.

    Returns dict:
        features, regime, blend_probs, combined_conf, regime_changed, regime_filter
    """
    print("━" * 50)
    print("[1] 시장 데이터 수집 중...")
    signal_cfg = config["signal"]
    hmm_cfg = config.get("hmm", {})
    hmm_enabled = hmm_cfg.get("enabled", True)
    hmm_lookback = hmm_cfg.get("lookback_days", 500) if hmm_enabled else 0
    effective_lookback = max(signal_cfg["lookback_days"], hmm_lookback)

    prices = fetch_signal_prices(
        tickers=signal_cfg["tickers"],
        lookback_days=effective_lookback,
    )
    print(f"    수집 기간  : {len(prices)}일")

    fred_data = fetch_fred_data()
    if fred_data:
        print(f"    FRED 조회  : {', '.join(fred_data.keys())}")

    print("[2] 피처 계산 중...")
    _fs_cfg = config.get("feature_smoothing", {}) or {}
    _smooth_window = int(_fs_cfg.get("window", 0)) if _fs_cfg.get("enabled") else 0
    _smooth_features = list(_fs_cfg.get("features", [])) if _fs_cfg.get("enabled") else None
    features = compute_features(
        prices, fred_data or None,
        smooth_window=_smooth_window, smooth_features=_smooth_features,
    )
    print(f"    momentum_1m : {features['momentum_1m']:+.2%}")
    print(f"    momentum_3m : {features['momentum_3m']:+.2%}")
    print(f"    realized_vol: {features['realized_vol']:.2%} (연환산)")
    print(f"    VIX         : {features['vix']:.1f}")
    print(f"    credit_signal: {features['credit_signal']:+.2%}")
    if "hy_spread" in features:
        print(f"    HY 스프레드 : {features['hy_spread']:.2f}% (FRED)")
    if "curve_10y2y" in features:
        print(f"    10Y-2Y 커브 : {features['curve_10y2y']:+.2f}% (FRED)")

    avg_corr = compute_rolling_correlation(prices)
    if avg_corr > 0.8:
        print(f"    [경고] 자산 간 평균 상관계수 {avg_corr:.2f} > 0.8 → 포지션 60% 축소 적용")
    else:
        print(f"    자산 간 상관계수: {avg_corr:.2f}")

    print("[3] 레짐 감지 중...")
    rule_regime = detect_regime(features)
    hmm_min = hmm_cfg.get("min_samples", 100)
    override_thr = hmm_cfg.get("override_threshold", 0.60)
    predict_lookback = hmm_cfg.get("predict_lookback", 60)
    feature_matrix = compute_feature_matrix(
        prices,
        smooth_window=_smooth_window,
        smooth_features=_smooth_features,
        optional_min_coverage=float(hmm_cfg.get("optional_feature_min_coverage", 0.80)),
        optional_min_observations=int(hmm_cfg.get("optional_feature_min_observations", hmm_min)),
    )
    expected_matrix_rows = max(len(prices) - 63, 1)
    matrix_coverage = len(feature_matrix) / expected_matrix_rows
    min_matrix_coverage = float(hmm_cfg.get("min_matrix_coverage", 0.70))
    feature_data_valid = (
        len(feature_matrix) >= hmm_min and matrix_coverage >= min_matrix_coverage
    )
    model_data_valid = not hmm_enabled or feature_data_valid
    model_data_reason = "ok"
    if hmm_enabled and not model_data_valid:
        model_data_reason = (
            f"HMM 학습표 {len(feature_matrix)}/{expected_matrix_rows}일 "
            f"(최소 {hmm_min}일·커버리지 {min_matrix_coverage:.0%})"
        )
    raw_regime = rule_regime
    hmm_probs: dict = {}
    hmm_only_probs: dict = {}  # RF 블렌드 전 순수 HMM 확률 (Slack 표시용)
    rf_only_probs: dict = {}   # 순수 RF 확률 (Slack 표시용)

    rf_enabled = hmm_cfg.get("rf_enabled", True)
    rf_weight = float(hmm_cfg.get("rf_weight", 0.40))

    # 이상 탐지 점수 — 신뢰도 패널티(아래)와 blend 평활의 신뢰도 가변 감쇠에
    # 모두 쓰이므로 먼저 계산한다. IsolationForest: 현재 시장이 학습 분포에서
    # 벗어난 정도(unsupervised, detect_regime 자기참조 없음). 출력은 원위치 유지.
    anomaly_cfg = config.get("anomaly", {})
    anomaly_score = 0.0
    if anomaly_cfg.get("enabled", True) and feature_data_valid:
        anomaly_det = AnomalyDetector(
            contamination=float(anomaly_cfg.get("contamination", 0.05))
        )
        anomaly_det.fit(feature_matrix)
        anomaly_score = anomaly_det.anomaly_score(features)

    crisis_data_override = False
    if hmm_enabled and model_data_valid:
        unsupervised_mapping = hmm_cfg.get("unsupervised_mapping", True)
        hmm_clf = HmmRegimeClassifier(
            unsupervised_mapping=unsupervised_mapping,
            mapping_weights=hmm_cfg.get("mapping_weights"),
            crisis_rvol_threshold=hmm_cfg.get("crisis_rvol_threshold"),
            crisis_rvol_ratio=hmm_cfg.get("crisis_rvol_ratio"),
            stabilize_mapping=hmm_cfg.get("stabilize_mapping", False),
            mapping_deadband=hmm_cfg.get("mapping_deadband", 0.75),
            min_covar=hmm_cfg.get("min_covar", 1e-3),
            fit_seeds=hmm_cfg.get("fit_seeds"),
        )
        hmm_clf.set_anchor(state.get("hmm_mapping_anchor"))
        import warnings
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=ConvergenceWarning)
            hmm_clf.fit(feature_matrix)

        # 매핑 안정성·legacy 폴백 빈도 추적 — state.json에 누적
        prev_mapping_raw = state.get("hmm_state_to_regime") or {}
        prev_mapping = {int(k): v for k, v in prev_mapping_raw.items()}
        new_mapping = hmm_clf.state_to_regime
        method = hmm_clf.mapping_method

        alignment = hmm_clf.alignment_stats
        if prev_mapping:
            # stabilize_mapping 이후에는 숫자 state ID가 재학습 때 바뀔 수 있으므로
            # 같은 번호끼리 비교하면 가짜 5/5가 발생한다. anchor로 매칭된 군집끼리
            # 의미 라벨을 비교한 수치를 우선 사용한다.
            if int(alignment.get("compared", 0)) > 0:
                changed_states = int(alignment["semantic_changes"])
                compared_states = int(alignment["compared"])
                align_str = (
                    f" (anchor 기준, 유지 {int(alignment['accepted'])}/{compared_states}, "
                    f"거리 평균/최대 {float(alignment['mean_distance']):.2f}/"
                    f"{float(alignment['max_distance']):.2f})"
                )
            else:
                changed_states = sum(
                    1 for s, r in new_mapping.items()
                    if s in prev_mapping and prev_mapping[s] != r
                )
                compared_states = HmmRegimeClassifier.N_STATES
                align_str = " (state ID 기준)"
            regime_diff = (
                set(new_mapping.values()) ^ set(prev_mapping.values())
            )
            diff_str = f" | 레짐 집합 변화 {sorted(regime_diff)}" if regime_diff else ""
            print(
                f"    매핑       : {method} | state 변화 "
                f"{changed_states}/{compared_states}{align_str}{diff_str}"
            )
        else:
            print(f"    매핑       : {method} (첫 학습)")

        total_runs = int(state.get("hmm_total_runs", 0)) + 1
        legacy_count = int(state.get("hmm_legacy_fallback_count", 0))
        if method != "unsupervised":
            legacy_count += 1
        if total_runs >= 5:
            print(
                f"    누적 legacy 사용: {legacy_count}/{total_runs} "
                f"({legacy_count / total_runs:.0%})"
            )

        state["hmm_state_to_regime"] = {str(s): r for s, r in new_mapping.items()}
        state["hmm_mapping_method"] = method
        state["hmm_total_runs"] = total_runs
        state["hmm_legacy_fallback_count"] = legacy_count
        # 다음 실행의 label-switching 정렬 기준(anchor) 갱신
        if hmm_cfg.get("stabilize_mapping", False) and method == "unsupervised":
            state["hmm_mapping_anchor"] = hmm_clf.current_anchor

        seq = feature_matrix.tail(predict_lookback)
        use_forward_hmm = bool(hmm_cfg.get("use_forward_hmm", False))
        if use_forward_hmm:
            horizon = int(hmm_cfg.get("forward_hmm_horizon", 1))
            hmm_probs = hmm_clf.predict_proba_forward(seq, horizon=horizon)
            hmm_label = f"HMM forward (h={horizon})"
        else:
            hmm_probs = hmm_clf.predict_proba(seq)
            hmm_label = "HMM 예측"
        hmm_only_probs = dict(hmm_probs)
        hmm_top = max(hmm_probs, key=hmm_probs.get)
        print(f"    규칙 기반  : {rule_regime}")
        print(
            f"    {hmm_label}   : {hmm_top} ({hmm_probs[hmm_top]:.0%}) | "
            + " / ".join(
                f"{r}:{p:.0%}"
                for r, p in sorted(hmm_probs.items(), key=lambda x: -x[1])
            )
        )

        if rf_enabled:
            rf_forward_window = int(hmm_cfg.get("rf_forward_window", 0))
            rf_label_mode = hmm_cfg.get("rf_label_mode", "rule_at_future")
            rf_clf = BalancedRFClassifier(
                forward_window=rf_forward_window,
                label_mode=rf_label_mode,
            )
            rf_clf.fit(feature_matrix)
            rf_probs = rf_clf.predict_proba(features)
            rf_only_probs = dict(rf_probs)
            rf_top = max(rf_probs, key=rf_probs.get)
            label_tag = f" [label={rf_clf.label_method}]" if rf_forward_window > 0 else ""
            print(
                f"    RF(balanced): {rf_top} ({rf_probs[rf_top]:.0%}) | "
                f"crisis={rf_probs.get('Crisis', 0):.0%}  "
                f"stag={rf_probs.get('Stagflation', 0):.0%}{label_tag}"
            )
            w = rf_weight
            raw = {r: (1 - w) * hmm_probs[r] + w * rf_probs[r] for r in REGIMES}
            total = sum(raw.values())
            hmm_probs = {r: v / total for r, v in raw.items()} if total > 0 else hmm_probs

        # 비-Crisis 디리스크 코로보레이션 게이트 (레버 C, raw blend에 적용 후 평활)
        cg_cfg = config.get("regime_filter", {}).get("corroboration_gate", {}) or {}
        if cg_cfg.get("enabled", False) and float(cg_cfg.get("gamma", 0.0)) > 0:
            hmm_probs = apply_corroboration_gate(
                hmm_probs, rule_regime, gamma=float(cg_cfg.get("gamma", 0.0)),
                crisis_priority_threshold=hmm_cfg.get("crisis_priority_threshold", None),
            )

        # blend EWMA 평활 (whipsaw 억제, 외부 비평 #6-c)
        rf_cfg = config.get("regime_filter", {})
        smoothing_alpha = float(rf_cfg.get("blend_smoothing_alpha", 0.0))
        prev_blend = state.get("prev_blend_probs") or {}
        # 신뢰도 가변 감쇠(옵트인): 레짐 신뢰도가 낮으면 새 blend 채택을 늦춘다.
        # raw blend(평활 전) + rule_regime 기준 신뢰도에 anomaly 패널티까지 반영.
        cs_cfg = rf_cfg.get("confidence_smoothing", {}) or {}
        conf_for_smoothing = None
        if cs_cfg.get("enabled", False):
            cs_penalty = float(anomaly_cfg.get("confidence_penalty", 0.5))
            cs_hmm_conf = hmm_probs.get(rule_regime) if hmm_probs else None
            cs_method = rf_cfg.get("confidence_method", "mean")
            conf_for_smoothing = compute_combined_confidence(
                compute_rule_confidence(features, rule_regime), cs_hmm_conf,
                method=cs_method,
            ) * (1.0 - cs_penalty * anomaly_score)
        if smoothing_alpha > 0 and prev_blend:
            hmm_probs = apply_blend_smoothing(
                hmm_probs, prev_blend, smoothing_alpha,
                confidence=conf_for_smoothing,
                conf_ref=float(cs_cfg.get("conf_ref", 0.4)),
                crisis_priority_threshold=hmm_cfg.get("crisis_priority_threshold", None),
            )
            top = max(hmm_probs, key=hmm_probs.get)
            cs_tag = f", conf={conf_for_smoothing:.0%}" if conf_for_smoothing is not None else ""
            print(f"    blend 평활 (α={smoothing_alpha}{cs_tag}): {top} {hmm_probs[top]:.0%}")
        state["prev_blend_probs"] = dict(hmm_probs)

        crisis_prio = hmm_cfg.get("crisis_priority_threshold", None)
        ensemble_final = ensemble_regime(
            rule_regime, hmm_probs, override_thr,
            crisis_priority_threshold=crisis_prio,
        )
        # 층 2 결론(docs/experiment_2026-05-31_regime_timing_layer2.md): rule이 ensemble보다
        # +3~5d 빠른 진입 → 서브기간 6/6 Sharpe 개선. acting regime은 rule, blend는 HMM 유지.
        timing_source = config.get("regime_filter", {}).get("regime_timing_source", "ensemble")
        raw_regime = rule_regime if timing_source == "rule" else ensemble_final
        if ensemble_final != rule_regime:
            tag = " (미채택, timing_source=rule)" if timing_source == "rule" else ""
            print(f"    앙상블 조정: {rule_regime} → {ensemble_final}{tag}")

        trans_entropy = hmm_clf.get_transition_entropy()
        if not (trans_entropy != trans_entropy):  # NaN 체크
            print(f"    전환 엔트로피: {trans_entropy:.3f} (0=안정 / 높을수록 불안정)")
    elif hmm_enabled:
        print(f"    [데이터 품질 차단] {model_data_reason}")
        prev_blend = state.get("prev_blend_probs") or {}
        if rule_regime == "Crisis":
            # 모델 입력이 깨져도 가격 기반 독립 위기 신호의 위험축소는 막지 않는다.
            hmm_probs = {r: (1.0 if r == "Crisis" else 0.0) for r in REGIMES}
            raw_regime = "Crisis"
            crisis_data_override = True
            print("    [위기 예외] 가격 기반 Crisis → 위험축소 목표만 허용")
        elif prev_blend and sum(float(prev_blend.get(r, 0.0)) for r in REGIMES) > 0:
            total_prev = sum(float(prev_blend.get(r, 0.0)) for r in REGIMES)
            hmm_probs = {r: float(prev_blend.get(r, 0.0)) / total_prev for r in REGIMES}
            prev_confirmed = state.get("confirmed_regime")
            raw_regime = prev_confirmed if prev_confirmed in REGIMES else DEFAULT_REGIME
            print("    [목표 동결] 직전 정상 blend 유지 — 위험증가 신호 생성 안 함")
        else:
            raw_regime = DEFAULT_REGIME
            print("    [초기 안전대기] 직전 정상 목표 없음 — 이번 실행 주문 차단")

    rule_conf = compute_rule_confidence(features, raw_regime)
    hmm_conf: Optional[float] = hmm_probs.get(raw_regime) if hmm_probs else None
    conf_method = config.get("regime_filter", {}).get("confidence_method", "mean")
    combined_conf = compute_combined_confidence(rule_conf, hmm_conf, method=conf_method)

    # 이상 탐지 결과 출력 (anomaly_score는 상단 HMM 블록 이전에 계산됨).
    if anomaly_cfg.get("enabled", True) and feature_data_valid:
        icon = " ⚠" if anomaly_score > 0.7 else ""
        print(f"    Anomaly    : {anomaly_score:.0%}{icon}")

    # anomaly_score로 신뢰도 패널티 — 높은 이상도 → 분류 신뢰도 하향
    raw_combined_conf = combined_conf
    penalty = float(anomaly_cfg.get("confidence_penalty", 0.5))
    combined_conf = combined_conf * (1.0 - penalty * anomaly_score)

    if hmm_conf is not None:
        anom_str = (
            f" | anomaly 패널티 -{(raw_combined_conf - combined_conf):.0%}"
            if anomaly_score > 0.01 else ""
        )
        print(
            f"    신뢰도     : {combined_conf:.0%}"
            f"  (규칙기반 {rule_conf:.0%} | HMM {hmm_conf:.0%}{anom_str})"
        )
    else:
        print(f"    신뢰도     : {combined_conf:.0%}  (규칙기반)")

    conf_threshold = config.get("regime_filter", {}).get("confidence_threshold", 0.40)
    if combined_conf < conf_threshold:
        # 폴백 목적지: 이전 확정 레짐 유지 (없으면 DEFAULT_REGIME).
        # 항상 Slowdown 폴백은 강세장 초입에서 신뢰도가 낮을 때 기회를 놓치는 체계적 편향.
        prev_confirmed = state.get("confirmed_regime")
        fallback_target = prev_confirmed if prev_confirmed in REGIMES else DEFAULT_REGIME
        if raw_regime != fallback_target:
            fallback_label = "이전 확정 유지" if prev_confirmed in REGIMES else "초기 폴백"
            print(
                f"    신뢰도 미달 ({combined_conf:.0%} < {conf_threshold:.0%})"
                f" → {fallback_target} ({fallback_label}, raw={raw_regime})"
            )
            raw_regime = fallback_target

    old_confirmed = state.get("confirmed_regime")
    regime_filter = RegimeFilter(state, config)
    regime = regime_filter.update(raw_regime)
    regime_changed = bool(old_confirmed and old_confirmed != regime)

    if regime_changed:
        print(f"    → 레짐 전환 확정: {old_confirmed} → {regime} ★")
    elif regime_filter.is_transitioning:
        cd = regime_filter.cooldown_remaining
        cd_str = f", 쿨다운 {cd}일 남음" if cd > 0 else ""
        print(
            f"    전환 대기  : {regime_filter.candidate} "
            f"({regime_filter.candidate_count}/{regime_filter.confirm_n}회 확인{cd_str})"
        )
        print(f"    확정 레짐  : {regime} (유지)")
    else:
        print(f"    → 레짐: {regime}")

    if hmm_probs:
        blend_probs = dict(hmm_probs)
    else:
        blend_probs = {r: (1.0 if r == regime else 0.0) for r in REGIMES}

    print(
        "    연속 노출  : "
        + " / ".join(
            f"{r} {blend_probs.get(r, 0):.0%}"
            for r in REGIMES
            if blend_probs.get(r, 0) >= 0.05
        )
    )

    return {
        "features": features,
        "regime": regime,
        "blend_probs": blend_probs,
        "hmm_probs": hmm_only_probs,
        "rf_probs": rf_only_probs,
        "combined_conf": combined_conf,
        "regime_changed": regime_changed,
        "regime_filter": regime_filter,
        "avg_corr": avg_corr,
        "prices": prices,
        "signal_data_valid": model_data_valid,
        "signal_data_reason": model_data_reason,
        "crisis_data_override": crisis_data_override,
    }


def _compute_targets(
    blended_targets: dict,
    realized_vol: float,
    config: dict,
    total_usd_krw: float,
    total_krw_only: float,
    regime: str = "",
    vix: float = 0.0,
    blend_probs: dict | None = None,
    current_weights: dict | None = None,
) -> Tuple[dict, dict]:
    """
    단계 5b-5d: vol targeting → dynamic class caps → 계좌별 종목 비중 도출.

    Returns (target_usd, target_krw)
    """
    blended = apply_vol_targeting(blended_targets, realized_vol, config, regime=regime, blend_probs=blend_probs)
    blended = apply_core_satellite(blended, config, verbose=True)
    class_max = config.get("class_max_weight", {})
    if vix > 0:
        blended = apply_dynamic_class_caps(blended, class_max, vix)
    else:
        blended = apply_class_caps(blended, class_max)
    target_usd, target_krw = derive_account_weights(
        blended, config, total_usd_krw, total_krw_only, current_weights=current_weights)
    return target_usd, target_krw


def _apply_risk_controls(
    target_usd: dict,
    target_krw: dict,
    drawdown: float,
    prev_deferred: list,
    total_krw_only: float,
    config: dict,
) -> Tuple[dict, dict]:
    """단계 7: 드로우다운 스케일 → 버퍼 플로어 → 합성 노출."""
    settlement_cfg = config.get("settlement", {})
    buffer_tickers: List[str] = settlement_cfg.get("buffer_tickers", [])
    buffer_min = float(settlement_cfg.get("buffer_min", 0.07))
    synthetic_pairs: dict = settlement_cfg.get("synthetic_pairs", {})

    equity_classes = set(config["risk"].get(
        "equity_asset_classes", ["equity_etf", "equity_factor"]
    ))
    equity_tickers = {
        t for t, meta in config["universe"].items()
        if meta["asset_class"] in equity_classes
    }
    risk_thresholds = config["risk"]["drawdown_thresholds"]
    equity_floor = float(risk_thresholds.get("equity_floor_pct", 0.10))

    drawdown_enabled = config["risk"].get("drawdown_scaling_enabled", True)
    if drawdown_enabled:
        target_usd = apply_risk_controls(
            target_usd, drawdown, risk_thresholds, equity_tickers & set(target_usd),
            equity_floor_pct=equity_floor,
            cash_tickers=["SHY"],  # USD 안전자산(단기채)로 축소분 재배치
        )
        target_krw = apply_risk_controls(
            target_krw, drawdown, risk_thresholds, equity_tickers & set(target_krw),
            equity_floor_pct=equity_floor,
            cash_tickers=buffer_tickers or ["469830"],  # KRW 버퍼/현금성 자산으로 재배치
        )

    if drawdown_enabled:
        if drawdown <= risk_thresholds["severe"]:
            print(f"    ⚠ SEVERE 드로우다운 ({drawdown:.1%}): equity → floor {equity_floor:.0%} (채권·금 유지)")
        elif drawdown <= risk_thresholds["moderate"]:
            print(f"    ⚠ MODERATE 드로우다운 ({drawdown:.1%}): equity ×0.40")
        elif drawdown <= risk_thresholds["mild"]:
            print(f"    ⚠ MILD 드로우다운 ({drawdown:.1%}): equity ×0.75")

    if buffer_tickers:
        target_krw = enforce_buffer_floor(target_krw, buffer_tickers, buffer_min)
        print(f"    버퍼 플로어: {'+'.join(buffer_tickers)} ≥ {buffer_min:.0%}")

    if prev_deferred and synthetic_pairs and total_krw_only > 0:
        target_krw = apply_synthetic_reallocation(
            target_krw, prev_deferred, synthetic_pairs, total_krw_only
        )

    return target_usd, target_krw


# ── 모니터링 실행 ─────────────────────────────────────────────────────────────

def _run_fixed_monitor(config: dict, state: dict, messenger: Messenger, args) -> None:
    """고정 포트폴리오 전용 모니터: 시장 예측 없이 잔고와 drift만 확인한다."""
    print("━" * 50)
    print("[1] 고정 포트폴리오 모니터 — 시장 데이터·레짐 예측 생략")
    if args.dry_run:
        print("    [dry-run] 계좌 조회 생략 — 트리거 계산 불가")
        print("━" * 50)
        print("모니터링 완료 (dry-run)")
        return

    print("[2] 계좌 잔고 조회 중...")
    rebalancer = KisRebalancer(config, messenger=messenger)
    total_krw, total_usd_krw, total_krw_only, current_weights, drawdown = (
        rebalancer.get_portfolio_state()
    )
    state["peak_krw"] = rebalancer._peak_krw
    state["last_total_all_krw"] = rebalancer._last_total_all_krw
    state["last_total_all_krw_at"] = datetime.now().isoformat()
    if getattr(rebalancer, "_last_principal_krw", None) is not None:
        state["last_principal_krw"] = rebalancer._last_principal_krw
    if getattr(rebalancer, "_kis_profits_processed_through", None):
        state["kis_profits_processed_through"] = rebalancer._kis_profits_processed_through
    usd_pct = total_usd_krw / total_krw * 100 if total_krw else 0
    krw_pct = total_krw_only / total_krw * 100 if total_krw else 0
    print(f"    총 자산: {total_krw:,.0f} 원  │  USD {usd_pct:.1f}% / KRW {krw_pct:.1f}%")
    print(f"    드로우다운: {drawdown:+.2%}")

    print("[3] 고정 목표와 누적 이탈 계산 중...")
    targets = _resolve_strategy_targets(config, {})
    target_usd, target_krw = derive_account_weights(
        targets, config, total_usd_krw, total_krw_only, current_weights=current_weights
    )
    drift_krw, drift_usd = _compute_side_drifts(
        current_weights,
        target_usd,
        target_krw,
        total_usd_krw,
        total_krw_only,
        equivalence_groups=config.get("equivalence_groups"),
    )

    today_iso = datetime.now().date().isoformat()
    active_deferred = [
        d for d in state.get("deferred_buys", [])
        if d.get("expires", "9999-12-31") > today_iso
    ]
    has_deferred_krw = any(d.get("currency") == "KRW" for d in active_deferred)
    has_deferred_usd = any(d.get("currency") == "USD" for d in active_deferred)
    if has_deferred_usd:
        has_deferred_krw = True
    active_failed_sells = [
        d for d in state.get("failed_sells", [])
        if d.get("expires", "9999-12-31") > today_iso
    ]
    has_failed_sell_krw = any(d.get("currency") == "KRW" for d in active_failed_sells)
    has_failed_sell_usd = any(d.get("currency") == "USD" for d in active_failed_sells)

    trigger_krw, reason_krw = _compute_trigger(
        drift_krw, False, drawdown, state.get("last_rebalanced_krw_at"), config,
        has_deferred=has_deferred_krw, has_failed_sell=has_failed_sell_krw,
    )
    trigger_usd, reason_usd = _compute_trigger(
        drift_usd, False, drawdown, state.get("last_rebalanced_usd_at"), config,
        has_deferred=has_deferred_usd, has_failed_sell=has_failed_sell_usd,
    )
    print(f"    [KRW] drift={drift_krw:.1%}  →  {'✓ 트리거' if trigger_krw else '✗ 스킵'}  ({reason_krw})")
    print(f"    [USD] drift={drift_usd:.1%}  →  {'✓ 트리거' if trigger_usd else '✗ 스킵'}  ({reason_usd})")

    state.update({
        "trigger_krw": trigger_krw,
        "trigger_reason_krw": reason_krw,
        "trigger_usd": trigger_usd,
        "trigger_reason_usd": reason_usd,
        "trigger_set_at": datetime.now().isoformat(),
        "saved_blended_targets": targets,
        "saved_blend_probs": {},
        "saved_realized_vol": 0.0,
        "saved_eff_vol": 0.0,
        "saved_regime": "Fixed",
        "saved_confidence": 0.0,
        "saved_features": {},
        "last_run_confidence": 0.0,
        "last_run_at": datetime.now().isoformat(),
        "last_drawdown": round(drawdown, 4),
        "last_total_krw": float(total_krw),
        "last_drift_krw": round(drift_krw, 4),
        "last_drift_usd": round(drift_usd, 4),
        "signal_data_valid": True,
        "signal_data_reason": "fixed_portfolio_no_prediction",
    })
    save_state(state)
    messenger.send_fixed_monitor(
        total_krw=total_krw,
        drawdown=drawdown,
        drift_krw=drift_krw,
        drift_usd=drift_usd,
        trigger_krw=trigger_krw,
        trigger_usd=trigger_usd,
        reason_krw=reason_krw,
        reason_usd=reason_usd,
        accounts=rebalancer.get_account_snapshot(),
        universe=config.get("universe"),
    )
    print("━" * 50)
    print("모니터링 완료")

def run_monitor(config: dict, state: dict, messenger: Messenger, args) -> None:
    """
    시장 분석 + 계좌별 드리프트 계산 + 트리거 결정 → state.json 저장.
    주문 없음.

    state.json 저장 키:
      trigger_krw / trigger_usd          : 국장/미장 실행 run이 소비하는 플래그
      trigger_reason_krw / _usd          : 트리거 사유 (로깅용)
      trigger_set_at                     : 트리거 설정 시각
      saved_blended_targets              : 실행 run이 재사용할 자산군 블렌딩 비중
      saved_realized_vol                 : 변동성 타겟팅 재사용
      saved_regime / saved_confidence    : Slack 메시지용
      saved_features                     : Slack 시그널 표시용
      last_drift_krw / last_drift_usd    : 드리프트 이력
    """
    # 레짐 기반 구 경로는 비상 롤백용으로 보존하되, 고정 포트폴리오에서는 호출하지 않는다.
    if bool((config.get("fixed_portfolio") or {}).get("enabled", False)):
        _run_fixed_monitor(config, state, messenger, args)
        return

    market = _run_market_analysis(config, state)

    print("[4] 계좌 잔고 조회 중...")
    if args.dry_run:
        total_krw = total_usd_krw = total_krw_only = 0.0
        current_weights: dict = {}
        drawdown = 0.0
        print("    [dry-run] 계좌 조회 생략 — 트리거 계산 불가")
        state["last_run_at"] = datetime.now().isoformat()
        rf = market["regime_filter"]
        state.update(rf.to_dict())
        save_state(state)
        messenger.send_dry_run(
            regime=market["regime"],
            candidate=rf.candidate,
            candidate_count=rf.candidate_count,
            confirm_n=rf.confirm_n,
            cooldown_remaining=rf.cooldown_remaining,
            features=market["features"],
            confidence=market["combined_conf"],
            blend_probs=market["blend_probs"],
            hmm_probs=market["hmm_probs"],
            rf_probs=market["rf_probs"],
        )
        print("━" * 50)
        print("모니터링 완료 (dry-run)")
        return

    rebalancer = KisRebalancer(config, messenger=messenger)
    total_krw, total_usd_krw, total_krw_only, current_weights, drawdown = (
        rebalancer.get_portfolio_state()
    )
    state["peak_krw"] = rebalancer._peak_krw
    state["last_total_all_krw"] = rebalancer._last_total_all_krw
    state["last_total_all_krw_at"] = datetime.now().isoformat()
    # KIS profits 역산 백엔드용 — 직전 실행 원금(매입금액+예수금) 및 마지막 처리일
    if getattr(rebalancer, "_last_principal_krw", None) is not None:
        state["last_principal_krw"] = rebalancer._last_principal_krw
    if getattr(rebalancer, "_kis_profits_processed_through", None):
        state["kis_profits_processed_through"] = rebalancer._kis_profits_processed_through
    usd_pct = total_usd_krw / total_krw * 100 if total_krw else 0
    krw_pct = total_krw_only / total_krw * 100 if total_krw else 0
    print(f"    총 자산: {total_krw:,.0f} 원  │  USD {usd_pct:.1f}% / KRW {krw_pct:.1f}%")
    print(f"    드로우다운: {drawdown:+.2%}")
    alpha_line = _report_benchmark_alpha(
        state, rebalancer, rebalancer._last_total_all_krw, market["prices"])

    print("[5] 목표 비중 산출 중...")
    previous_blended_targets = state.get("saved_blended_targets") or {}
    fixed_enabled = bool((config.get("fixed_portfolio") or {}).get("enabled", False))
    data_hold = (
        not fixed_enabled
        and not market["signal_data_valid"]
        and not market["crisis_data_override"]
    )
    if fixed_enabled:
        blended_targets = _resolve_strategy_targets(config, market["blend_probs"])
        print("    [고정 포트폴리오] 레짐·예측 결과를 매매 목표에 사용하지 않음")
    elif data_hold and previous_blended_targets:
        blended_targets = dict(previous_blended_targets)
        print("    [데이터 품질] 직전 정상 자산군 목표를 그대로 사용")
    else:
        blended_targets = _resolve_strategy_targets(config, market["blend_probs"])
    cls_str = "  ".join(
        f"{k}:{v:.0%}" for k, v in sorted(blended_targets.items(), key=lambda x: -x[1])
        if v >= 0.005
    )
    print(f"    [블렌딩] {cls_str}")

    # portfolio EWMA vol 사용 여부 결정
    vol_cfg = config.get("vol_targeting", {})
    prices = market["prices"]
    if vol_cfg.get("use_portfolio_vol", True) and prices is not None:
        lam = float(vol_cfg.get("ewma_lambda", 0.94))
        ticker_w = {t: blended_targets.get(m["asset_class"], 0.0)
                    for t, m in config["universe"].items()
                    if m["asset_class"] in blended_targets}
        port_vol = compute_portfolio_ewma_vol(prices, ticker_w, lam=lam)
        if port_vol > 0:
            print(f"    포트폴리오 EWMA vol: {port_vol:.2%} (λ={lam})")
            eff_vol = port_vol
        else:
            eff_vol = market["features"]["realized_vol"]
            print(
                f"    포트폴리오 EWMA vol 계산 불가 → "
                f"SPY EWMA vol {eff_vol:.2%} 사용 (λ=0.94)"
            )
    else:
        eff_vol = market["features"]["realized_vol"]

    target_vix = market["features"]["vix"]
    if data_hold and previous_blended_targets:
        eff_vol = float(state.get("saved_eff_vol", eff_vol))
        target_vix = float((state.get("saved_features") or {}).get("vix", target_vix))
        print(f"    [데이터 품질] 변동성·VIX 입력도 직전 정상값으로 동결")

    target_usd, target_krw = _compute_targets(
        blended_targets,
        eff_vol,
        config,
        total_usd_krw,
        total_krw_only,
        regime=market["regime"],
        vix=target_vix,
        blend_probs=market["blend_probs"],
        current_weights=current_weights,
    )

    print("[6] 트리거 계산 중...")
    drift_krw, drift_usd = _compute_side_drifts(
        current_weights, target_usd, target_krw,
        total_usd_krw, total_krw_only,
        equivalence_groups=config.get("equivalence_groups"),
    )

    today_iso = datetime.now().date().isoformat()
    active_deferred = [
        d for d in state.get("deferred_buys", [])
        if d.get("expires", "9999-12-31") > today_iso
    ]
    has_deferred_krw = any(d.get("currency") == "KRW" for d in active_deferred)
    has_deferred_usd = any(d.get("currency") == "USD" for d in active_deferred)
    # USD 지연 매수의 합성 노출은 KRW 실행에서 처리되므로, KRW도 함께 트리거해야 한다.
    if has_deferred_usd:
        has_deferred_krw = True
    active_failed_sells = [
        d for d in state.get("failed_sells", [])
        if d.get("expires", "9999-12-31") > today_iso
    ]
    has_failed_sell_krw = any(d.get("currency") == "KRW" for d in active_failed_sells)
    has_failed_sell_usd = any(d.get("currency") == "USD" for d in active_failed_sells)

    trigger_krw, reason_krw = _compute_trigger(
        drift_krw, market["regime_changed"], drawdown,
        state.get("last_rebalanced_krw_at"), config,
        has_deferred=has_deferred_krw,
        has_failed_sell=has_failed_sell_krw,
    )
    trigger_usd, reason_usd = _compute_trigger(
        drift_usd, market["regime_changed"], drawdown,
        state.get("last_rebalanced_usd_at"), config,
        has_deferred=has_deferred_usd,
        has_failed_sell=has_failed_sell_usd,
    )
    if data_hold and not previous_blended_targets:
        trigger_krw, reason_krw = False, "data_quality_hold(no_previous_target)"
        trigger_usd, reason_usd = False, "data_quality_hold(no_previous_target)"

    print(f"    [KRW] drift={drift_krw:.1%}  →  {'✓ 트리거' if trigger_krw else '✗ 스킵'}  ({reason_krw})")
    print(f"    [USD] drift={drift_usd:.1%}  →  {'✓ 트리거' if trigger_usd else '✗ 스킵'}  ({reason_usd})")

    features = market["features"]
    if data_hold and previous_blended_targets:
        saved_features_for_state = dict(state.get("saved_features") or features)
        saved_realized_vol = float(state.get("saved_realized_vol", features["realized_vol"]))
    else:
        saved_features_for_state = {
            k: v for k, v in features.items() if isinstance(v, (int, float))
        }
        saved_realized_vol = features["realized_vol"]
    state.update({
        "trigger_krw":            trigger_krw,
        "trigger_reason_krw":     reason_krw,
        "trigger_usd":            trigger_usd,
        "trigger_reason_usd":     reason_usd,
        "trigger_set_at":         datetime.now().isoformat(),
        "saved_blended_targets":  blended_targets,
        "saved_blend_probs":      dict(market["blend_probs"]),
        "saved_realized_vol":     saved_realized_vol,
        "saved_eff_vol":          round(eff_vol, 6),
        "saved_regime":           market["regime"],
        "saved_confidence":       round(market["combined_conf"], 4),
        "saved_features":         saved_features_for_state,
        "last_run_confidence":    round(market["combined_conf"], 4),
        "last_run_at":            datetime.now().isoformat(),
        "last_drawdown":          round(drawdown, 4),
        "last_total_krw":         float(total_krw),
        "last_drift_krw":         round(drift_krw, 4),
        "last_drift_usd":         round(drift_usd, 4),
        "signal_data_valid":      bool(market["signal_data_valid"]),
        "signal_data_reason":     market["signal_data_reason"],
    })
    state.update(market["regime_filter"].to_dict())
    save_state(state)
    rf = market["regime_filter"]
    messenger.send_monitor(
        regime=market["regime"],
        candidate=rf.candidate,
        candidate_count=rf.candidate_count,
        confirm_n=rf.confirm_n,
        cooldown_remaining=rf.cooldown_remaining,
        features=features,
        confidence=market["combined_conf"],
        blend_probs=market["blend_probs"],
        hmm_probs=market["hmm_probs"],
        rf_probs=market["rf_probs"],
        total_krw=total_krw,
        drawdown=drawdown,
        drift_krw=drift_krw,
        drift_usd=drift_usd,
        trigger_krw=trigger_krw,
        trigger_usd=trigger_usd,
        reason_krw=reason_krw,
        reason_usd=reason_usd,
        alpha_line=alpha_line,
    )
    print("━" * 50)
    print("모니터링 완료")


# ── 국장/미장 실행 ────────────────────────────────────────────────────────────

def run_execution(config: dict, state: dict, messenger: Messenger, args) -> None:
    """
    trigger_krw / trigger_usd 확인 후 해당 계좌만 리밸런싱을 실행한다.

    모니터링 run에서 저장한 saved_blended_targets를 재사용해 자산군 비중을 계산하고,
    실행 시점의 신규 계좌 잔고로 계좌별 비중과 드로우다운을 갱신한다.
    """
    side = args.mode  # "krw" or "usd"
    trigger = state.get(f"trigger_{side}", False)
    reason = state.get(f"trigger_reason_{side}", "-")

    if getattr(args, "force", False):
        trigger = True
        reason = "force"

    if not trigger:
        print(f"[{side.upper()}] 트리거 없음 ({reason}) → 실행 생략")
        return

    # Stale trigger 차단 — 모니터 크래시 후 옛날 trigger·saved_targets로 실행되는 것 방지
    trigger_set_at = state.get("trigger_set_at")
    if trigger_set_at and not getattr(args, "force", False):
        try:
            age_h = (datetime.now() - datetime.fromisoformat(trigger_set_at)).total_seconds() / 3600
        except (ValueError, TypeError):
            age_h = 0.0
        max_age_h = float(config.get("rebalancing", {}).get("trigger_max_age_hours", 8.0))
        if age_h > max_age_h:
            print(
                f"[{side.upper()}] 트리거 stale ({age_h:.1f}h 전 설정 > {max_age_h:.0f}h) "
                f"→ 실행 중단, 모니터 재실행 필요"
            )
            messenger.send_system_error(
                RuntimeError(f"{side.upper()} trigger stale ({age_h:.1f}h) — monitor 크래시 가능성")
            )
            return

    print(f"[{side.upper()}] 트리거 확인: {reason}")

    fixed_enabled = bool((config.get("fixed_portfolio") or {}).get("enabled", False))
    blended_targets = (
        _resolve_strategy_targets(config, {})
        if fixed_enabled
        else state.get("saved_blended_targets")
    )
    saved_blend_probs = state.get("saved_blend_probs")
    eff_vol = float(state.get("saved_eff_vol", state.get("saved_realized_vol", 0.0)))
    regime = state.get("saved_regime", DEFAULT_REGIME)
    combined_conf = float(state.get("saved_confidence", 0.0))
    saved_features: dict = state.get("saved_features", {})
    saved_vix = float(saved_features.get("vix", 0.0))

    if not blended_targets:
        print("[오류] 저장된 모니터링 결과 없음 → --mode monitor 먼저 실행 필요")
        return
    if fixed_enabled:
        print("[고정 포트폴리오] 저장된 과거 레짐 목표 대신 현재 고정 목표 사용")

    if fixed_enabled and not bool((config.get("fixed_portfolio") or {}).get("execution_enabled", True)):
        if not args.dry_run:
            print("[안전 잠금] fixed_portfolio.execution_enabled=false → 실제 주문 실행 중단")
            return
        print("[안전 잠금] 실제 주문은 잠겨 있으며 dry-run만 수행")

    print("━" * 50)
    print("[4] 계좌 잔고 조회 중...")
    rebalancer = KisRebalancer(
        config, messenger=messenger, read_only=bool(args.dry_run)
    )
    total_krw, total_usd_krw, total_krw_only, current_weights, drawdown = (
        rebalancer.get_portfolio_state()
    )

    # 잔고 조회 결과 정합성 검증: 직전 총자산 대비 30% 이상 차이나면 API 오류로 간주
    last_total_krw = float(state.get("last_total_krw", 0.0))
    if last_total_krw > 0 and total_krw > 0:
        change_ratio = abs(total_krw - last_total_krw) / last_total_krw
        if change_ratio > 0.30:
            raise RuntimeError(
                f"잔고 조회 결과 이상 (직전 {last_total_krw:,.0f}원 → 현재 {total_krw:,.0f}원, "
                f"변화율 {change_ratio:.1%}). API 오류 가능성 → 실행 중단."
            )

    state["peak_krw"] = rebalancer._peak_krw
    state["last_total_all_krw"] = rebalancer._last_total_all_krw
    state["last_total_all_krw_at"] = datetime.now().isoformat()
    # KIS profits 역산 백엔드용 — 직전 실행 원금(매입금액+예수금) 및 마지막 처리일
    if getattr(rebalancer, "_last_principal_krw", None) is not None:
        state["last_principal_krw"] = rebalancer._last_principal_krw
    if getattr(rebalancer, "_kis_profits_processed_through", None):
        state["kis_profits_processed_through"] = rebalancer._kis_profits_processed_through
    usd_pct = total_usd_krw / total_krw * 100 if total_krw else 0
    krw_pct = total_krw_only / total_krw * 100 if total_krw else 0
    print(f"    총 자산: {total_krw:,.0f} 원  │  USD {usd_pct:.1f}% / KRW {krw_pct:.1f}%")
    print(f"    드로우다운: {drawdown:+.2%}")

    if args.dry_run:
        tracker = SettlementTracker({})
    else:
        tracker = SettlementTracker(state)

    print("[4b] 유니버스 외 종목 자동 정리 중...")
    if args.dry_run:
        orphans = rebalancer._orphan_holdings
        if orphans:
            for t, info in orphans.items():
                if side == "all" or info["currency"].lower() == side:
                    print(f"    [dry-run] 매도 예정: {t} ({info['currency']}, {info['amount_krw']:,.0f}원)")
        else:
            print("    정리 대상 없음")
    else:
        orphan_log = rebalancer.sell_orphans(side, tracker=tracker)
        if orphan_log:
            print(f"    처리 완료 {len(orphan_log)}건:")
            for entry in orphan_log:
                print(f"      {entry}")
        else:
            print("    정리 대상 없음")

    print("[5] 목표 비중 산출 중...")
    target_usd, target_krw = _compute_targets(
        blended_targets, eff_vol, config, total_usd_krw, total_krw_only,
        regime=regime, vix=saved_vix, blend_probs=saved_blend_probs,
        current_weights=current_weights,
    )

    print("[6] 결제 상태 점검 중...")
    if args.dry_run:
        prev_deferred: list = []
    else:
        prev_deferred = tracker.get_deferred()
        prev_failed_sells = tracker.get_failed_sells()
        # clear_deferred는 rebalance 성공 후 실행 (실패 시 deferred_buys 보존)
        if prev_deferred:
            print(f"    이전 지연 매수 {len(prev_deferred)}건 → 합성 노출 반영")
            for d in prev_deferred:
                print(f"      {d['ticker']} {d['amount_krw']:,.0f}원 ({d['currency']})")
        if prev_failed_sells:
            print(f"    이전 미완료 매도 {len(prev_failed_sells)}건 → 현재 잔고 기준 우선 복구")

    print("[7] 리스크 제어 적용 중...")
    target_usd, target_krw = _apply_risk_controls(
        target_usd, target_krw, drawdown, prev_deferred, total_krw_only, config
    )

    merged_target = merge_to_total_weights(target_usd, target_krw, total_usd_krw, total_krw_only)
    _print_targets(target_usd, target_krw, merged_target, current_weights, side, config["universe"])

    print("[8] 리밸런싱 실행...")
    if args.dry_run:
        force_full = reason.startswith(("drift", "regime_change", "drawdown_emergency", "force"))
        planned = rebalancer.preview_orders(
            current_weights=current_weights,
            target_usd=target_usd,
            target_krw=target_krw,
            total_usd_krw=total_usd_krw,
            total_krw_only=total_krw_only,
            side=side,
            force_full_rebalance=force_full,
        )
        planned.sort(key=lambda order: (order[2] > 0, order[0]))
        sell_total = sum(-amount for _, _, amount, _ in planned if amount < 0)
        buy_total = sum(amount for _, _, amount, _ in planned if amount > 0)
        print(f"    [dry-run] 예상 주문 {len(planned)}건 — 주문은 제출하지 않음")
        for ticker, currency, amount, account in planned:
            action = "매수" if amount > 0 else "매도"
            print(f"      {action} {ticker:<8} {abs(amount):>14,.0f}원  ({account}/{currency})")
        print(f"    [dry-run] 합계: 매도 {sell_total:,.0f}원 / 매수 {buy_total:,.0f}원")
        if side == "krw":
            cash = sum(rebalancer._krw_acc_cash.values())
            print(f"    [dry-run] 현재 KRW 현금: {cash:,.0f}원 (실행 시 매도 체결분 추가)")
        else:
            cash = rebalancer._usd_cash_krw
            print(
                f"    [dry-run] 현재 USD 현금 환산: {cash:,.0f}원 "
                "(실행 시 매도 체결분 추가)"
            )
        estimated_funds = cash + sell_total
        funding_gap = estimated_funds - buy_total
        gap_label = "여유" if funding_gap >= 0 else "부족"
        print(
            f"    [dry-run] 단순 재원 추정: 현금+매도 {estimated_funds:,.0f}원, "
            f"매수 대비 {abs(funding_gap):,.0f}원 {gap_label}"
        )
        print("    [dry-run] 실제 매수 한도는 매도 체결·호가·수수료와 KIS 주문가능금액에 따라 더 줄 수 있음")
        return

    messenger.send_start(regime, saved_features, confidence=combined_conf)

    # drift / regime_change / drawdown_emergency / force 트리거에서는 per_ticker 임계 무시.
    # 소규모 회복 거래(deferred_buys, cooldown override)는 기존 임계 유지.
    force_full = reason.startswith(("drift", "regime_change", "drawdown_emergency", "force"))

    order_log, new_deferred, new_failed_sells = [], [], []
    try:
        order_log, new_deferred, new_failed_sells = rebalancer.rebalance(
            current_weights=current_weights,
            target_usd=target_usd,
            target_krw=target_krw,
            total_usd_krw=total_usd_krw,
            total_krw_only=total_krw_only,
            threshold=0.0,   # 트리거 이미 확정 — drift 재확인 불필요
            tracker=tracker,
            side=side,
            force_full_rebalance=force_full,
        )

        # 실행 성공 후 deferred_buys 교체 (성공 전 실패 시 이전 deferred_buys 보존)
        tracker.clear_deferred()
        for d in new_deferred:
            tracker.add_deferred(d["ticker"], d["amount_krw"], d["currency"])
        tracker.clear_failed_sells()
        for d in new_failed_sells:
            tracker.add_failed_sell(
                d["ticker"], d["qty"], d["amount_krw"], d["currency"], d["status"]
            )

        # trigger는 항상 클리어 — 다음 monitor가 drift·deferred·regime을 다시 평가하게 한다.
        state[f"trigger_{side}"] = False
        state[f"trigger_reason_{side}"] = None

        # cooldown anchor·월간 회전율은 실제 주문이 시장에 나갔을 때만 갱신.
        # 0건 실행(예: per_ticker_drift 필터로 전부 컷)에 cooldown이 시작되면
        # 다음 N일 동안 drift가 남아있어도 트리거가 차단된다.
        if rebalancer._last_run_traded_krw > 0:
            state[f"last_rebalanced_{side}_at"] = datetime.now().isoformat()

            current_ym = datetime.now().strftime("%Y-%m")
            if state.get("monthly_ym") != current_ym:
                state["monthly_ym"] = current_ym
                state["monthly_traded_krw"] = 0.0
            state["monthly_traded_krw"] = float(state.get("monthly_traded_krw", 0.0)) + rebalancer._last_run_traded_krw

        else:
            print(f"  [cooldown skip] 실행된 주문 없음 — last_rebalanced·monthly_traded 미갱신")
    finally:
        # 부분 실행(예외) 포함, 항상 tracker 상태(deferred_buys) 저장
        state["last_run_at"] = datetime.now().isoformat()
        state.update(tracker.to_dict())
        save_state(state)

    if new_deferred:
        print(f"    지연 매수 {len(new_deferred)}건 저장 → 다음 실행 시 합성 노출 반영")
    if new_failed_sells:
        print(f"    미완료 매도 {len(new_failed_sells)}건 저장 → 다음 모니터에서 우선 재시도")

    alpha_line = _report_benchmark_alpha(state, rebalancer, rebalancer._last_total_all_krw)
    save_state(state)  # 벤치마크 shares·last_alpha 영속화

    messenger.send_complete(
        regime=regime,
        total_krw=total_krw,
        drawdown=drawdown,
        target_weights=merged_target,
        current_weights=current_weights,
        order_log=order_log,
        deferred_buys=new_deferred,
        confidence=combined_conf,
        universe=config["universe"],
        alpha_line=alpha_line,
    )

    print("━" * 50)
    print(f"{side.upper()} 리밸런싱 완료")


def _print_targets(
    target_usd: dict,
    target_krw: dict,
    merged_target: dict,
    current_weights: dict,
    side: str,
    universe: dict,
) -> None:
    from executor import _label_ticker
    targets = target_usd if side == "usd" else target_krw
    label = "USD 계좌" if side == "usd" else "KRW 계좌"
    print(f"    목표 비중 [{label}]:")
    for ticker, w in sorted(targets.items(), key=lambda x: -x[1]):
        if w > 0:
            total_frac = merged_target.get(ticker, 0.0)
            cur = current_weights.get(ticker, 0.0)
            sign = "▲" if total_frac - cur > 0.005 else ("▼" if total_frac - cur < -0.005 else " ")
            tlabel = _label_ticker(ticker, universe)
            print(f"      {sign} {tlabel:<24} 계좌:{w:.1%}  전체:{total_frac:.1%}  현재:{cur:.1%}")


# ── 진입점 ────────────────────────────────────────────────────────────────────

class _TSStream:
    """모든 print 출력 앞에 [MM/DD HH:MM:SS] 타임스탬프를 자동으로 붙인다."""
    def __init__(self, stream):
        self._stream = stream
        self._at_line_start = True

    def write(self, text: str) -> None:
        if not text:
            return
        out = []
        for ch in text:
            if self._at_line_start and ch not in ("\n", "\r"):
                out.append(datetime.now().strftime("[%m/%d %H:%M:%S] "))
                self._at_line_start = False
            out.append(ch)
            if ch == "\n":
                self._at_line_start = True
        self._stream.write("".join(out))

    def flush(self) -> None:
        self._stream.flush()


def main() -> None:
    sys.stdout = _TSStream(sys.stdout)
    args = parse_args()
    messenger = Messenger()

    if not _acquire_lock():
        print(f"[오류] 이미 실행 중인 프로세스가 있습니다 (PID: {LOCK_FILE.read_text().strip()}). 중단합니다.")
        sys.exit(1)

    try:
        with open(args.config) as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        _release_lock()
        print(f"[오류] 설정 파일을 찾을 수 없습니다: {args.config}")
        print("  --config 옵션으로 경로를 지정하거나 trading/config.yaml을 생성하세요.")
        sys.exit(1)
    except yaml.YAMLError as e:
        _release_lock()
        print(f"[오류] 설정 파일 파싱 실패: {e}")
        sys.exit(1)

    state = load_state()
    # 데드 키 정리 (T+2 추적 제거 이후)
    state.pop("pending_sells", None)

    try:
        if args.mode == "monitor":
            run_monitor(config, state, messenger, args)
        else:
            run_execution(config, state, messenger, args)

    except Exception as e:
        messenger.send_system_error(e)
        raise
    finally:
        _release_lock()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
