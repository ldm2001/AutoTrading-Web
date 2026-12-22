import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
import api.trade as trade_module
from config import settings
from service.kis.policy import Policy
from service.kis.trade import Trade


# 주문 TR 응답을 돌려주는 HTTP 클라이언트 스텁 — fail이 있으면 전송 오류
class ClientStub:
    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail

    async def post(self, url: str, **_kw) -> httpx.Response:
        if self.fail:
            raise self.fail
        body = {"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "주문 전송 완료"}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))


# 세션·헤더·해시키만 흉내내는 인증 스텁
class AuthStub:
    def __init__(self, client: ClientStub) -> None:
        self.client = client

    async def ready(self) -> ClientStub:
        return self.client

    def header(self, tr_id: str) -> dict:
        return {"tr_id": tr_id}

    async def hash(self, _body: dict) -> str:
        return "hash"


# 접수 뒤 캐시 무효화만 기록하는 캐시 스텁
class CacheStub:
    def __init__(self) -> None:
        self.evicted: list[tuple] = []

    def eviction(self, *prefixes: str) -> None:
        self.evicted.append(prefixes)


# 디스크가 가득 찬 감사 로그
def fullaudit(_entry: dict) -> None:
    raise OSError(28, "No space left on device")


# 주문 결과 모호성 — 감사 기록 실패가 주문 결과를 바꾸지 않음
class OrderAuditTest(unittest.IsolatedAsyncioTestCase):
    # 접수된 주문은 감사 로그 쓰기가 실패해도 접수로 돌려줌 — 예외로 바뀌면 봇·수동 주문 모두 미주문으로 보고 다시 삼
    async def testauditfault(self):
        cache = CacheStub()
        trade = Trade(AuthStub(ClientStub()), cache, Policy(), audit=fullaudit)
        with self.assertLogs("service.kis.trade", level="ERROR"):
            try:
                result = await trade.purchase("005930", 3)
            except OSError:
                self.fail("감사 로그 실패가 접수된 주문을 예외로 바꿈")
        self.assertTrue(result["success"])
        self.assertEqual(cache.evicted, [("holdings", "cash")])

    # 전송 오류 + 감사 로그 실패 → 원래 전송 오류를 그대로 올림 (OSError로 바뀌면 원인을 잃음)
    async def testsendfault(self):
        trade = Trade(AuthStub(ClientStub(fail=httpx.ReadTimeout("timeout"))), CacheStub(), Policy(), audit=fullaudit)
        with self.assertLogs("service.kis.trade", level="ERROR"):
            with self.assertRaises(httpx.ReadTimeout):
                await trade.purchase("005930", 3)


# 결과를 모르는 KIS 주문 (응답 시간 초과)
async def lost(_code: str, _qty: int) -> dict:
    raise httpx.ReadTimeout("timeout")


# 수동 주문 API — 결과 불명 응답(502)은 '실패'가 아니라 '확인 못 함' — 실패로 보이면 같은 주문을 또 넣음
class OrderApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._api_key = settings.api_key
        settings.api_key = "testkey"

    def tearDown(self) -> None:
        settings.api_key = self._api_key

    def testunknown(self):
        client = TestClient(main.appfactory(), raise_server_exceptions=False)
        headers = {"X-API-Key": "testkey", "Origin": "http://127.0.0.1:5173"}
        with mock.patch.object(trade_module.kis, "purchase", lost), mock.patch.object(trade_module.kis, "sale", lost):
            for path in ("/api/trading/buy", "/api/trading/sell"):
                with self.subTest(path=path):
                    resp = client.post(path, headers=headers, json={"code": "005930", "qty": 1})
                    self.assertEqual(resp.status_code, 502)
                    detail = resp.json()["detail"]
                    self.assertIn("결과를 확인하지 못했", detail)
                    self.assertNotIn("실패", detail)


if __name__ == "__main__":
    unittest.main()
