# 종목 데이터 및 AI 추천 API 라우터
import asyncio
import time
import logging
from fastapi import APIRouter, HTTPException
from service.kis import kis
from service.trading.strategy import poolgate, predgate, verdict
from service.ai.predict import forecast, predictor
from service.market.stock_universe import ALL_STOCKS, CODES, NAMES, search

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/stocks")

# AI 추천 캐시
_STAGE1_TTL = 120
_STAGE2_TTL = 600
_ENHANCE_LIMIT = 10
_stage1_cache: tuple[float, dict] | None = None
_stage2_cache: tuple[float, list[dict]] | None = None
_generation = 0
# 1단계
_stage1_job: asyncio.Task | None = None
# 2단계
_stage2_job: asyncio.Task | None = None
# 2단계를 시작한 마지막 세대 — 세대마다 한 번만 시작 (통째로 실패한 세대를 재조회마다 다시 돌리지 않음)
_stage2_gen = 0

# ETF 제외 개별 종목 (추천 스캔 대상)
_SCAN_CODES = [
    code for code, name in NAMES.items()
    if not any(tag in name for tag in ["KODEX", "TIGER", "ETF"])
]

# 만료 전 캐시만 반환
def live(entry):
    if entry is None:
        return None
    expires_at, value = entry
    if time.time() < expires_at:
        return value
    return None

# 만료 여부와 관계없이 마지막 값을 반환
def cacheview(entry):
    if entry is None:
        return None
    return entry[1]

# 예측 결과를 추천 요약으로 변환 — 등락률은 예측 기준가(확정 일봉 마지막 종가) 대비, 출처·검증·점수 반영 여부 포함
def brief(current_price: int, pred: dict | None, *, applied: bool = False) -> dict | None:
    if not pred:
        return None
    preds = pred.get("predictions", [])
    base = pred.get("base_close")
    # 기준가 없는 옛 형식은 현재가로 비교하지 않음 (Scorer.pred와 같은 규칙)
    if not preds or not base:
        return None
    predicted_5d = preds[-1]["close"]
    change_pct = round((predicted_5d - base) / base * 100, 2)
    return {
        "current_price": current_price,
        "predicted_5d": predicted_5d,
        "change_pct": change_pct,
        "trend": "상승" if change_pct > 1 else ("하락" if change_pct < -1 else "보합"),
        "base_close": base,
        "base_date": pred.get("base_date"),
        "source": pred.get("source", "per_symbol"),
        "validated": pred.get("validated") is True,
        "applied": bool(applied),
    }

# 추천 응답 형식 통일 — loading·refreshing은 프런트(recommend.ts)가 읽는 이름 (refreshing이면 5초 뒤 재조회)
def pack(items: list[dict], *, stage: str, enhancing: bool) -> dict:
    return {
        "items": items,
        "stage": stage,
        "enhancing": enhancing,
        "loading": False,
        "refreshing": enhancing,
    }

# 진행 중 작업 여부 확인
def busy(job: asyncio.Task | None) -> bool:
    return job is not None and not job.done()

# 전체 상장사 목록
@router.get("")
async def stocks():
    source = ALL_STOCKS if ALL_STOCKS else {c: {"name": n, "market": "KOSPI"} for c, n in NAMES.items()}
    return [
        {"code": code, "name": info["name"], "market": info.get("market", "")}
        for code, info in source.items()
        if not any(tag in info["name"] for tag in ["KODEX", "TIGER", "ETF", "KBSTAR", "HANARO", "SOL ", "ARIRANG"])
    ]

# 주요 시장 지수 조회
@router.get("/index/all")
async def indices():
    try:
        return await kis.indices()
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 종목 검색
@router.get("/search")
async def hits(q: str):
    return search(q)

# 종목명/코드 검색 후 현재가 조회
@router.get("/search/{query}/price")
async def lookup(query: str):
    code = query
    if not query.isdigit():
        code = CODES.get(query, "")
        if not code:
            results = search(query)
            if results:
                code = results[0]["code"]
            else:
                raise HTTPException(404, "종목을 찾을 수 없습니다")
    try:
        return await kis.price(code)
    except Exception:
        raise HTTPException(502, "종목 정보를 조회할 수 없습니다")

