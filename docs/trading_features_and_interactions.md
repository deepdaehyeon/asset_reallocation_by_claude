# 트레이딩 부수 기능 지도 + 상호작용 (실험 범위 설정용)

> **요약**: ① 기본 로직(레짐 감지·블렌딩·vol targeting·레짐 기반 리밸런싱)을 제외하고, 실제 매매와 운영 모니터링에 영향을 주는 모든 부수 기능을 코드(`engine.py`·`portfolio.py`·`regime.py`·`run.py`·`executor.py`·`settlement.py`)·`config.yaml`에서 추출해 (A) 비중 형성, (B) 리밸런싱 트리거, (C) 실행·계좌·결제 3계층으로 리스트업했다. ② 각 기능의 현재 on/off·값·핵심 상호작용·근거 문서를 표로 정리하고, 한 기능 실험이 다른 기능에 의해 교란/희석되는 조합(예: core30이 vol·gate를 위성 70%로 희석, vol_targeting↔drawdown_scaling 이중축소, floor 실험↔리밸 모드)을 상호작용 맵에 명시했다. ③ 이 문서는 새 기능 실험 전 반드시 확인해 "함께 켜져 있어 결과를 흐릴 수 있는 기능"을 사용자에게 미리 알리고 실험 범위(고정/토글 대상)를 합의하기 위한 레퍼런스다(CLAUDE.md 규칙5).

- 최종 갱신: 2026-12-07
- 범위: **기본 엔진 로직(레짐 블렌딩·vol targeting 포함) + 모든 부수 기능**. 매매에 영향을 주는 기능 전부.
- 상태 표기: ✅켜짐 / ⛔꺼짐(코드·knob 보존) / 🔒고정값

---

## A. 비중 형성 (시그널 → 목표 비중)

엔진 적용 순서(`engine.py` `_target_weights`/`_compute_targets`):
라이브 현재 경로는 `fixed_portfolio.targets` → **derive_account_weights** → 누적 drift다. 아래의 구 레짐 경로
`blend_regime_targets` → corroboration_gate → vol_targeting → core_satellite → class caps는 코드에 비상 롤백용으로 보존하지만 매매 목표에는 사용하지 않는다.

### A0. 기본 엔진 로직 (핵심 2대 — 시스템의 뼈대)

| # | 기능 | 위치 | 상태/값 | 하는 일 | 핵심 상호작용 |
|---|---|---|---|---|---|
| A0-1 | **레짐 블렌딩 (blend_regime_targets)** | `portfolio.py:11` | ⛔ 코드 보존·라이브 미실행 | HMM 사후확률로 레짐 목표를 가중평균하는 구 경로 | `fixed_portfolio.enabled=true`이면 전용 모니터가 yfinance·FRED·피처·HMM·RF·레짐 전체를 호출하지 않음. 비상 롤백용 코드만 보존. [[operation_2026-12-03_trade_review_and_fixed_monitor]] |
| A0-2 | **vol targeting** | `portfolio.py:168` | ⛔ enabled false | 변동성 상승 시 주식 축소 | 고정 비중을 훼손하므로 2026-12-02 라이브 제거 |
| A0-2b | **blend_target_vol** | `portfolio.py:198` | ⛔ 상위 vol off | 레짐 확률로 목표변동성 계산 | vol targeting 전체가 꺼져 매매 영향 없음 |

### A1~. 부수 기능

