# 매매/봇/워치리스트 API 라우터
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from api.auth import guard
from api.limiter import limiter
from schema import OrderRequest
from service.trading.bot import bot
from service.kis import kis
from service.trading.records import order_log, trade_log
from service.trading.watchlist import current as watchcodes, record as watchrec

router = APIRouter(prefix="/api/trading")

class WatchlistBody(BaseModel):
    codes: list[str]

# 워치리스트 조회
@router.get("/watchlist")
async def watchlist(_key: str = Depends(guard)):
    return {"codes": watchcodes()}

# 워치리스트 수정
@router.put("/watchlist")
async def watchput(body: WatchlistBody, _key: str = Depends(guard)):
    codes: list[str] = []
    seen: set[str] = set()
    for raw in body.codes:
        text = raw.strip()
        if not text:
            continue
        code = text.zfill(6) if text.isdigit() else text
        if len(code) != 6 or not code.isdigit():
            raise HTTPException(422, "종목코드는 6자리 숫자여야 합니다")
        if code in seen:
            continue
        seen.add(code)
        codes.append(code)
        if len(codes) > 100:
            raise HTTPException(422, "워치리스트는 최대 100개까지 가능합니다")
    watchrec(codes)
    return {"codes": codes, "count": len(codes)}

# 보유 종목 + 평가금액 + 예수금 조회
@router.get("/portfolio")
async def portfolio(_key: str = Depends(guard)):
    try:
        items, evaluation = await kis.holdings()
        return {
            "items":             list(items.values()),
            "total_eval":        int(evaluation.get("tot_evlu_amt", "0")),
            "total_profit_loss": int(evaluation.get("evlu_pfls_smtl_amt", "0")),
            "cash_balance":      await kis.cash(),
        }
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 주문 가능 예수금 조회
@router.get("/balance")
async def balance(_key: str = Depends(guard)):
    try:
        return {"cash": await kis.cash()}
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 자동매매 봇 시작
@router.post("/bot/start")
@limiter.limit("3/minute")
async def boot(request: Request, _key: str = Depends(guard)):
    if bot.running:
        raise HTTPException(409, "Bot is already running")
    await bot.boot()
    return {"status": "started"}

# 자동매매 봇 중지
@router.post("/bot/stop")
@limiter.limit("3/minute")
async def shutdown(request: Request, _key: str = Depends(guard)):
    if not bot.running:
        raise HTTPException(409, "Bot is not running")
    await bot.shutdown()
    return {"status": "stopped"}

# 봇 실행 상태 + 보유 종목 + 오늘 거래 내역
@router.get("/bot/status")
async def status(_key: str = Depends(guard)):
    return bot.status()

# 시장가 매수 주문
@router.post("/buy")
@limiter.limit("5/minute")
async def purchase(request: Request, order: OrderRequest, _key: str = Depends(guard)):
    try:
        return await kis.purchase(order.code, order.qty)
    except Exception:
        # 응답 시간 초과·5xx는 접수됐을 수 있음 — '실패'로 알리면 같은 주문을 또 넣음
        raise HTTPException(502, "주문 결과를 확인하지 못했습니다 — 잔고·체결 내역을 확인한 뒤 다시 주문하세요")

# 시장가 매도 주문
@router.post("/sell")
@limiter.limit("5/minute")
async def sale(request: Request, order: OrderRequest, _key: str = Depends(guard)):
    try:
        return await kis.sale(order.code, order.qty)
    except Exception:
        # 응답 시간 초과·5xx는 접수됐을 수 있음 — '실패'로 알리면 같은 주문을 또 넣음
        raise HTTPException(502, "주문 결과를 확인하지 못했습니다 — 잔고·체결 내역을 확인한 뒤 다시 주문하세요")

# 섹터별 포트폴리오 히트맵 데이터
@router.get("/portfolio/heatmap")
async def heatmap(_key: str = Depends(guard)):
    from service.market.sector import label
    try:
        items, _ = await kis.holdings()
        item_list = list(items.values())
        total_eval = sum(i["eval_amount"] for i in item_list) or 1

        sectors: dict[str, dict] = {}
        for item in item_list:
            sector = label(item["code"])
            if sector not in sectors:
                sectors[sector] = {"eval_amount": 0, "profit_loss": 0, "stocks": []}
            s = sectors[sector]
            s["eval_amount"] += item["eval_amount"]
            s["profit_loss"] += item["profit_loss"]
            s["stocks"].append({
                "code": item["code"],
                "name": item["name"],
                "profit_loss_pct": item["profit_loss_percent"],
            })

        result = []
        for name, s in sectors.items():
            weight = round(s["eval_amount"] / total_eval * 100, 1)
            avg_ret = round(
                sum(st["profit_loss_pct"] for st in s["stocks"]) / len(s["stocks"]), 2
            )
            result.append({
                "sector":      name,
                "weight_pct":  weight,
                "avg_return":  avg_ret,
                "eval_amount": s["eval_amount"],
                "profit_loss": s["profit_loss"],
                "stocks":      s["stocks"],
            })
        result.sort(key=lambda x: x["weight_pct"], reverse=True)
        return result
    except Exception:
        raise HTTPException(502, "서비스 일시 오류")

# 거래 내역 조회 (날짜별, 기본=오늘)
@router.get("/history")
async def history(date: str | None = None, _key: str = Depends(guard)):
    return {"date": date or "today", "trades": trade_log.rows(date)}

# 주문 감사 로그 조회
@router.get("/orders")
async def orders(date: str | None = None, _key: str = Depends(guard)):
    return {"date": date or "today", "orders": order_log.rows(date)}
