# 오프라인 지표 — 수익률 MAE·skill, 부호 적중률(비교 기준 2개), 날짜별 rank IC(HAC 보정), Direction 구간표, 사전 등록 판정(개정 ③ 제외 표 포함)
import math

import numpy as np
import pandas as pd

from offline.rules import BUCKET_MIN_N, HIT_ABS_PCT, HIT_MIN_N, IC_HAC_LAG, IC_MIN_NAMES, IC_T_MIN, SKILL_MIN

# Direction 점수 구간 (Scorer.pred가 내는 값)
BUCKETS = (-10, -5, 0, 5, 10)
# 적중률 95% 구간의 z
_Z = 1.96


# 채점 가능한 행 — 예측·실제 5일 수익률이 모두 있는 것
def pairs(table: list[dict]) -> list[dict]:
    out = []
    for r in table:
        p, a = r.get("pred_ret"), r.get("actual_ret")
        if p is None or a is None or pd.isna(p) or pd.isna(a):
            continue
        out.append(r)
    return out


# 수익률 MAE — 모델 vs "0% 예측", skill = 1 − MAE_model / MAE_zero (표본·분모 0이면 None)
def mae(table: list[dict]) -> dict:
    rs = pairs(table)
    n = len(rs)
    if n == 0:
        return {"n": 0, "mae_model": None, "mae_zero": None, "skill": None}
    model = sum(abs(r["pred_ret"] - r["actual_ret"]) for r in rs) / n
    zero = sum(abs(r["actual_ret"]) for r in rs) / n
    skill = 1 - model / zero if zero > 0 else None
    return {"n": n, "mae_model": model, "mae_zero": zero, "skill": skill}


# Wilson 95% 구간 (k/n)
def wilson(k: int, n: int, z: float = _Z) -> tuple[float, float] | tuple[None, None]:
    if n <= 0:
        return None, None
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return mid - half, mid + half


# 적중률 한 줄 (k, n, 비율, 95% 구간)
def rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n if n else None, "lo": lo, "hi": hi}


# 부호 적중률 — |예측| > threshold% 표본만, 같은 표본에서 "항상 상승"과 "직전 5일 모멘텀 부호" (0은 적중 아님)
def hits(table: list[dict], threshold: float = HIT_ABS_PCT) -> dict:
    rs = [r for r in pairs(table) if abs(r["pred_ret"]) > threshold]
    n = len(rs)
    model = sum(1 for r in rs if r["pred_ret"] * r["actual_ret"] > 0)
    up = sum(1 for r in rs if r["actual_ret"] > 0)
    mom = sum(1 for r in rs if r.get("mom_ret") is not None and not pd.isna(r["mom_ret"])
              and r["mom_ret"] * r["actual_ret"] > 0)
    return {"threshold_pct": threshold, "n": n,
            "model": rate(model, n), "up": rate(up, n), "momentum": rate(mom, n)}


# Newey-West(HAC) 자기상관 보정 t-통계량 — 국면 군집에 의한 IC t-값 과대추정 완화
def hact(vals: pd.Series, max_lag: int = IC_HAC_LAG) -> float | None:
    n = len(vals)
    if n < 2:
        return None
    x = vals.to_numpy(dtype=float)
    mean = float(x.mean())
    u = x - mean
    sample_var = float(np.dot(u, u) / (n - 1))
    if sample_var <= 0:
        return None
    gamma0 = float(np.dot(u, u) / n)
    lags = min(max_lag, n - 1) if n >= 3 else 0
    long_run = gamma0
    for k in range(1, lags + 1):
        weight = 1.0 - k / (lags + 1)
        cov = float(np.dot(u[k:], u[:-k]) / n)
        long_run += 2.0 * weight * cov
    # 음수·과소 장기 분산의 하한 = 표본 분산의 절반 — t_hac는 일반 t의 √2배까지 커질 수 있다
    # (보수적 하한이 아니므로 판정은 judgment에서 min(t, t_hac)로 한다)
    adj_var = max(long_run * (n / (n - 1)), sample_var * 0.5)
    return mean / math.sqrt(adj_var / n)


# 날짜별 횡단 Spearman rank IC — 순위(평균 순위) 뒤 피어슨 상관, 종목 수 미달·순위 상수 날짜는 제외
def ic(table: list[dict], min_names: int = IC_MIN_NAMES) -> dict:
    rs = pairs(table)
    series: dict[str, float] = {}
    excluded: dict[str, str] = {}
    if rs:
        df = pd.DataFrame(rs)[["base_date", "pred_ret", "actual_ret"]]
        for day, g in df.groupby("base_date", sort=True):
            if len(g) < min_names:
                excluded[str(day)] = f"종목 {len(g)}개 < {min_names}"
                continue
            ranks = g[["pred_ret", "actual_ret"]].rank(method="average")
            value = ranks["pred_ret"].corr(ranks["actual_ret"])
            if pd.isna(value):
                excluded[str(day)] = "순위 상수"
                continue
            series[str(day)] = float(value)
    n = len(series)
    vals = pd.Series(list(series.values()), dtype=float)
    mean = float(vals.mean()) if n else None
    std = float(vals.std(ddof=1)) if n >= 2 else None
    t = mean / (std / math.sqrt(n)) if n >= 2 and std and std > 0 else None
    t_hac = hact(vals, IC_HAC_LAG) if t is not None else None
    return {"dates": n, "mean": mean, "std": std, "t": t, "t_hac": t_hac, "min_names": min_names,
            "excluded": len(excluded), "series": series, "excluded_dates": excluded}