| # | 기능 | 위치 | 상태/값 | 하는 일 | 핵심 상호작용 |
|---|---|---|---|---|---|
| A1 | **core_satellite (core30)** | `portfolio.py:58` | ⛔ enabled false | 구 레짐 포트폴리오의 일부를 고정 코어로 묶음 | 전체 포트폴리오가 이미 고정되어 불필요 |
| A2 | **corroboration_gate (레버 C)** | `regime.py:1214`, `engine.py:240` | ⛔ gamma 0.0 | rule이 risk-on인데 HMM이 단독 방어면 방어질량 회수 | core30이 효과 희석, crisis_priority_threshold가 면제, blend에 직접 작용 |
| A3 | **class_max_weight (정적 상한)** | `portfolio.py:124` | ⛔ `{}` | 자산군별 비중 상한 | 고정 목표를 바꾸지 않도록 제거 |
| A4 | **dynamic_class_caps (VIX 동적 상한)** | `portfolio.py:144` | ⛔ 상한표 없음 | VIX에 따라 상한 축소 | 고정 목표를 바꾸지 않도록 제거 |
| A5 | **transition_phase** | `engine.py`, `regime_filter` | ⛔ days 0, **타깃 삭제 2026-07-01** | 레짐 전환 후 N일 Transition 비중(risk-off) | 켜면 blend·vol과 별개로 진입 비중 깎음(over-protection으로 보류). `regime_targets.Transition` 블록은 2026-07-01 제거 — 기계장치(transition_phase 인자·_check_transition)는 보존되나 `transition_days:0`이라 비활성. 되살리려면 config에 Transition 블록 복원 + days>0 (없으면 portfolio.py:34가 일반 blend로 폴백) |
| A6 | **drawdown_scaling (risk controls)** | `portfolio.py:388`, `run.py:520` | ⛔ | DD -10/-20/-30%에 equity 75/40/10%로 축소 | **vol_targeting과 이중 축소(redundant)** — 끈 핵심 이유. 켜면 회복기간 악화 |
| A6b | **stagflation_subregime (실질금리 분기)** | `engine.py:_subregime_config` | ⛔ enabled false | 긴축형 스태그(real_rate_chg_3m≥0)면 Stagflation의 비중(tightening_targets)·vol목표(tightening_vol)·floor(tightening_floor)를 교체 | blend·vol_targeting에 작용. **세 채널 전부 OOS 개선 실패**: 비중=core30·vol흡수(experiment_2026-06-15_stagflation_subregime_oos), vol목표=floor클램프로 무효, floor=역효과(MaxDD무방어·수익훼손, experiment_2026-06-15_stagflation_voltighten_floor_oos). knob 보존·off. 진단(실질금리 분기축)은 견고하나 vol 채널로 개선 불가 |
| A6c | **reverse_synthetic (역합성)** | `portfolio.py` `derive_account_weights`, `config.reverse_synthetic` | ✅ enabled true (2026-07-04 신설) | KRW-native 목표가 KRW 계좌 여력 초과 시(방어+USD과잉) 등가 USD클래스(bond_krw→IEF/SHY·cash→SGOV·gold→GLD·equity_etf→SPY/QQQ)로 이동해 노출 보존, 매핑 없는 sector·tips는 축소 | forward 흡수(USD부족→KRW)의 **거울**. `usd_remaining>0`일 때만 발동 → bond_shortfall(USD부족)과 배타(순환 없음). 06-11 채권통합의 대칭 완성(IEF 재등장). SPY/QQQ/GLD universe 추가. 백테스트 usd_ratio=0.30 고정이라 미검증(라이브 전용 안전망). 현재 Goldilocks·USD37%라 미발동. [[feature_2026-07-04_reverse_synthetic]] |
| A6d | **reactive_dip_buying (예측 없는 급락 대응 후보)** | `scripts/experiment_buy_the_dip_overlay.py` | ⛔ 실험 전용·라이브 미배선 | 고정 분산 85% + BIL 15%에서 SPY·QQQ·SOXX가 자산별 최근 변동성 대비 실제 급락할 때 다음 거래일 3회 분할매수, 확인된 회복 뒤 매도 | **현행 blend·vol·core30·drift와 섞으면 매수/매도 상쇄**라 독립 장부로 격리. BIL만 쓰면 고정 보유 대비 Martin 1.40→1.45·Ulcer 4.85→4.80·회복 130→120일로 소폭 개선; 기본자산까지 팔면 비용 1.78→4.37%·누적 기본자산 매도 252%로 악화. 현행 참고 Martin 2.44보다 낮아 미채택. [[experiment_2026-12-02_reactive_dip_buying]] |
| A6e | **fixed_portfolio_only (레짐 없는 고정 포트폴리오 후보)** | `scripts/compare_fixed_portfolios_2026.py` | ⛔ 실험 전용·라이브 미배선 | 모든 레짐 목표를 같은 고정 비중으로 통일하고 HMM·blend·vol·core·DD·cap을 제거, drift 5% 리밸만 유지 | 시스템 시간평균 고정은 최신 현행 참고 대비 Martin 1.39>1.269·Ulcer 3.33<3.98·회복 110<123일·비용 0.32%<8.63%로 우호적이나 롤3y최악·COVID 열세. **전체기간 평균 비중의 미래정보 오염** 때문에 라이브 미채택, train에서 비중 산출→OOS 고정 검증 필요. 단순 50/30/20은 Martin 1.15로 기각. [[experiment_2026-12-02_fixed_portfolio_vs_regime]] |
| A6f | **daily_asset_group_bands (미국 70/방어15/금15 고정 밴드)** | `scripts/experiment_us_tilt_band_rebalancing.py` | ⛔ 실험 전용·라이브 미배선 | 매일 자산·그룹 실제 비중을 확인하고 사전 고정 범위를 벗어나면 목표로 복귀. 레짐·vol·core·DD·cap·급락장부 모두 배제 | 무리밸런싱 대비 Martin 1.30→1.67·Ulcer 6.51→4.67·회복 105→77일 개선. 그러나 연 1회가 Martin 1.71·Ulcer 4.53으로 우위라 매일 자동매매 우월성은 기각. 에너지 14회·금 7회가 29회 거래를 주도. 모니터링 후보 보존, 라이브 미채택. [[experiment_2026-12-02_us_tilt_daily_band]] |
| A6g | **fixed_portfolio_live (미국70/방어15/금15)** | `run.py:_run_fixed_monitor`, `config.fixed_portfolio` | ✅ 2026-12-02 라이브 채택 | S&P45·QQQ15·SOXX5·에너지5·중기채10·초단기채5·금15를 고정하고 모든 예측 결과를 목표에서 배제 | 누적 L1 drift 6%(실제 이동액 약 3%)만 시장발 트리거. 전용 모니터는 레짐 분석을 실행하지 않고 잔고·고정 목표·drift·미완료 주문만 확인. [[feature_2026-12-02_fixed_portfolio_live]] [[operation_2026-12-03_trade_review_and_fixed_monitor]] |
| A6h | **low_turnover_transition (기존 유사 자산 인정·전체 전환)** | `config.fixed_portfolio.preserve_existing_account_routes`, `equivalence_groups` | ✅ 2026-12-02 라이브 채택 | 계좌 위치를 보존하고 VTV·AVUV를 S&P500 전환 자산으로 인정하되 VEA·VWO·DBC·DBMF는 정리. 월 분할 없이 다음 트리거에서 전체 전환 | 실제 계좌 한 방향 회전율 46.8%→34.1%, 약 2,700만원 절감. 월 10% 상태·주문 축소 로직은 실제 체결 전 철회. [[experiment_2026-12-02_low_turnover_transition_dry_run]] [[feature_2026-12-02_monthly_transition_cap]] |

