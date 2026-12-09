# Transformer 인코더 기반 주가 예측 서비스
import hashlib
import io
import json
import logging
import math
import threading
import time
import zlib
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, Dataset
from config import settings
# 사양(SPEC·FEATURES·WARM)과 버전 — 종목별 core()·공용 학습·서빙 추론이 같은 값을 씀 (정의는 spec.py 한 곳)
from service.ai.spec import FEATURES, PROFILE, SPEC, VERSION, WARM
from service.infra.ttl_cache import TTLCache
from service.market.holidays import CLOSE, KST, lastday, mkt, nextday

logger = logging.getLogger(__name__)

# 공용 모델 파일 — offline.pool이 쓰고 서빙(artifact)이 읽음, 폴더는 settings.pooled_dir
WEIGHTS = "weights.pt"
META    = "meta.json"

# 예측 캐시 키 접두사 — 모델 출처·사양 버전·가중치 해시·검증 상태를 키에 포함해 재배포/승인 전환 시 즉시 격리
# (v2: base_close·base_date, v3: {date, close, change_pct}·skill, v4: source·validated·spec, v5: 모델 지문 포함)
_KEY = "pred:v5:"
# 종목별 즉석 학습 최소 확정 일봉 수 — 미만이면 학습하지 않음
_MIN_ROWS = 200
# 공용 모델 추론 최소 확정 일봉 수 — 피처 워밍업(WARM) + 시퀀스 길이(seq)
_MIN_INFER_ROWS = WARM + SPEC["seq"]
# 타깃 구간 최대 허용 달력일 — 장기 거래정지로 5거래일 타깃이 수 주 이상 벌어진 윈도우는 학습에서 제외
_MAX_SPAN_DAYS = 25
# 다중 지평선(1~5일) 손실 가중치 — 1일차(장중 방향성)·5일차(스윙/Rank IC)에 더 높은 비중
_HORIZON_WEIGHTS = (1.0, 0.75, 0.75, 1.0, 1.5)
# 기준일이 최근 확정 거래일과 다를 때(공급자 지연 등) 캐시 초
_LAG_TTL = 600
# 캐시 최소 초
_MIN_TTL = 60
# FDR 일봉 조회 대기 한도(초) — FinanceDataReader에는 타임아웃이 없어 별도 데몬 스레드에서 돌리고, 넘기면 버림(예측 실패)
_FDR_WAIT = 15.0
# timebox 동시 실행 상한 — 외부 공급자 행(hang) 지속 시 버려진 데몬 스레드 무한 누적 방지
_TIMEBOX_SLOTS = threading.BoundedSemaphore(8)


# 예측 캐시 유효기간(초) — 입력(확정 일봉)이 바뀔 수 있는 다음 시점(다음 개장일 15:30 KST)까지, 최소 60초
# 기준일이 가장 최근 확정 거래일보다 이전(공급자 지연)·이후(미완성봉 의심)이거나 없으면 600초
def predttl(base_date: str | None, now: datetime) -> float:
    try:
        base = date.fromisoformat(base_date)
    except (TypeError, ValueError):
        return _LAG_TTL
    if now.tzinfo is not None:
        now = now.astimezone(KST)
    last = lastday(now)
    if base != last:
        return _LAG_TTL
    day = nextday(last)
    until = now.replace(year=day.year, month=day.month, day=day.day,
                        hour=CLOSE.hour, minute=CLOSE.minute, second=0, microsecond=0)
    return max((until - now).total_seconds(), _MIN_TTL)


# 종목 코드 고정 시드 — 같은 입력이면 같은 예측 (프로세스마다 다른 hash() 대신 crc32)
def codeseed(symbol: str) -> int:
    return zlib.crc32(symbol.zfill(6).encode())


# 한도 초과 — timebox가 한도 안에 끝나지 않은 호출을 버림 (조회 자체가 낸 TimeoutError와 구분)
class Overtime(TimeoutError):
    pass


# 한도 있는 호출 — call을 데몬 스레드에서 돌리고 wait초까지만 기다림. 끝나면 결과(스레드 안 예외는 다시 올림), 넘기면 Overtime
# 동시 슬롯 상한(_TIMEBOX_SLOTS)으로 장애 시 데몬 스레드 무한 누적을 막고, 늦은 값·예외는 스레드 안에서 흡수
def timebox(call, wait: float, name: str = "timebox"):
    if not _TIMEBOX_SLOTS.acquire(blocking=False):
        raise Overtime("외부 조회 동시 한도 초과")
    box: dict = {}

    def body() -> None:
        try:
            box["value"] = call()
        except BaseException as e:
            box["error"] = e
        finally:
            _TIMEBOX_SLOTS.release()

    worker = threading.Thread(target=body, name=name, daemon=True)
    worker.start()
    worker.join(wait)
    if worker.is_alive():
        raise Overtime(f"{wait:g}초 안에 응답 없음")
    if "error" in box:
        raise box["error"]
    return box["value"]