# 1단계 추천 후보를 계산
async def screen() -> dict:
    global _stage1_cache, _stage2_cache, _generation, _stage1_job
    task = asyncio.current_task()
    try:
        sem = asyncio.Semaphore(10)

        # 1단계 스크리닝 작업
        async def slot(code: str):
            async with sem:
                try:
                    # 점수는 예측 없이 (검증 전 Direction 0점) — 캐시 예측은 배지 표시 전용
                    cached_pred = predictor.cached(code)
                    result = await verdict(code, prediction=None, fast=True)
                    return {
                        "code":       code,
                        "name":       NAMES.get(code, code),
                        "signal":     result["signal"],
                        "score":      result["score"],
                        "price":      result["price"],
                        "summary":    result["summary"],
                        "factors":    result["factors"],
                        "prediction": brief(result["price"], cached_pred),
                    }
                except Exception as e:
                    logger.debug(f"Recommend eval skip {code}: {e}")
                    return None

        results = await asyncio.gather(*[slot(code) for code in _SCAN_CODES])

        valid = [r for r in results if r is not None and r["score"] != 0]
        valid.sort(key=lambda x: x["score"], reverse=True)
        top10 = valid[:10]

        _generation += 1
        _stage2_cache = None
        block = {
            "generation": _generation,
            "items": top10,
            "candidates": [dict(item) for item in valid[:_ENHANCE_LIMIT]],
        }
        _stage1_cache = (time.time() + _STAGE1_TTL, block)
        return block
    finally:
        if _stage1_job is task:
            _stage1_job = None

# 2단계 백그라운드 — 전체 평가로 캐시 갱신 (예측을 새로 받는 건 use_prediction + 공용 모델 문 열림일 때만)
async def stage2(candidates: list[dict], generation: int) -> None:
    global _stage2_cache, _stage2_job
    task = asyncio.current_task()
    try:
        pred_sem = asyncio.Semaphore(3)
        # 매매에 쓸 수 있는 공용 모델이 읽혀 있을 때(poolgate 열림 — 플래그 포함)만 forecast — 봇 진입·프리워밍과 같은 문
        # 닫혔으면 forecast가 돌릴 종목별 즉석 학습은 문에서 늘 닫혀 점수에 못 씀 → 플래그 꺼짐과 같은 길, 확인 예외도 닫힘(경고)
        try:
            ready = not poolgate()
        except Exception as e:
            ready = False
            logger.warning(f"Pool model check failed: {e}")

        # 2단계 예측 작업
        async def slot(item: dict) -> dict:
            async with pred_sem:
                code = item["code"]
                try:
                    if ready:
                        pred  = await forecast(code)
                        result = await verdict(code, prediction=pred, fast=False)
                        # 반영 = 문이 열렸고(predgate "") 평가에 Direction 팩터가 실제로 들어감 — 평가 실패(팩터 빈 목록)는 반영 아님
                        # 문이 열렸는데 답이 중립(0점)인 경우는 반영으로 둠 — 점수는 팩터 목록에 그대로 나가고 화면이 같이 보여 줌
                        applied = (
                            pred is not None
                            and not predgate(pred)
                            and any(f.get("name") == "Direction" for f in result["factors"])
                        )
                    else:
                        # 플래그 꺼짐·공용 모델 문 닫힘 — 학습 없이 보강, 캐시 예측은 배지 표시 전용
                        pred  = predictor.cached(code)
                        result = await verdict(code, prediction=None, fast=False)
                        applied = False
                    item["prediction"] = brief(result["price"], pred, applied=applied)
                    item["score"]   = result["score"]
                    item["signal"]  = result["signal"]
                    item["summary"] = result["summary"]
                    item["factors"] = result["factors"]
                    item["price"]   = result["price"]
                except Exception as e:
                    logger.warning(f"Prediction failed for {code}: {e}")
                    item["prediction"] = None
                return item

        enhanced = await asyncio.gather(*[slot(c) for c in candidates])
        enhanced.sort(key=lambda x: x["score"], reverse=True)
        top10 = list(enhanced)[:10]
        if generation == _generation:
            _stage2_cache = (time.time() + _STAGE2_TTL, top10)
        logger.info(f"Recommend enhanced with predictions ({len(top10)} stocks)")
    except Exception as e:
        logger.error(f"Enhance background failed: {e}")
    finally:
        if _stage2_job is task:
            _stage2_job = None