## A′. 레짐 라벨/신뢰도 가공 (acting regime·blend를 흔드는 기능)

| # | 기능 | 위치 | 상태/값 | 하는 일 | 핵심 상호작용 |
|---|---|---|---|---|---|
| A7 | **regime_timing_source** | `regime_filter` | ✅ rule | acting regime을 rule로(앙상블보다 +3~5d 빠른 위험 진입) | vol_targeting 티어 전환 타이밍 결정. blend는 항상 HMM |
| A8 | **confirmation_count / cooldown (히스테리시스)** | `regime_filter` | 🔒 cf 1, cd 0 | 확정 레짐 전환 지연 | 확정레짐=vol 티어만, 비중은 blend가 결정 |
| A9 | **per_regime override (Crisis)** | `regime_filter.per_regime` | ✅ Crisis cf1/cd0 | 위기는 즉시 확정 | crisis_priority_threshold와 함께 위기 빠른 진입 |
| A10 | **crisis_priority_threshold** | `hmm` | ✅ 0.40 | blend[Crisis]≥0.40 즉시 Crisis + gate·smoothing 면제 | A2·A12·A13 면제 트리거 |
| A11 | **confidence_threshold + method + fallback** | `regime_filter` | ✅ thr 0.20, min | 신뢰도 미달 시 이전 확정 레짐 유지 | A12·anomaly가 신뢰도 입력 |
| A12 | **confidence_smoothing (가변 평활)** | `regime_filter` | ✅ ref 0.3 | 신뢰도 낮으면 새 blend 채택 지연(관성↑) | A13(α)·anomaly·crisis_priority와 결합 |
| A13 | **blend_smoothing_alpha (EWMA 평활)** | `regime_filter` | ✅ 0.5 | blend_probs 평활(whipsaw 억제) | A12가 이 α를 신뢰도로 가변화 |
| A14 | **anomaly (IsolationForest)** | `anomaly` | ✅ penalty 0.5 | 이상시장 → 신뢰도 하향 | A11·A12 입력(독립신호, detect_regime 자기참조 없음) |
| A15 | **stabilize_mapping + deadband** | `hmm` | ✅ db 0.3 | HMM state→regime 라벨 고정(가짜 플립 차단) | 레짐 안정성 → 리밸 빈도·blend에 간접 영향 |
| A16 | **override_threshold** | `hmm` | ✅ 0.50 | HMM/RF 다수결 채택 속도 | 레짐 결정 속도 |
| A17 | **RF 앙상블 (rf_weight/label_mode/forward_window)** | `hmm` | ✅ w0.70(2026-06-17 0.40→0.70), rule_at_future, fw0 | HMM 0.3 + RF 0.7 확률 블렌딩 | blend_probs 자체를 바꿈. RF↑=룰스럽고 안정(비율 스윕서 4지표 개선). fw>0이면 forward-looking([[experiment_2026-06-17_rf_hmm_weight_sweep]]) |
| A17b | **soft_rule_scale (룰 소프트 라벨)** | `regime.py:detect_regime_soft`, `engine.py`, `hmm.soft_rule_scale` | ⛔ None (실험 후 불채택 2026-07-01) | RF(하드 룰 근사) 자리에 룰의 하드 임계를 로지스틱 램프로 소프트화한 확률분포 주입 | **불채택** — 소프트화가 4지표 단조 악화(rf0.70 OFF 회복 110→242일·Martin 1.87→1.75). RF가 정확한 하드룰보다도 우수. opt-in·off 보존. [[experiment_2026-07-01_soft_rule_label]] |
| A18 | **min_covar / use_forward_hmm** | `hmm` | ✅ 1e-3 / ⛔ | HMM 방출 뾰족함(포화) / 1-step 예측 | min_covar↑면 포화 완화 → blend 분산 |
| A19 | **feature_smoothing (노이즈 피처 5일 평활)** | `features.py` `compute_features`/`compute_feature_matrix`, `config.feature_smoothing` | ✅ window 5, 6피처 | HMM 입력 빠른 시장 피처(vix_term_structure·vix·credit_signal·momentum_1m·commodity_mom_1m·dxy_mom_1m)를 5일 rolling 평균으로 평활 → 일별 표류↓ | **HMM 입력 자체를 늦춤** → blend·acting regime·vol 티어 전부 간접 영향. 백테스트는 리밸일만 재계산이라 회전 감소 미반영(본 효과는 라이브). [[experiment_2026-06-17_noise_smoothing_seed_fix]] |
| A20 | **hmm.fit_seeds (fit 시드 고정)** | `regime.py` `HmmRegimeClassifier`, `config.hmm.fit_seeds` | ✅ [42] | 매일 비지도 재학습 시 사용할 시드 목록. 단일 [42]면 학습이 결정적 → 센트로이드 점프·앵커 매핑 흔들림 제거. None이면 [42,7,13] 다중→최고점수 | **A15 stabilize_mapping(앵커)과 직결**: 다중 시드면 일별 승자 교체로 센트로이드 점프 → 앵커 매핑 실패. 단일 시드가 그 churn 근원 제거 |
| A21 | **signal data-quality guard** | `features.py:compute_feature_matrix`, `run.py:_run_market_analysis` | ✅ 선택피처 coverage≥80%·100일, 필수행 coverage≥70% | `^VIX9D` 같은 선택 피처의 부분 응답이 전체 학습표를 무너뜨리지 않게 열을 제외. 필수 학습표가 기준 미달이면 직전 정상 blend·자산군 목표·vol·VIX를 동결하고, 독립 가격신호 Crisis의 위험축소만 예외 허용 | **A12/A13 평활보다 앞단에서 입력을 차단**. A15 anchor·`prev_blend_probs`는 불량 회차에 갱신하지 않음. B1 drift는 직전 정상 목표와의 차이만 처리하므로 데이터 장애가 신규 risk-on 목표를 만들지 않음. 라이브 fail-safe이며 백테스트 성과변형 목적이 아님. [[fix_2026-09-01_trading_safety]] |