# 일봉 → 거래정지일 표 (bool, 날짜순·같은 날짜는 마지막 행) — 거래량 0 · 시가·고가·저가 0 · 종가 양수인 행, 필수 열이 없으면 ValueError
# 네이버·FDR은 정지일을 이 꼴의 행으로 남겨 날짜가 끊기지 않음 — features()의 평탄봉 보정과 windows()의 윈도우 제외가 이 표 하나를 씀
def halts(df: pd.DataFrame) -> pd.Series:
    missing = [c for c in ("Open", "High", "Low", "Close", "Volume") if c not in df.columns]
    if missing:
        raise ValueError(f"필수 컬럼 부족: {missing}")
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    o, hi, lo, c, v = (df[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    return (v == 0) & (o == 0) & (hi == 0) & (lo == 0) & (c > 0)


# 일봉(Open·High·Low·Close·Volume) → 피처 13열 (FEATURES 순서, 앞 WARM행 버림, 각 행은 그날까지의 값만 씀)
# KRX 거래정지일(Volume=0 & O=H=L=0 & Close>0)만 평탄봉으로 보정하고, 그 외 NaN·inf·정상일 0가는 ValueError
def features(df: pd.DataFrame) -> pd.DataFrame:
    # 필수 열 검사는 halts()가 함 (없으면 ValueError)
    halt = halts(df)
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    o, hi, lo, c, v = (df[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    # KRX 거래정지일(거래량 0, 시·고·저 0, 종가 양수)은 전일 종가 기준 평탄봉으로 보정
    if halt.any():
        o  = o.where(~halt, c)
        hi = hi.where(~halt, c)
        lo = lo.where(~halt, c)
    # RSI14 — 14일 무변동(gain=0, loss=0)은 중립 50으로 처리
    delta = c.diff()
    gain  = delta.where(delta > 0, 0.0).rolling(window=14).mean()
    loss  = (-delta.where(delta < 0, 0.0)).rolling(window=14).mean()
    flat  = (gain == 0) & (loss == 0)
    rsi   = pd.Series(
        np.where(flat, 50.0, 100 - (100 / (1 + gain / (loss + 1e-10)))),
        index=df.index,
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        ret     = np.log(c / c.shift(1))
        sigma20 = ret.rolling(window=20).std(ddof=0)
        h20     = hi.rolling(window=20).max()
        l20     = lo.rolling(window=20).min()
        out = pd.DataFrame({
            "ret":     ret,
            "ret5":    np.log(c / c.shift(5)),
            "gap":     np.log(o / c.shift(1)),
            "range":   np.log(hi / lo),
            "body":    np.log(c / o),
            "clv":     np.where(hi > lo, (2 * c - hi - lo) / (hi - lo), 0.0),
            "ma5":     c / c.rolling(window=5).mean() - 1,
            "ma20":    c / c.rolling(window=20).mean() - 1,
            "sigma20": sigma20,
            "ret_z":   ret / np.maximum(sigma20, 1e-4),
            "pos20":   np.where(h20 > l20, (c - l20) / (h20 - l20) - 0.5, 0.0),
            # 거래정지일(거래량 0)에도 유한
            "vol":     np.log((v + 1) / (v.rolling(window=20).mean() + 1)),
            "rsi":     rsi / 100 - 0.5,
        }, index=df.index)[list(FEATURES)].iloc[WARM:]
    bad = ~np.isfinite(out.to_numpy())
    if bad.any():
        row, col = np.argwhere(bad)[0]
        raise ValueError(f"피처 비유한값(NaN/inf): {FEATURES[col]} {out.index[row]}")
    return out


# 피처 → 윈도우 (X: 끝 행까지 seq행, y: 끝 행 종가 대비 1~horizon일 뒤 종가의 누적 로그수익률, ends: 끝 행 번호)
# close는 일봉 종가 — 피처 날짜로 맞춤, 비었거나 0 이하면 ValueError; 장기 거래정지 구간(달력일 > _MAX_SPAN_DAYS) 제외
# halt(halts()의 정지일 표)를 주면 기준일(끝 행)이나 타깃 horizon일에 정지 행이 있는 윈도우도 제외 (표 색인 종류가 피처와 다르면 ValueError)
# — 날짜가 이어진 평탄봉은 달력 검사에 안 걸려, 빼지 않으면 타깃이 전부 0인 윈도우가 학습·검증에 들어감
def windows(feats: pd.DataFrame, close: pd.Series, seq: int = SPEC["seq"], horizon: int = SPEC["horizon"],
            halt: pd.Series | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    close = close.sort_index()
    close = close[~close.index.duplicated(keep="last")]
    close = close.reindex(feats.index).astype(float).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        logc = np.log(close)
    if not np.isfinite(logc).all():
        raise ValueError("종가가 비었거나 0 이하")
    x     = feats.to_numpy(dtype=float)
    count = len(x) - seq - horizon + 1
    if count <= 0:
        return np.empty((0, seq, x.shape[1])), np.empty((0, horizon)), np.empty(0, dtype=int)
    ends = np.arange(seq - 1, seq - 1 + count)
    if isinstance(feats.index, pd.DatetimeIndex):
        max_days = max(_MAX_SPAN_DAYS, horizon * 5)
        spans = (feats.index[ends + horizon] - feats.index[ends]).days
        ends = ends[spans <= max_days]
    if halt is not None:
        # 정지 표 색인은 피처 색인과 같은 종류(날짜 여부·시간대)여야 함 — 다르면 날짜가 하나도 안 맞아 전부 '정지 아님'이 되므로 거부
        dated = isinstance(feats.index, pd.DatetimeIndex)
        if isinstance(halt.index, pd.DatetimeIndex) != dated or (dated and halt.index.tz != feats.index.tz):
            raise ValueError(f"정지 표 색인이 피처 색인과 다름: {type(halt.index).__name__}·{getattr(halt.index, 'tz', None)}")
        # 정지 표를 피처 날짜에 맞춤 (표에 없는 날짜는 정지 아님) → 끝 행 ~ 끝 행 + horizon 사이 정지 행 수가 0인 윈도우만 남김
        halt = halt.sort_index()
        halt = halt[~halt.index.duplicated(keep="last")]
        stop = halt.reindex(feats.index, fill_value=False).to_numpy(dtype=bool)
        hits = np.concatenate([[0], np.cumsum(stop)])
        ends = ends[hits[ends + horizon + 1] - hits[ends] == 0]
    if len(ends) == 0:
        return np.empty((0, seq, x.shape[1])), np.empty((0, horizon)), np.empty(0, dtype=int)
    X = np.stack([x[e - seq + 1: e + 1] for e in ends])
    y = np.stack([logc[e + 1: e + 1 + horizon] - logc[e] for e in ends])
    return X, y, ends


# 시간순 분할 (윈도우 수 → 학습 윈도우 수, 검증 첫 윈도우 번호) — 검증은 뒤쪽 15%(최소 20)
# 학습은 검증 앞 horizon개를 버림(purge) → 학습 타깃의 마지막 날 < 검증 첫 윈도우의 기준일(컷)
def holdout(total: int, horizon: int = SPEC["horizon"]) -> tuple[int, int]:
    nval = max(int(total * SPEC["val"]), SPEC["valmin"])
    v0   = total - nval
    ntr  = v0 - horizon
    if ntr < 10:
        raise ValueError(f"학습 윈도우 부족: 전체 {total}개 (검증 {nval}, purge {horizon})")
    return ntr, v0


# 표준화 통계 — 피처 평균·표준편차(rows), 타깃 표준편차(targets, 열마다), 표준편차 0이면 1
def moments(rows: np.ndarray, targets: np.ndarray) -> dict:
    rows, targets = np.asarray(rows, dtype=float), np.asarray(targets, dtype=float)
    sd, ysd = rows.std(axis=0), targets.std(axis=0)
    return {
        "mu":  rows.mean(axis=0),
        "sd":  np.where(sd > 1e-12, sd, 1.0),
        "ysd": np.where(ysd > 1e-12, ysd, 1.0),
    }


# 피처 표준화 + 이상치 클리핑 (±SPEC["clip"], 상·하한가·권리락 극단값 완화)
def zscore(x: np.ndarray, stats: dict) -> np.ndarray:
    clip = SPEC["clip"]
    return np.clip((np.asarray(x, dtype=float) - stats["mu"]) / stats["sd"], -clip, clip)


# 일봉 → 학습·검증 표본 (통계는 학습 윈도우의 입력 행·타깃으로만 계산, 타깃은 표준편차로만 나눔)
# 반환: feats·X·y·ends(원본), ntr·v0(분할), cut(검증 첫 윈도우의 기준일), stats, xt·yt(학습), xv·yv(검증)
def samples(df: pd.DataFrame, seq: int = SPEC["seq"], horizon: int = SPEC["horizon"]) -> dict:
    feats      = features(df)
    X, y, ends = windows(feats, df["Close"], seq, horizon, halt=halts(df))
    ntr, v0    = holdout(len(X), horizon)
    stats      = moments(feats.to_numpy(dtype=float)[: ends[ntr - 1] + 1], y[:ntr])
    xs, ys     = zscore(X, stats), y / stats["ysd"]
    return {
        "feats": feats, "X": X, "y": y, "ends": ends, "ntr": ntr, "v0": v0,
        "cut": feats.index[ends[v0]], "stats": stats,
        "xt": xs[:ntr], "yt": ys[:ntr], "xv": xs[v0:], "yv": ys[v0:],
    }


# 여러 종목 일봉 → 공용 학습·검증 표본 (피처·윈도우는 samples()와 같은 함수, 종목은 코드 순)
# 날짜 컷 하나를 모든 종목에 씀: 학습 = 타깃 마지막 날 < 컷, 검증 = 기준일 ≥ 컷, 그 사이(기준일 < 컷 ≤ 타깃 끝) 윈도우는 버림(purge)
# cut이 없으면 전 종목 기준일 날짜의 뒤쪽 15%(최소 20일)부터 검증 — 종목이 하나면 samples()와 같은 분할
# 통계: stats = 학습 윈도우의 입력 행·타깃(전 종목 합쳐 한 번), full = 전체 윈도우(재학습·서빙용)
# 반환: cut, stats, full, xt·yt·xv·yv(표준화, float32), yraw(검증 원 타깃), xa·ya(전체, full 통계),
#       tags(구간별 code·base·tail), counts(구간별 윈도우 수·기준일 날짜 수), codes, skipped(사유)
def panel(frames: dict, cut=None, seq: int = SPEC["seq"], horizon: int = SPEC["horizon"]) -> dict:
    parts, skipped = [], []
    for code in sorted(frames):
        df = frames[code]
        try:
            feats      = features(df)
            X, y, ends = windows(feats, df["Close"], seq, horizon, halt=halts(df))
        except ValueError as e:
            skipped.append({"code": code, "reason": str(e)})
            continue
        if not len(X):
            skipped.append({"code": code, "reason": f"윈도우 없음 ({len(df)}일)"})
            continue
        parts.append({"code": code, "rows": feats.to_numpy(dtype=float), "X": X, "y": y, "ends": ends,
                      "base": feats.index[ends], "tail": feats.index[ends + horizon]})
    if not parts:
        raise ValueError(f"학습할 종목 없음 (건너뜀 {len(skipped)})")
    if cut is None:
        days = sorted(set().union(*[set(p["base"]) for p in parts]))
        nval = max(int(len(days) * SPEC["val"]), SPEC["valmin"])
        cut  = days[max(len(days) - nval, 0)]
    cut = pd.Timestamp(cut)
    for p in parts:
        p["train"] = np.asarray(p["tail"] < cut)
        p["val"]   = np.asarray(p["base"] >= cut)
    ntrain = sum(int(p["train"].sum()) for p in parts)
    nval   = sum(int(p["val"].sum()) for p in parts)
    if ntrain < 10:
        raise ValueError(f"학습 윈도우 부족: {ntrain}개 (컷 {cut.date()})")
    if nval == 0:
        raise ValueError(f"검증 윈도우 없음 (컷 {cut.date()})")
    stats = moments(np.concatenate([p["rows"][: p["ends"][p["train"]][-1] + 1] for p in parts if p["train"].any()]),
                    np.concatenate([p["y"][p["train"]] for p in parts]))
    full  = moments(np.concatenate([p["rows"][: p["ends"][-1] + 1] for p in parts]),
                    np.concatenate([p["y"] for p in parts]))

    # 구간 텐서 — 종목마다 표준화한 뒤 float32로 쌓음 (학습 데이터셋이 어차피 float32, 메모리 절반)
    def block(key: str | None, st: dict) -> tuple[np.ndarray, np.ndarray]:
        picks = [(p["X"][p[key]], p["y"][p[key]]) if key else (p["X"], p["y"]) for p in parts]
        return (np.concatenate([zscore(a, st).astype(np.float32) for a, _ in picks]),
                np.concatenate([(b / st["ysd"]).astype(np.float32) for _, b in picks]))

    # 구간 표 — 윈도우마다 종목·기준일·타깃 마지막 날
    def table(key: str | None) -> pd.DataFrame:
        rows = [pd.DataFrame({"code": p["code"], "base": p["base"][p[key]] if key else p["base"],
                              "tail": p["tail"][p[key]] if key else p["tail"]}) for p in parts]
        return pd.concat(rows, ignore_index=True)

    xt, yt = block("train", stats)
    xv, yv = block("val", stats)
    xa, ya = block(None, full)
    tags   = {"train": table("train"), "val": table("val"), "full": table(None)}
    return {
        "cut": cut, "stats": stats, "full": full,
        "xt": xt, "yt": yt, "xv": xv, "yv": yv, "yraw": np.concatenate([p["y"][p["val"]] for p in parts]),
        "xa": xa, "ya": ya, "tags": tags,
        "counts": {k: {"windows": len(t), "dates": int(t["base"].nunique())} for k, t in tags.items()},
        "codes": [p["code"] for p in parts], "skipped": skipped,
    }


# 시계열 데이터셋
class StockDataset(Dataset):
    def __init__(self, X: np.ndarray, y: np.ndarray):
        self.X = torch.tensor(X, dtype=torch.float32)
        self.y = torch.tensor(y, dtype=torch.float32)

    def __len__(self):
        return len(self.X)

    def __getitem__(self, idx):
        return self.X[idx], self.y[idx]


# 시퀀스 위치 인코딩
class PositionalEncoding(nn.Module):
    def __init__(self, d_model: int, max_len: int = 5000):
        super().__init__()
        pe       = torch.zeros(max_len, d_model)
        position = torch.arange(0, max_len, dtype=torch.float).unsqueeze(1)
        div_term = torch.exp(
            torch.arange(0, d_model, 2).float() * -(np.log(10000.0) / d_model)
        )
        pe[:, 0::2] = torch.sin(position * div_term)
        pe[:, 1::2] = torch.cos(position * div_term)
        pe = pe.unsqueeze(1)
        self.register_buffer("pe", pe)

    def forward(self, x):
        return x + self.pe[: x.size(0), :]


# Transformer 인코더 기반 수익률 예측 모델 — Pre-LN + √d_model 스케일링 + 마지막 시점·Attention 풀링 결합
class StockTransformer(nn.Module):
    def __init__(
        self,
        input_dim: int,
        output_dim: int,
        sequence_length: int,
        d_model: int = SPEC["d_model"],
        nhead: int = SPEC["nhead"],
        num_layers: int = SPEC["layers"],
        dim_feedforward: int = SPEC["ff"],
        dropout: float = SPEC["dropout"],
    ):
        super().__init__()
        self.scale               = math.sqrt(d_model)
        self.embedding           = nn.Linear(input_dim, d_model)
        self.positional_encoding = PositionalEncoding(d_model, max_len=sequence_length)
        # Pre-LN(norm_first=True) — 워밍업 없는 소표본 학습 안정화, dim_feedforward 명시
        encoder_layer            = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=nhead, dim_feedforward=dim_feedforward, dropout=dropout,
            batch_first=True, norm_first=True,
        )
        self.transformer_encoder = nn.TransformerEncoder(
            encoder_layer, num_layers=num_layers, enable_nested_tensor=False,
        )
        self.norm                = nn.LayerNorm(d_model)
        self.attn_pool           = nn.Linear(d_model, 1)
        self.fc                  = nn.Linear(d_model * 2, output_dim)

    def forward(self, x):
        x = self.embedding(x) * self.scale
        x = self.positional_encoding(x.permute(1, 0, 2)).permute(1, 0, 2)
        x = self.norm(self.transformer_encoder(x))
        w = torch.softmax(self.attn_pool(x), dim=1)
        pooled = (x * w).sum(dim=1)
        return self.fc(torch.cat([x[:, -1, :], pooled], dim=-1))


# 지평선 가중 Huber 손실 — 1일차(단기 방향)·5일차(스윙/Rank IC) 비중 강화
class HorizonHuber(nn.Module):
    def __init__(self, horizon: int):
        super().__init__()
        self.base = nn.HuberLoss(reduction="none")
        raw = _HORIZON_WEIGHTS if horizon == len(_HORIZON_WEIGHTS) else (1.0,) * horizon
        w = torch.tensor(raw, dtype=torch.float32)
        self.register_buffer("weights", w / w.mean())

    def forward(self, pred: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        return (self.base(pred, target) * self.weights).mean()


# 시드 고정 모델 생성 — 같은 시드면 같은 초기 가중치 (뒤따르는 셔플·드롭아웃도 이 시드에서 이어짐)
def network(seed: int, inputs: int, outputs: int, seq: int) -> StockTransformer:
    torch.manual_seed(seed)
    return StockTransformer(inputs, outputs, seq)


# 학습 1에폭 (셔플 배치 + gradient clipping)
def epoch(model: nn.Module, loader: DataLoader, optimizer, criterion,
          grad_clip: float = SPEC["grad_clip"]) -> None:
    model.train()
    for X_b, y_b in loader:
        optimizer.zero_grad()
        loss = criterion(model(X_b), y_b)
        loss.backward()
        if grad_clip > 0:
            torch.nn.utils.clip_grad_norm_(model.parameters(), grad_clip)
        optimizer.step()


# 검증 손실 — 샘플 수로 가중한 평균 (배치 평균의 평균이 아님, 마지막 배치가 작아도 같은 무게), 표본 없으면 inf
def valloss(model: nn.Module, loader: DataLoader, criterion) -> float:
    model.eval()
    total, count = 0.0, 0
    with torch.no_grad():
        for X_b, y_b in loader:
            total += criterion(model(X_b), y_b).item() * len(X_b)
            count += len(X_b)
    return total / count if count else float("inf")


# 옵티마이저 — AdamW (lr·weight_decay는 SPEC)
def adamw(model: nn.Module):
    return torch.optim.AdamW(model.parameters(), lr=SPEC["lr"], weight_decay=SPEC["decay"])


# 코사인 LR 스케줄러 — rounds 에폭(주기)에 걸쳐 lr → 0.1×lr로 완만히 감쇠
def cosine(optimizer, rounds: int):
    return torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(rounds, 1), eta_min=SPEC["lr"] * 0.1)


# 검증으로 에폭 수 고르기 — 검증 손실이 가장 낮은 에폭의 가중치와 그 에폭 수 (patience 동안 개선 없으면 중단)
# 검증 손실이 한 번도 유한하지 않으면(발산·NaN) ValueError
def trial(xt: np.ndarray, yt: np.ndarray, xv: np.ndarray, yv: np.ndarray, seed: int, epochs: int,
          seq: int) -> tuple[nn.Module, int]:
    model     = network(seed, xt.shape[-1], yt.shape[-1], seq)
    train     = DataLoader(StockDataset(xt, yt), batch_size=SPEC["batch"], shuffle=True)
    val       = DataLoader(StockDataset(xv, yv), batch_size=SPEC["batch"])
    opt       = adamw(model)
    sched     = cosine(opt, epochs)
    criterion = HorizonHuber(yt.shape[-1])
    best, state, chosen, stale = float("inf"), None, 0, 0
    for n in range(1, epochs + 1):
        epoch(model, train, opt, criterion)
        sched.step()
        loss = valloss(model, val, criterion)
        if math.isfinite(loss) and loss < best:
            best, chosen, stale = loss, n, 0
            state = {k: v.clone() for k, v in model.state_dict().items()}
            continue
        stale += 1
        if stale >= SPEC["patience"]:
            break
    if state is None:
        raise ValueError("검증 손실이 유한하지 않음 (학습 발산)")
    if chosen <= 1 and epochs > 1:
        logger.warning(f"조기 과적합 의심: 검증 최저 손실이 1에폭에서 발생 (max={epochs})")
    model.load_state_dict(state)
    model.eval()
    return model, chosen


# 전체 윈도우(학습+검증)로 같은 시드에서 rounds 에폭 다시 학습 (조기 종료 없음)
# total은 에폭 수를 고를 때 trial()에 준 최대 에폭 수 — 같은 코사인 주기의 앞 rounds 에폭을 그대로 밟음
# (주기를 rounds로 잡으면 같은 에폭 동안 학습률이 훨씬 빨리 떨어져, 검증으로 고른 에폭 수와 다른 학습이 됨)
# 생략할 수 없는 키워드 인자 — 빠뜨린 호출이 조용히 다른 주기로 학습하지 않게 함, rounds가 더 크면 주기 = rounds
def fullmodel(x: np.ndarray, y: np.ndarray, seed: int, rounds: int, seq: int, *, total: int) -> nn.Module:
    model     = network(seed, x.shape[-1], y.shape[-1], seq)
    loader    = DataLoader(StockDataset(x, y), batch_size=SPEC["batch"], shuffle=True)
    opt       = adamw(model)
    sched     = cosine(opt, max(total, rounds))
    criterion = HorizonHuber(y.shape[-1])
    for _ in range(rounds):
        epoch(model, loader, opt, criterion)
        sched.step()
    model.eval()
    return model


# 표준화 입력 → 누적 로그수익률 (모델 출력 × 타깃 표준편차)
def inference(model: nn.Module, xs: np.ndarray, ysd: np.ndarray) -> np.ndarray:
    model.eval()
    with torch.no_grad():
        out = model(torch.tensor(np.asarray(xs), dtype=torch.float32)).numpy().astype(float)
    return out * ysd


# 예측 입력 — 피처의 마지막 seq행 (종목별 core()·공용 projection()이 같이 씀), 모자라면 ValueError
def latest(feats: pd.DataFrame, seq: int = SPEC["seq"]) -> np.ndarray:
    rows = feats.to_numpy(dtype=float)
    if len(rows) < seq:
        raise ValueError(f"예측 입력 부족: 피처 {len(rows)}행 < {seq}행")
    return rows[-seq:]


# 검증 지표 — 5일 누적 단순 수익률(%) 기준 모델 MAE, 0% 예측 MAE, skill = 1 − mae/mae_zero(음수 가능, 0% MAE가 0이면 None)
def scorecard(pred, true) -> dict:
    pred, true = np.asarray(pred, dtype=float), np.asarray(true, dtype=float)
    mae  = float(np.mean(np.abs(pred - true)))
    zero = float(np.mean(np.abs(true)))
    return {
        "mae":      round(mae, 4),
        "mae_zero": round(zero, 4),
        "skill":    round(1 - mae / zero, 4) if zero > 0 else None,
        "n_val":    int(len(true)),
    }


# 공용 모델 읽기 — folder의 meta.json·weights.pt → {"model", "stats", "meta"}, 쓸 수 없으면 None (예외를 던지지 않음)
# None: 파일 없음, 메타 손상, 사양(version·spec)이 지금 코드와 다름, 가중치 해시가 메타와 다름, 가중치·통계 손상
# 가중치는 state_dict만 — torch.load(weights_only=True)라 텐서 아닌 피클 객체는 실행하지 않고 거부
def artifact(folder) -> dict | None:
    try:
        root = Path(folder)
        if not (root / META).is_file() or not (root / WEIGHTS).is_file():
            logger.info(f"공용 모델 없음: {root}")
            return None
        meta = json.loads((root / META).read_text(encoding="utf-8"))
        if meta.get("version") != VERSION or meta.get("spec") != PROFILE:
            logger.warning(f"공용 모델 사양 불일치 — 쓰지 않음: {meta.get('version')} ≠ {VERSION}")
            return None
        blob = (root / WEIGHTS).read_bytes()
        if hashlib.sha256(blob).hexdigest() != meta.get("weights_sha256"):
            logger.warning(f"공용 모델 가중치 해시가 메타와 다름 — 쓰지 않음: {root}")
            return None
        state = torch.load(io.BytesIO(blob), map_location="cpu", weights_only=True)
        model = StockTransformer(len(FEATURES), SPEC["horizon"], SPEC["seq"])
        model.load_state_dict(state)
        model.eval()
        stats = {k: np.asarray(meta["stats"][k], dtype=float) for k in ("mu", "sd", "ysd")}
        for k, n in (("mu", len(FEATURES)), ("sd", len(FEATURES)), ("ysd", SPEC["horizon"])):
            if stats[k].shape != (n,) or not np.isfinite(stats[k]).all():
                raise ValueError(f"표준화 통계 손상: {k} {stats[k].shape}")
        if (stats["sd"] <= 0).any() or (stats["ysd"] <= 0).any():
            raise ValueError("표준화 통계 손상: 표준편차 0 이하")
        return {"model": model, "stats": stats, "meta": meta}
    except Exception as e:
        # 크기 불일치 오류는 매개변수마다 한 줄이라 앞부분만
        logger.warning(f"공용 모델 읽기 실패 — 쓰지 않음 ({folder}): {repr(e)[:300]}")
        return None


# 기준일 다음 n개 개장일 (mkt() 기준 — 주말·휴장일 건너뜀)
def sessions(day: date, n: int) -> list[date]:
    out = []
    for _ in range(n):
        day = nextday(day)
        out.append(day)
    return out


# 누적 로그수익률 → 예측 항목 {date, close, change_pct} (close = round(기준가 × exp(r)), change_pct = 그 close의 기준가 대비 %)
def curve(base: int, day: date, rets) -> list[dict]:
    if base <= 0:
        raise ValueError(f"기준가가 0 이하: {base}")
    out = []
    for d, r in zip(sessions(day, len(rets)), rets):
        close = int(round(base * math.exp(float(r))))
        out.append({"date": d.isoformat(), "close": close, "change_pct": round((close - base) / base * 100, 2)})
    return out


# 공용 모델 추론 — 확정 일봉 → core()와 같은 형식 + source·validated·spec (학습 없음, 같은 입력이면 같은 출력)
# 최근 _MIN_INFER_ROWS(WARM+seq=40)행만 피처 계산에 써서 과거 결손·신규 상장주도 안전하게 추론
def projection(stock_df: pd.DataFrame, bundle: dict, label: str = "") -> dict:
    if len(stock_df) < _MIN_INFER_ROWS:
        raise ValueError(f"예측 데이터 부족: {label} ({len(stock_df)}일 < {_MIN_INFER_ROWS}일)")
    tail  = stock_df.sort_index()
    tail  = tail[~tail.index.duplicated(keep="last")]
    if len(tail) < _MIN_INFER_ROWS:
        raise ValueError(f"예측 데이터 부족: {label} ({len(tail)}일 < {_MIN_INFER_ROWS}일)")
    tail  = tail.iloc[-_MIN_INFER_ROWS:]
    stats = bundle["stats"]
    meta  = bundle.get("meta") or {}
    x     = zscore(latest(features(tail), SPEC["seq"]), stats)
    rets  = inference(bundle["model"], x[None], stats["ysd"])[0]
    if not np.isfinite(rets).all():
        raise ValueError(f"예측값이 유한하지 않음: {label}")
    base = int(round(float(tail["Close"].iloc[-1])))
    day  = pd.Timestamp(tail.index[-1]).date()
    return {
        "predictions": curve(base, day, rets),
        "metrics":     dict(meta.get("metrics") or {}),
        "base_close":  base,
        "base_date":   day.isoformat(),
        "source":      "pooled",
        "validated":   meta.get("validated") is True,
        "spec":        meta.get("version"),
    }


# Transformer 기반 주가 예측 엔진
class Predictor:

    # 캐시/쓰레드풀 초기화 (torch 스레드 제한은 main.py 서버 기동 시 적용 — 오프라인 CLI는 멀티코어 유지)
    def __init__(self):
        self._cache          = TTLCache()
        # 종목별 학습은 한 번에 1건 — 동시 학습이면 전역 시드를 걸어도 결과가 갈림
        self._executor       = ThreadPoolExecutor(max_workers=1)
        # 공용 모델 추론·외부 일봉 I/O는 별도 풀로 분리해 학습과 Head-of-Line 경합 방지
        self._infer_executor = ThreadPoolExecutor(max_workers=4)
        self._FAIL_TTL       = 600   # 백그라운드 학습 실패 후 재시도 차단 10분
        self._inflight: dict[str, asyncio.Task] = {}
        # 백그라운드 학습 태스크 참조 (GC 방지)
        self._bg: set[asyncio.Task] = set()
        # 공용 모델 (bundle()이 처음 부를 때 한 번 읽음, 없음도 기억)
        self._pool: dict | None = None
        self._probed = False
        self._lock = threading.Lock()

    # 공용 모델 — 처음 필요할 때 settings.pooled_dir에서 한 번 읽고 결과(없음 포함)를 기억, 읽기 실패도 None
    # 가중치를 올리거나 바꾼 뒤에는 재시작해야 반영 (운영 반영 순서: 올리기 → 재시작 → /api/predict의 source 확인)
    def bundle(self) -> dict | None:
        with self._lock:
            if not self._probed:
                self._pool   = artifact(settings.pooled_dir)
                self._probed = True
                if self._pool is not None:
                    meta = self._pool["meta"]
                    logger.info(f"공용 모델 사용: {meta.get('version')} · 컷 {meta.get('train_end')} · "
                                f"종목 {meta.get('count')} · validated={meta.get('validated') is True}")
            return self._pool

    # 캐시 키 — 모델 출처·사양 버전·가중치 해시·검증 상태를 포함해 모델 교체·승인 변경 시 옛 캐시와 즉시 격리
    def cachekey(self, symbol: str) -> str:
        symbol = symbol.zfill(6)
        pool = self.bundle()
        if pool is not None:
            meta = pool.get("meta") or {}
            ver = meta.get("version") or VERSION
            sha = str(meta.get("weights_sha256") or "")[:8]
            val = 1 if meta.get("validated") is True else 0
            return f"{_KEY}pooled:{ver}:{sha}:{val}:{symbol}"
        return f"{_KEY}per:{VERSION}:{symbol}"

    # 1년치 주가 데이터 수집 (FDR 우선, YFinance 폴백)
    # FDR은 별도 데몬 스레드에서 wait초(기본 _FDR_WAIT)까지만 기다림 — 넘기면 조회를 버리고 예측 실패 (yfinance로 넘어가지 않음, 학습 스레드를 묶지 않음)
    def raw(self, symbol: str, wait: float | None = None) -> pd.DataFrame:
        symbol     = symbol.zfill(6)
        wait       = _FDR_WAIT if wait is None else wait
        now        = datetime.now(KST)
        end_date   = now.strftime("%Y-%m-%d")
        start_date = (now - timedelta(days=365)).strftime("%Y-%m-%d")
        # FDR 시도
        try:
            import FinanceDataReader as fdr
            data = timebox(lambda: fdr.DataReader(symbol, start_date, end_date), wait, name=f"fdr-{symbol}")
            if data is not None and not data.empty:
                data = data.sort_index()
                data = data[~data.index.duplicated(keep="last")]
                data = self.settled(data, symbol)
                logger.info(f"FDR 데이터 수집 성공: {symbol} ({len(data)}일)")
                return data
        except Overtime as e:
            logger.warning(f"FDR 응답 없음 {symbol}: {e} — 조회를 버리고 예측 실패")
            raise ValueError(f"데이터 수집 실패: {symbol} (FDR {wait:g}초 응답 없음)") from e
        except Exception as e:
            logger.warning(f"FDR 실패 {symbol}: {e}")
        # YFinance 폴백 — end 파라미터가 exclusive이므로 +1일 전달, 인덱스는 tz-naive로 정규화
        try:
            import yfinance as yf
            yf_end = (now + timedelta(days=1)).strftime("%Y-%m-%d")
            for suffix in [".KS", ".KQ"]:
                ticker = f"{symbol}{suffix}"
                stock  = yf.Ticker(ticker)
                data   = stock.history(start=start_date, end=yf_end, timeout=10)
                if not data.empty:
                    if getattr(data.index, "tz", None) is not None:
                        data = data.copy()
                        data.index = data.index.tz_localize(None)
                    data = data.sort_index()
                    data = data[~data.index.duplicated(keep="last")]
                    data = self.settled(data, ticker)
                    logger.info(f"YF 데이터 수집 성공: {ticker} ({len(data)}일)")
                    return data
        except Exception as e:
            logger.warning(f"YFinance 실패 {symbol}: {e}")
        raise ValueError(f"데이터 수집 실패: {symbol}")

    # 장 마감(15:30 KST) 전이면 형성 중인 당일봉을 제거 (네이버/야후 일봉은 장중 미완성 봉 포함)
    def settled(self, df: pd.DataFrame, symbol: str) -> pd.DataFrame:
        if df.empty:
            return df
        now = datetime.now(KST)
        if not mkt(now.date()):
            return df
        if now.time() >= CLOSE:
            return df
        if df.index[-1].date() == now.date():
            logger.info(f"당일 미완성봉 제외: {symbol}")
            return df.iloc[:-1]
        return df

    # 5일 예측 — 확정 일봉 수집(raw) 뒤, 공용 모델이 있으면 추론만(projection, 학습 없음), 없으면 종목별 즉석 학습(core, 화면 표시용)
    # 반환 형식은 두 경로가 같음 (source "pooled"/"per_symbol" · validated · spec), 매매 점수에 닿을지는 strategy의 문이 정함
    def training(
        self,
        symbol: str,
        forecast_days: int = SPEC["horizon"],
        epochs: int = SPEC["epochs"],
        sequence_length: int = SPEC["seq"],
    ) -> dict:
        start_t  = time.time()
        stock_df = self.raw(symbol)
        pool     = self.bundle()
        if pool is not None:
            out = projection(stock_df, pool, symbol)
            logger.info(f"[{symbol}] 공용 모델 예측: {time.time() - start_t:.1f}초 · {out['spec']} · validated={out['validated']}")
            return out
        return self.core(stock_df, seed=codeseed(symbol), forecast_days=forecast_days, epochs=epochs,
                         sequence_length=sequence_length, label=symbol, start_t=start_t)

    # 확정 일봉 DataFrame → 누적 로그수익률 학습 및 5개 개장일 예측 (네트워크·현재 시각 미사용, 같은 df·seed면 같은 결과)
    # 순서: 피처·윈도우 → 시간순 분할(purge) → 학습 구간 통계로 표준화 → 검증으로 에폭 선택·지표 → 전체 윈도우로 재학습 → 예측
    def core(
        self,
        stock_df: pd.DataFrame,
        seed: int = 0,
        *,
        forecast_days: int = SPEC["horizon"],
        epochs: int = SPEC["epochs"],
        sequence_length: int = SPEC["seq"],
        label: str = "",
        start_t: float | None = None,
    ) -> dict:
        symbol  = label
        start_t = time.time() if start_t is None else start_t
        # 확정 일봉이 짧으면 학습하지 않음 (상장 직후·데이터 결손) — API 404, Direction 0점
        if len(stock_df) < _MIN_ROWS:
            raise ValueError(f"학습 데이터 부족: {symbol} ({len(stock_df)}일 < {_MIN_ROWS}일)")
        # 피처 NaN·inf, 0 이하 종가도 여기서 ValueError (조용히 0으로 바꾸지 않음)
        s = samples(stock_df, sequence_length, forecast_days)

        # 에폭 선택 (학습 윈도우로 학습, 검증 윈도우 손실로 고름) — 같은 입력이면 같은 예측, 시드는 training()의 codeseed
        model, chosen = trial(s["xt"], s["yt"], s["xv"], s["yv"], seed, epochs, sequence_length)
        # 검증 지표 — 재학습 전 모델, 5일 누적 단순 수익률(%) 기준
        guess   = inference(model, s["xv"], s["stats"]["ysd"])[:, -1]
        truth   = s["y"][s["v0"]:, -1]
        metrics = scorecard(np.expm1(guess) * 100, np.expm1(truth) * 100)

        # 재학습 — 전체 윈도우(학습+검증), 통계도 전체 윈도우의 입력 행·타깃으로 다시 계산, 같은 시드·고른 에폭 수·같은 코사인 주기
        rows  = s["feats"].to_numpy(dtype=float)
        full  = moments(rows[: s["ends"][-1] + 1], s["y"])
        final = fullmodel(zscore(s["X"], full), s["y"] / full["ysd"], seed, chosen, sequence_length, total=epochs)
        rets  = inference(final, zscore(latest(s["feats"], sequence_length), full)[None], full["ysd"])[0]
        if not np.isfinite(rets).all():
            raise ValueError(f"예측값이 유한하지 않음: {symbol}")

        # 예측 기준 — 학습에 쓴 확정 일봉의 마지막 종가(파이썬 int, JSON 직렬화 안전)와 날짜, 날짜는 다음 개장일부터
        ordered = stock_df.sort_index()
        base = int(round(float(ordered["Close"].iloc[-1])))
        day  = pd.Timestamp(ordered.index[-1]).date()

        elapsed = time.time() - start_t
        logger.info(f"[{symbol}] 예측 완료: {elapsed:.1f}초, 에폭 {chosen}, "
                    f"검증 MAE={metrics['mae']:.4f}%p (0% 예측 {metrics['mae_zero']:.4f}%p, skill={metrics['skill']})")

        # 종목별 모델은 검증 대상이 아님 — validated 항상 False (Direction 0점), spec은 지금 코드의 사양 버전
        return {
            "predictions": curve(base, day, rets),
            "metrics":     metrics,
            "base_close":  base,
            "base_date":   day.isoformat(),
            "source":      "per_symbol",
            "validated":   False,
            "spec":        VERSION,
        }

    # 캐시된 예측 조회 (없으면 None)
    def cached(self, symbol: str) -> dict | None:
        return self._cache.lookup(self.cachekey(symbol))

    # 비동기 예측 진입점 (캐시 + 동일 종목 동시 요청은 학습 1회로 병합)
    async def forecast(self, symbol: str) -> dict:
        symbol = symbol.zfill(6)
        key = self.cachekey(symbol)
        cached = self._cache.lookup(key)
        if cached is not None:
            logger.info(f"캐시 사용: {symbol}")
            return cached

        task = self._inflight.get(symbol)
        if task is None:
            # 공용 모델 추론은 병렬 I/O·추론 풀, 즉석 학습은 시드 격리 1스레드 풀
            pool_exec = self._infer_executor if self.bundle() is not None else self._executor

            async def slot() -> dict:
                loop   = asyncio.get_running_loop()
                result = await loop.run_in_executor(pool_exec, self.training, symbol)
                # 다음 확정 일봉이 나올 때까지 캐시 (settled()와 같은 KST 시계)
                self._cache.memo(key, result, predttl(result.get("base_date"), datetime.now(KST)))
                return result

            # 완료 시 in-flight 해제 + 예외 회수 (대기자가 모두 취소된 뒤 실패해도 "never retrieved" 경고 없음)
            def landed(done: asyncio.Task) -> None:
                self._inflight.pop(symbol, None)
                if not done.cancelled():
                    done.exception()

            task = asyncio.create_task(slot())
            self._inflight[symbol] = task
            task.add_done_callback(landed)
        # 대기자 하나가 취소돼도 학습과 나머지 대기자는 유지
        return await asyncio.shield(task)

    # 백그라운드 학습 시작 — 호출자는 기다리지 않음 (학습 중·최근 실패 종목은 건너뜀, 예외를 던지지 않음)
    def warmup(self, symbol: str) -> None:
        try:
            symbol = symbol.zfill(6)
            name = f"warm:{symbol}"
            if symbol in self._inflight or any(t.get_name() == name for t in self._bg):
                return
            if self._cache.lookup(f"predfail:{symbol}"):
                return

            # 끝나면 참조 해제, 실패는 경고 로그 + 재시도 차단
            def closed(task: asyncio.Task) -> None:
                self._bg.discard(task)
                if task.cancelled():
                    return
                err = task.exception()
                if err is not None:
                    logger.warning(f"[{symbol}] 백그라운드 예측 실패: {err!r}")
                    self._cache.memo(f"predfail:{symbol}", True, self._FAIL_TTL)

            task = asyncio.create_task(self.forecast(symbol), name=name)
            self._bg.add(task)
            task.add_done_callback(closed)
        except Exception as e:
            logger.warning(f"[{symbol}] 백그라운드 예측 시작 실패: {e!r}")


# 지연 싱글턴 프록시 — 오프라인 CLI가 순수 함수(panel·trial 등)만 임포트할 때 Redis 연결·스레드풀 생성을 막음
class LazyPredictor:
    def __init__(self) -> None:
        object.__setattr__(self, "_inst", None)
        object.__setattr__(self, "_lock", threading.Lock())

    def real(self) -> Predictor:
        inst = object.__getattribute__(self, "_inst")
        if inst is None:
            with object.__getattribute__(self, "_lock"):
                inst = object.__getattribute__(self, "_inst")
                if inst is None:
                    inst = Predictor()
                    object.__setattr__(self, "_inst", inst)
        return inst

    def __getattr__(self, name: str):
        return getattr(self.real(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self.real(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self.real(), name)


# 모듈 레벨 지연 인스턴스
predictor = LazyPredictor()


# 하위 호환 비동기 진입점
async def forecast(symbol: str) -> dict:
    return await predictor.forecast(symbol)
