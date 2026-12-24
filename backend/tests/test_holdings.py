import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.infra.ttl_cache import TTLCache
from service.kis.policy import Policy
from service.kis.trade import Trade


# KIS 잔고 응답 대역
class RespStub:
    def __init__(self, data: dict) -> None:
        self._data = data

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._data


class ClientStub:
    def __init__(self, data: dict) -> None:
        self._data = data

    async def get(self, *_a, **_k) -> RespStub:
        return RespStub(self._data)


class AuthStub:
    def __init__(self, data: dict) -> None:
        self._client = ClientStub(data)

    async def ready(self) -> ClientStub:
        return self._client

    def header(self, _tr: str) -> dict:
        return {}


# 잔고 한 줄 — 주문가능수량은 인자로 줄 때만 넣음
def stockrow(code: str, qty: int, **extra: str) -> dict:
    return {"pdno": code, "prdt_name": "삼성전자", "hldg_qty": str(qty), "pchs_avg_pric": "70000.0000", "prpr": "68000", **extra}


def tradestub(data: dict) -> Trade:
    return Trade(AuthStub(data), TTLCache(), Policy())


# 매도 체결 확인은 이 조회가 근거 — 주문가능수량으로 걸린 주문을 가리고, 오류 응답을 빈 잔고로 읽지 않아야 함
class HoldingsTest(unittest.IsolatedAsyncioTestCase):
    # 주문가능수량(보유 − 걸린 매도)을 sellable로 전달
    async def testsellable(self):
        data = {"rt_cd": "0", "output1": [stockrow("005930", 10, ord_psbl_qty="4")], "output2": [{}]}
        items, _ = await tradestub(data).holdings()
        self.assertEqual(items["005930"]["qty"], 10)
        self.assertEqual(items["005930"]["sellable"], 4)

    # 응답에 필드가 없거나 비면 0이 아니라 '모름' — 0으로 읽으면 걸린 주문이 있다고 오판해 손절을 멈춤
    async def testunknown(self):
        rows = [stockrow("005930", 10), stockrow("000660", 3, ord_psbl_qty="")]
        items, _ = await tradestub({"rt_cd": "0", "output1": rows, "output2": [{}]}).holdings()
        self.assertIsNone(items["005930"]["sellable"])
        self.assertIsNone(items["000660"]["sellable"])

    # 업무 오류(HTTP 200 + rt_cd≠0)는 빈 목록이 와도 예외 — 빈 잔고로 읽으면 매도가 전부 체결된 것으로 보임
    async def testrejection(self):
        data = {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다.", "output1": [], "output2": []}
        trade = tradestub(data)
        with self.assertRaises(RuntimeError) as ctx:
            await trade.holdings()
        self.assertIn("EGW00201", str(ctx.exception))
        self.assertIsNone(trade.cache.lookup("holdings"))


if __name__ == "__main__":
    unittest.main()