## B. 리밸런싱 트리거 (언제 매매할지)

`run.py:_compute_trigger` 현재 우선순위: ①실패매도/지연매수 복구 → ②쿨다운 → ③누적 drift. DD비상과 레짐전환은 꺼져 있다.

| # | 기능 | 위치 | 상태/값 | 하는 일 | 핵심 상호작용 |
|---|---|---|---|---|---|
| B1 | **drift_threshold (전체 포트폴리오 기준)** | `run.py:150`, `portfolio.py:560` | ✅ 6.0%(2026-12-02) | 전체 자산의 절대 비중차 합이 6%p를 넘으면 KRW/USD 동일 트리거. 실제 목표 복귀 이동액 약 3% | 개별종목 임계 없이 모든 차이를 누적. 원화/달러 등가 자산은 먼저 합산해 통화 이동을 drift로 오인하지 않음. 고정 목표라 가격 변화만 신규 시장신호를 만듦 |
| B1b | **`backtest/engine.py::_run_drift` 일일 재평가 (기준선 이동)** | `backtest/engine.py` | ✅ 2026-06-19 수정 | 거래 여부와 무관하게 매일 레짐·블렌딩을 재계산해 drift를 잼(이전엔 거래일에만 목표 갱신 → 신호 드리프트 누락) | **`_run_drift` 쓰는 모든 과거 실험의 절대 수치(리밸 횟수·tx·Martin 등)가 이 수정으로 다시 이동한다** — ewma_lambda 수정([[experiment_2026-06-16_voltarget_lambda_sweep]])과 같은 종류의 "기준선 이동". 회귀검증: 2.5년 스모크테스트에서 drift=1.5% 트리거율 16%→48.5%로 급증([[experiment_2026-06-19_drift_threshold_resweep3]]) |
| B1c | **모니터링 스케줄 1일 1회 통합** | `scripts/run_usd.sh`, launchd plist (리포 밖) | ✅ 2026-06-19 변경, 2026-06-25 시각조정 | 화~토 **04:00 KST**(서머타임=마감 1h 전, 비서머타임=마감 2h 전) monitor→usd 체인 1회. 월 monitor만(주말 trigger 새로고침). krw는 그대로 10:00, 그날 04:00 monitor 결과 사용. ⚠️ 05:00은 서머타임에 마감 동시호가 순간(16:00 EDT=05:00 KST)에 걸려 DBC·DBMF 저유동 ETF 호가 0 스킵 발생 → 04:00으로 이동 | 이전엔 09:30/23:00 두 번 모니터링해서 국장이 먼저 거래하면 그 효과가 23:00 재계산에 반영돼 미장 트리거가 깎이는 일이 가능했음(둘 다 같은 전체-drift를 쓰는데 평가 시점이 달라 생기는 불일치). 하루 1번으로 양쪽이 같은 스냅샷을 쓰게 통일. `trigger_max_age_hours`(기본 8h) 한도 내 유지가 핵심 제약 — 월요일 monitor-only가 그 안전장치 |
| B2 | **min_rebalance_interval_days (쿨다운)** | `rebalancing` | 🔒 0 | 매매 쿨다운 | 0이면 drift>임계 즉시. DD비상·지연매수는 무시 |
| B3 | **drawdown_emergency 트리거** | `run.py:127` | ⛔ false | DD≤moderate(-20%) 강제 트리거 | 예측·추가 방어 없이 고정 비중만 유지하기 위해 제거 |
| B4 | **deferred_buys 트리거** | `run.py:130` | ✅ | 미처리 T+2 매수 있으면 즉시 | C4와 짝 |
| B5 | **regime_change_trigger** | `rebalancing` | ⛔ false | 레짐변경 시 drift 우회 강제리밸 | drift가 이미 포섭(redundant) |
| B6 | **per_ticker_drift_threshold** | `rebalancing` | 🔒 0 | 개별종목 이탈 임계 | min_order_krw(C8)가 잔주문 필터 대체 |
| B7 | **max_run/max_monthly_turnover** | `rebalancing` | ⛔ 0 | 회전율 상한 | 라이브 과회전 억제용(6월 0.30 복구 예정) |