# Direction 구간별 실제 5일 수익률 평균과 건수
def buckets(table: list[dict]) -> list[dict]:
    rs = pairs(table)
    out = []
    for b in BUCKETS:
        vals = [r["actual_ret"] for r in rs if r.get("direction") is not None and round(float(r["direction"])) == b]
        out.append({"score": b, "n": len(vals), "mean_ret": sum(vals) / len(vals) if vals else None})
    return out


# 전체 지표
def stats(table: list[dict]) -> dict:
    return {"rows": len(table), "usable": len(pairs(table)),
            "mae": mae(table), "hits": hits(table), "ic": ic(table), "buckets": buckets(table)}


# 사전 등록 판정 — 넷 다 통과해야 PASS, 표본 부족으로 판정 불가면 실패
def judgment(st: dict, *, overlap: bool = False) -> dict:
    checks: dict[str, bool] = {}
    notes: dict[str, str] = {}

    # IC — 일반 t와 HAC t 중 작은 값으로 판정 (rules.py 개정). 둘 중 하나라도 없거나(키 없는 옛 표 포함) NaN·무한대면 판정 불가 → 실패
    plain = st["ic"]["t"]
    robust = st["ic"].get("t_hac")
    ok = all(v is not None and math.isfinite(v) for v in (plain, robust))
    t = min(plain, robust) if ok else None
    checks["ic"] = t is not None and t >= IC_T_MIN
    if plain is None:
        notes["ic"] = f"판정 불가: 유효 날짜 {st['ic']['dates']}개 (날짜당 {IC_MIN_NAMES}종목 이상, 2개 이상·분산 > 0 필요)"
    elif robust is None:
        notes["ic"] = f"판정 불가: t={plain:.2f}인데 HAC t 없음"
    elif not ok:
        notes["ic"] = f"판정 불가: t={plain:.2f} · t_HAC={robust:.2f} (유한한 값이 아님)"
    else:
        notes["ic"] = f"t={plain:.2f} · t_HAC={robust:.2f} → 판정값 {t:.2f} (기준 ≥ {IC_T_MIN})"

    skill = st["mae"]["skill"]
    checks["skill"] = skill is not None and skill > SKILL_MIN
    notes["skill"] = "판정 불가: 표본 없음" if skill is None else f"skill={skill:.4f} (기준 > {SKILL_MIN})"

    h = st["hits"]
    m, up, mom = h["model"]["rate"], h["up"]["rate"], h["momentum"]["rate"]
    checks["hit"] = h["n"] >= HIT_MIN_N and m is not None and m > up and m > mom
    if h["n"] == 0:
        notes["hit"] = "판정 불가: |예측| > 1% 표본 없음"
    elif h["n"] < HIT_MIN_N:
        notes["hit"] = f"판정 불가: |예측| > 1% 표본 부족 ({h['n']} < {HIT_MIN_N})"
    else:
        notes["hit"] = f"모델 {m:.3f} / 항상 상승 {up:.3f} / 5일 모멘텀 {mom:.3f} (n={h['n']})"

    qual = [b for b in st["buckets"] if b["n"] >= BUCKET_MIN_N]
    rising = len(qual) >= 2 and all(a["mean_ret"] < b["mean_ret"] for a, b in zip(qual, qual[1:]))
    checks["bucket"] = rising
    notes["bucket"] = (f"판정 불가: 건수 {BUCKET_MIN_N} 이상 구간 {len(qual)}개" if len(qual) < 2
                       else " < ".join(f"{b['score']:+d}:{b['mean_ret']:+.2f}%" for b in qual)
                       + (" (점수 순 증가)" if rising else " (점수 순 증가 아님)"))

    passed = all(checks.values()) and not overlap
    if overlap:
        notes["overlap"] = "컷 간격 < 5거래일 — 블록이 겹쳐 판정 무효 (주입용 표 생성 전용)"
    return {"pass": passed, "checks": checks, "notes": notes,
            "message": "PASS" if passed else "Direction 효과 0 고정"}


# 기준일에 거래정지였던 컷을 뺀 표 (rules.py 개정 ③) — 표식이 True인 행만 뺌, None(알 수 없음)·표식 없는 옛 행은 남김
def tradables(table: list[dict]) -> list[dict]:
    return [r for r in table if r.get("halted") is not True]


# 개정 ③ 판정 — 전체 표 판정(judgment 그대로)과 기준일 정지 제외 표 판정이 모두 통과해야 PASS
# 제외 표는 더하기만 하고 전체 표를 바꿔 끼우지 않음 → 통과가 쉬워지는 경우 없음. tradable = 제외 표의 판정 전체
def ruling(full: dict, spare: dict, *, overlap: bool = False) -> dict:
    head = judgment(full, overlap=overlap)
    rest = judgment(spare, overlap=overlap)
    dropped = full["rows"] - spare["rows"]
    failed = [k for k, ok in rest["checks"].items() if not ok] + (["컷 겹침"] if overlap else [])
    note = (f"통과 — 기준일 정지 {dropped}행 제외" if rest["pass"]
            else f"실패 — {', '.join(failed)} (기준일 정지 {dropped}행 제외)")
    passed = head["pass"] and rest["pass"]
    return {"pass": passed, "checks": {**head["checks"], "tradable": rest["pass"]},
            "notes": {**head["notes"], "tradable": note},
            "message": "PASS" if passed else "Direction 효과 0 고정", "tradable": rest}