# AI 멀티팩터 + 트랜스포머 2단계 추천
@router.get("/recommend")
async def recommend():
    global _stage1_job, _stage2_job, _stage2_gen

    enhanced = live(_stage2_cache)
    if enhanced is not None:
        return pack(enhanced, stage="enhanced", enhancing=False)

    stage1 = live(_stage1_cache)
    # 갱신 중이면 마지막 1단계 결과를 계속 유지
    if stage1 is None and (busy(_stage1_job) or busy(_stage2_job)):
        stage1 = cacheview(_stage1_cache)
    if stage1 is not None:
        should_enhance = (
            bool(stage1["candidates"])
            and not busy(_stage2_job)
            and stage1["generation"] != _stage2_gen
        )
        if should_enhance:
            _stage2_gen = stage1["generation"]
            _stage2_job = asyncio.create_task(stage2(
                [dict(item) for item in stage1["candidates"]],
                stage1["generation"],
            ))
        return pack(
            stage1["items"],
            stage="screened",
            enhancing=busy(_stage2_job) or should_enhance,
        )

    if not busy(_stage1_job):
        _stage1_job = asyncio.create_task(screen())
    stage1 = await _stage1_job

    # 2단계: 백그라운드로 Transformer 예측 보강 (상위 일부)
    candidates = [dict(item) for item in stage1["candidates"]]
    if candidates and not busy(_stage2_job) and stage1["generation"] != _stage2_gen:
        _stage2_gen = stage1["generation"]
        _stage2_job = asyncio.create_task(stage2(candidates, stage1["generation"]))

    return pack(stage1["items"], stage="screened", enhancing=busy(_stage2_job))

# 업종별 등락 흐름
@router.get("/sector/flow")
async def sectorflow():
    from service.market.sector import label
    try:
        codes = list(NAMES.keys())[:80]
        sem = asyncio.Semaphore(15)

        async def quoterow(code: str):
            async with sem:
                try:
                    p = await kis.price(code)
                    return {"code": code, "name": NAMES.get(code, code), "sector": label(code), "change_pct": p.get("change_percent", 0), "price": p.get("price", 0)}
                except Exception:
                    return None

        results = await asyncio.gather(*[quoterow(c) for c in codes])
        valid = [r for r in results if r]

        sectors: dict[str, dict] = {}
        for item in valid:
            s = item["sector"]
            if s not in sectors:
                sectors[s] = {"sector": s, "stocks": [], "total_change": 0, "count": 0}
            sectors[s]["stocks"].append({"name": item["name"], "change_pct": item["change_pct"]})
            sectors[s]["total_change"] += item["change_pct"]
            sectors[s]["count"] += 1

        result = []
        for s in sectors.values():
            avg = round(s["total_change"] / s["count"], 2) if s["count"] else 0
            s["stocks"].sort(key=lambda x: x["change_pct"], reverse=True)
            result.append({"sector": s["sector"], "avg_change_pct": avg, "stock_count": s["count"], "top_stocks": s["stocks"][:3], "bottom_stocks": s["stocks"][-2:]})
        result.sort(key=lambda x: x["avg_change_pct"], reverse=True)
        return result
    except Exception:
        raise HTTPException(502, "업종 흐름 조회 실패")

# 5호가 호가창 조회
@router.get("/{code}/orderbook")
async def orderbook(code: str):
    try:
        return await kis.orderbook(code)
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 단일 종목 현재가 조회
@router.get("/{code}/price")
async def price(code: str):
    try:
        return await kis.price(code)
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 일봉 캔들 조회 (기본 60일)
@router.get("/{code}/daily")
async def daily(code: str, count: int = 60):
    try:
        return await kis.daily(code, count)
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 변동성 분석 (ATR, BB 폭, 일중 변동폭)
@router.get("/{code}/volatility")
async def volatility(code: str):
    from service.market.indicators import volatility, rsi, bollinger
    try:
        candles = await kis.daily(code, 60)
        vol = volatility(candles)
        vol["rsi"] = rsi(candles)
        bb = bollinger(candles)
        if bb:
            price = bb["current_price"]
            bb_pos = round((price - bb["lower"]) / (bb["upper"] - bb["lower"]) * 100, 1) if bb["upper"] != bb["lower"] else 50
            vol["bb_position"] = bb_pos
            vol["bb"] = bb
        return vol
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")