## C. 실행·계좌·결제 (어떻게 체결할지)

| # | 기능 | 위치 | 상태/값 | 하는 일 | 핵심 상호작용 |
|---|---|---|---|---|---|
| C1 | **USD/KRW 분리 + USD 배정 waterfall** | `portfolio.py:235` | ✅ | USD 한도 내 우선순위(commodity·MF→USD equity→intl→bond_usd→cash_usd) 배정, 부족분 equity_etf·bond_krw로 KRW 대체 | **USD 한도가 목표 비중을 왜곡**. 라이브 합성 순환매·과회전 주범([[project-live-turnover-vs-backtest-gap]]) |
| C2 | **usd_cash_min / krw_cash_min** | `rebalancing` | 🔒 1% | 계좌별 최소현금 reserve | waterfall·정규화에 반영 |
| C3 | **T+2 synthetic reallocation** | `portfolio.py:502`, `run.py:569` | ✅ | 지연 USD매수를 KRW 동등자산(synthetic_pairs)으로 임시 노출 | C4와 짝. 라이브 합성 순환매 원인 |
| C4 | **deferred_buys / SettlementTracker** | `settlement.py`, `executor.py` | ✅ | T+2 미결제로 못 산 매수 이연 | B4 트리거·C3 합성과 연동 |
| C4b | **USD 미결제 순매매 NAV 보정** | `executor.py:_compute_usd_nav_cash` | ✅ | 해외 체결기준 잔고의 현금을 `출금가능 예수금 + 미결제 매도 - 미결제 매수`로 계산. 당일 매수 종목은 이미 stocks에 들어오므로 gross 매도만 더해 매수액을 이중계산하지 않음 | **총자산·USD/KRW 비중·drift·peak·입출금 자동감지·알파·주문 수량에 직접 영향.** 주문가능 API 실패 폴백은 미결제 순매매를 제외한 출금가능 예수금만 사용해 재사용 가능 자금을 과대평가하지 않음. [[fix_2026-08-28_usd_pending_net_settlement]] |
| C5 | **buffer_floor** | `portfolio.py:473` | ⛔ 빈 리스트 | 버퍼자산 최소비중 강제 | 모든 레짐 cash≥0.08이라 redundant |
| C6 | **orderable cap (KRW/USD) + 잔고부족 축소 재시도** | `executor.py:952,1000`, `_execute_buy_capped` | ✅ | 매도 직후 1회 cap으로 비례 축소 + 매수 거부(APBK0952) 시 한도 재조회·금액 ~3%씩 축소 후 같은 종목 재시도(최대 2회) | 사전 cap만으로는 max_buy_qty가 T+2 매도대금 과대반영→순서상 마지막 매수가 거부됨(fix_2026-06-18). 축소 재시도로 종목 유지([[feedback-illiquid-fix-over-swap]]), 최종 실패만 C4 deferred |
| C7 | **illiquid_order_handling + bounded fill FSM** | `executor.py:_wait_for_fill` | ✅ 468370·218420, 종목당 180초 상한 | 얇은 종목 주문 분할·재가격. 취소 성공 후 미체결 잔량만 재주문하고, 취소 미확인 시 신규 주문 금지. 218420은 반복 미체결로 200만원 분할·0.3% 재가격 적용 | C10 매도우선과 결합하되 한 종목이 전체 주문을 장시간 막지 않음. C15 실패매도·지연매수 큐와 짝. [[fix_2026-09-01_trading_safety]] [[operation_2026-12-03_trade_review_and_fixed_monitor]] |
| C8 | **min_order_krw** | `rebalancing` | 🔒 1만원 | 잔주문 필터 | B6 대체 |
| C9 | **order_throttle_s + 잔고수량 캐시** | `rebalancing`, `executor.py` | 🔒 1.0s | 주문 간 대기 + 포트폴리오 조회에서 확보한 매도가능수량 재사용. EGW00215는 2→4초 별도 backoff | 종목별 잔고 재조회 제거로 C10 다종목 매도 시 API burst 축소 |
| C10 | **sell-first-then-buy + orphan 매도** | `executor.py:656,1085` | ✅ | 매도로 현금 확보 후 매수, 유니버스 외 보유 청산 | orphan은 drift/target에서 제외 |
| C11 | **_correct_peak_for_io** | `executor.py:422` | ✅ | 입출금을 drawdown peak·벤치마크 알파에서 보정 | 입금이 DD를 가짜 리셋하는 것 방지 → B3·A6 트리거 정확도. **C13과 짝** — 감지 net_flow가 `benchmark.py`로도 흘러 SPY 주수를 조정 |
| C13 | **입출금 감지 백엔드 우선순위** | `deposit_log.py:342` | ✅ | ①deposits.csv 기록 → ②KIS profits 역산(Δ원금−실현손익) → ③휴리스틱(Δ>10%, <30h) | **빈 CSV가 ②③을 막던 버그 수정(2026-08-01)** — 헤더만 있는 CSV를 '0건 확정'으로 처리해 2,200만원 입금을 놓쳤다. 이제 *구간 내 기록이 있을 때만* CSV 채택 |
| C14 | **excluded_krw_accounts (성과 제외)** | `executor.py:332,681`, `rebalancing` | ✅ `["KRW_1"]` | 지정 KRW 계좌를 **없는 계좌로 취급** — 주문·비중·drift는 물론 총자산·peak·드로우다운·알파·원금에서도 전부 제외 | **C13과 강하게 상호작용**: KRW_1↔USD는 계좌번호가 같아 환전이 외부 입출금으로 안 잡히는데, 제외 기준 원금으로 보면 환전이 순유입으로 나타나 ②가 자동 감지한다. 반대로 **제외 계좌에서 수동 매매하면 실현손익이 섞여 ② 오염** |
| C12 | **_adjust_tick** | `executor.py:238` | ✅ | 호가단위 가격 반올림 | — |
| C15 | **failed_sells 영속 큐** | `settlement.py`, `executor.py`, `run.py` | ✅ TTL 5영업일 | timeout·오류 매도를 state에 저장하고 다음 monitor에서 쿨다운을 무시해 재시도. 실제 체결금액만 회전율·매도대금에 반영 | B4 deferred_buys의 매도 대칭. C7 timeout·C10 sell-first와 결합. 열린 주문 미확정(`unknown_open`)은 Slack 오류로 즉시 강조 |
| C16 | **계좌별 일일 비중 대시보드** | `executor.py:get_account_snapshot`, `messenger.py:send_fixed_monitor` | ✅ 기존 monitor 때 항상 전송 | 리밸런싱 여부와 무관하게 계좌별 평가액·현금·종목 비중을 Slack 가로 막대로 표시. KRW_1도 `자동관리 제외`로 조회 표시에 포함 | **표시 전용**이라 B1 drift·주문·성과에는 영향 없음. C14 제외계좌 기준은 유지하며, 대시보드의 `조회 전체`와 성과 기준 `자동운용`을 분리 표기 |

