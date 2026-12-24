# KIS 잔고 조회 및 시장가 주문 모듈
import json
import logging
import time
import datetime

import httpx
from config import settings
from collections.abc import Callable

from service.kis.auth import Auth
from service.kis.policy import Policy
from service.infra.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

# 실전/모의 TR ID — settings.mock에 따라 분기 (모의투자는 V 접두 코드)
_TR_REAL = {"holdings": "TTTC8434R", "cash": "TTTC8908R", "buy": "TTTC0802U", "sell": "TTTC0801U"}
_TR_MOCK = {"holdings": "VTTC8434R", "cash": "VTTC8908R", "buy": "VTTC0802U", "sell": "VTTC0801U"}


# 현재 모드에 맞는 TR ID 반환
def trid(key: str) -> str:
    return (_TR_MOCK if settings.mock else _TR_REAL)[key]

# 잔고와 주문을 담당
class Trade:
    TTL_HOLDINGS = 10
    TTL_CASH = 10

    # 인증/캐시/정책/감사로그 의존성 주입
    def __init__(self, auth: Auth, cache: TTLCache, policy: Policy, audit: Callable[[dict], None] | None = None) -> None:
        self.auth = auth
        self.cache = cache
        self.policy = policy
        self._audit = audit

    # 감사 로그 기록 — 실패해도 주문 결과를 바꾸지 않음 (접수된 주문이 예외로 바뀌면 호출부가 미주문으로 보고 다시 주문)
    def log(self, entry: dict) -> None:
        if not self._audit:
            return
        try:
            self._audit(entry)
        except Exception as e:
            logger.error("Order audit log failed (%s %s): %s", entry.get("code"), entry.get("tr_id"), e)

    # 보유 종목과 요약을 조회
    async def holdings(self) -> tuple[dict[str, dict], dict]:
        key = "holdings"
        cached = self.cache.lookup(key)
        if cached is not None:
            return cached

        # 잔고 조회는 stale 없이 재시도만 허용
        async def slot() -> tuple[dict[str, dict], dict]:
            client = await self.auth.ready()
            resp = await client.get(
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                headers=self.auth.header(trid("holdings")),
                params={
                    "CANO": settings.cano,
                    "ACNT_PRDT_CD": settings.acnt_prdt_cd,
                    "AFHR_FLPR_YN": "N",
                    "OFL_YN": "",
                    "INQR_DVSN": "02",
                    "UNPR_DVSN": "01",
                    "FUND_STTL_ICLD_YN": "N",
                    "FNCG_AMT_AUTO_RDPT_YN": "N",
                    "PRCS_DVSN": "01",
                    "CTX_AREA_FK100": "",
                    "CTX_AREA_NK100": "",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            # 업무 오류는 HTTP 200으로도 옴 — 빈 잔고로 읽으면 매도가 전부 체결된 것으로 보임
            if str(data.get("rt_cd", "0")) != "0":
                raise RuntimeError(f"KIS holdings error: {data.get('msg_cd')} {data.get('msg1')}")
            items: dict[str, dict] = {}
            for row in data["output1"]:
                if int(row["hldg_qty"]) > 0:
                    items[row["pdno"]] = {
                        "code": row["pdno"],
                        "name": row["prdt_name"],
                        "qty": int(row["hldg_qty"]),
                        # 주문가능수량(보유 − 걸린 매도 주문) — 응답에 없으면 모름(None)
                        "sellable": int(row["ord_psbl_qty"]) if row.get("ord_psbl_qty") else None,
                        "avg_price": int(float(row.get("pchs_avg_pric", "0"))),
                        "current_price": int(row.get("prpr", "0")),
                        "eval_amount": int(row.get("evlu_amt", "0")),
                        "profit_loss": int(row.get("evlu_pfls_amt", "0")),
                        "profit_loss_percent": float(row.get("evlu_pfls_rt", "0")),
                    }
            summary = data["output2"][0] if data["output2"] else {}
            return items, summary

        result = await self.policy.safe(key, slot, mark="holdings", stale=False)
        self.cache.memo(key, result, self.TTL_HOLDINGS)
        return result

    # 주문 가능 현금을 조회한다.
    async def cash(self) -> int:
        key = "cash"
        cached = self.cache.lookup(key)
        if cached is not None:
            return cached

        # 예수금 조회는 stale 없이 재시도만 허용
        async def slot() -> int:
            client = await self.auth.ready()
            resp = await client.get(
                "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
                headers=self.auth.header(trid("cash")),
                params={
                    "CANO": settings.cano,
                    "ACNT_PRDT_CD": settings.acnt_prdt_cd,
                    "PDNO": "005930",
                    "ORD_UNPR": "65500",
                    "ORD_DVSN": "01",
                    "CMA_EVLU_AMT_ICLD_YN": "Y",
                    "OVRS_ICLD_YN": "Y",
                },
            )
            resp.raise_for_status()
            return int(resp.json()["output"]["ord_psbl_cash"])

        result = await self.policy.safe(key, slot, mark="cash", stale=False)
        self.cache.memo(key, result, self.TTL_CASH)
        return result

    # 시장가 주문을 전송
    async def order(self, code: str, qty: int, tr_id: str) -> dict:
        started = time.perf_counter()
        client = await self.auth.ready()
        body = {
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "PDNO": code,
            "ORD_DVSN": "01",
            "ORD_QTY": str(qty),
            "ORD_UNPR": "0",
        }
        headers = self.auth.header(tr_id)
        headers["hashkey"] = await self.auth.hash(body)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            resp = await client.post(
                "/uapi/domestic-stock/v1/trading/order-cash",
                headers=headers,
                content=json.dumps(body),
            )
            resp.raise_for_status()
            result = resp.json()
            ok = result.get("rt_cd") == "0"
            self.log({
                "time": stamp,
                "code": code,
                "qty": qty,
                "tr_id": tr_id,
                "status": resp.status_code,
                "success": ok,
                "rt_cd": result.get("rt_cd"),
                "msg_cd": result.get("msg_cd"),
                "msg1": result.get("msg1", ""),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            })
            if ok:
                self.cache.eviction("holdings", "cash")
            return {"success": ok, "data": result}
        except Exception as err:
            status = None
            if isinstance(err, httpx.HTTPStatusError):
                status = err.response.status_code
            self.log({
                "time": stamp,
                "code": code,
                "qty": qty,
                "tr_id": tr_id,
                "status": status,
                "success": False,
                "error": str(err),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            })
            raise

    # 시장가 매수를 요청
    async def purchase(self, code: str, qty: int) -> dict:
        return await self.order(code, qty, trid("buy"))

    # 시장가 매도를 요청
    async def sale(self, code: str, qty: int) -> dict:
        return await self.order(code, qty, trid("sell"))