---

## 상호작용 맵 — 실험 시 함께 고려해야 할 조합

한 기능을 실험할 때 **아래 짝이 동시에 켜져 있으면 결과가 교란/희석**된다. 실험 전 사용자에게
"이 기능들을 고정할지/함께 토글할지" 확인하고 범위를 합의한다.

| 실험 대상 | 함께 봐야 할 기능 | 이유 (교란 방식) |
|---|---|---|
| vol_targeting / floor / target_vol | **B1 리밸 모드**, A1 core30, A6 drawdown_scaling | floor 결론이 drift vs calendar 리밸에서 뒤집힘([[feedback-backtest-rebal-mode-drift]]). core30이 vol을 70%로 희석. drawdown_scaling과 이중축소 |
| corroboration_gate (A2) | A1 core30, A10 crisis_priority, A12/A13 평활 | core30 희석 + crisis_priority가 게이트 면제. 평활이 blend를 늦춰 게이트 입력 변화 |
| regime_targets 비중 | A1 core30, vol_targeting | core30이 30%를 Goldilocks로 덮어 per-regime 비중 효과 축소([[feedback-regime-targets-no-tuning.md]]) |
| 신뢰도/평활 (A11~A14) | 서로 + A10 crisis_priority | confidence·anomaly·두 평활이 한 신뢰도 파이프라인을 공유. crisis_priority가 전부 면제 |
| 리밸 트리거 (B1·B2·B5) | C1 USD waterfall, B7 turnover cap | 백테스트 회전 ≠ 라이브 회전(USD합성). drift 줄여도 라이브 과회전 안 줄수도([[project-live-turnover-vs-backtest-gap]]) |
| 유니버스 종목 추가/교체 | C1 waterfall, C7 illiquid, A3/A4 caps, asset_routing | KRW/USD 라우팅·유동성·상한·합성쌍(synthetic_pairs) 동시 갱신 필요 |
| drawdown_scaling 재가동 (A6) | vol_targeting, B3 DD트리거 | vol과 이중축소(끈 이유). B3 트리거는 별개로 유지 중 |
| 노이즈 평활/시드 (A19·A20) | A12/A13 평활, A15 앵커, B1 리밸 모드 | A19는 HMM *입력*을 늦추고 A12/A13은 *출력*(blend)을 늦춤 — 회전 감소 효과가 겹쳐 귀속 모호. A20은 A15 앵커 안정성과 직결. 백테스트는 회전 효과 미반영(라이브 모니터링 필요) |
| 데이터 품질 guard (A21) | A12/A13 평활, A15 anchor, B1 drift, A0-2 vol, A4 VIX cap | 불량 회차에는 출력평활에 새 값을 넣지 않고 직전 blend·목표·vol·VIX를 함께 동결해야 일부 입력만 새로 반영되는 위험증가를 막음. 가격 기반 Crisis만 예외 |
| 성과 지표(알파·DD·Ulcer) 해석 | **C14 제외계좌**, C13 입출금 감지, C11 peak 보정 | 세 개가 한 파이프라인이다. 제외계좌가 바뀌면 총자산·원금 *기준*이 바뀌어 state 재앵커(peak_krw·bench_spy_shares·last_principal_krw) 없이는 다음 실행이 기준차를 입출금으로 오인한다. 알파 이력도 기준 전후로 불연속([[project-krw1-perf-exclusion]]) |

## 백테스트 충실도 체크리스트 (실험 코드 작성 시)

- [ ] `BacktestEngine`에 `drift_threshold`를 config에서 읽어 전달했는가? (안 하면 캘린더 리밸 → 라이브와 다름)
- [ ] `cooldown_days`도 config(`min_rebalance_interval_days`)에서 읽었는가?
- [ ] core_satellite·vol_targeting·평활 등 현행 켜짐 기능을 의도대로 고정/토글했는가?
- [ ] USD 단일통화 백테스트 한계 — 라이브 합성 순환매·실제 회전 미반영을 결론에 명시했는가?
- [ ] **vol targeting `use_portfolio_vol` 경로 死(2026-06-16 발견, 2026-06-17 정정)**: 백테스트·**라이브 양쪽 모두** vol 계산에 신호 티커 가격(SPY·^VIX·TLT·HYG·DX-Y·DJP)을 넘기는데 가중치는 유니버스 티커 키 → 교집합 0(`set(signal.tickers)&set(universe)=∅`) → `port_vol=0` → SPY `realized_vol`(features.py 고정 λ=0.94) 폴백. **∴ config `ewma_lambda`와 '실포트 vol 사용'은 라이브·백테스트 모두에서 死 손잡이이며 둘 사이 괴리는 없음**(이전 '괴리' 서술 철회). vol 반응속도 실험은 양쪽에 유니버스 가격을 주입해 경로를 살린 뒤에야 유효(experiment_2026-06-16_voltarget_lambda_sweep).
- [ ] 평가는 고정 4지표(롤링CAGR·Ulcer·회복기간·Martin)로 했는가?([[feedback-evaluation-metrics-standard]])
