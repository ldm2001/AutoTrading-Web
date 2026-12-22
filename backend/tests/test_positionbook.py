import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.trading.positionbook import PositionBook


# Redis 없는 캐시 스텁
class CacheStub:
    redis = None


# Redis 스텁 — 저장 내용만 보관
class RedisStub:
    def __init__(self) -> None:
        self.saved: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        self.saved[key] = value


# 잔고 스텁
class BrokerStub:
    def __init__(self, holdings: dict[str, dict]) -> None:
        self.cache = CacheStub()
        self._h = holdings

    async def holdings(self) -> tuple[dict[str, dict], dict]:
        return self._h, {}


# PositionBook — 손절가 승계 / 제거 / 잔고 대조
class PositionBookTest(unittest.IsolatedAsyncioTestCase):
    # acct — 기존 손절가 승계 + 명시값 우선
    def testacctstop(self):
        pb = PositionBook(BrokerStub({}), {})
        pb.bought = {"005930": {"stop_price": 900.0}}
        self.assertEqual(pb.acct("005930", {"avg_price": 1000, "qty": 1})["stop_price"], 900.0)
        self.assertEqual(pb.acct("005930", {"avg_price": 1000, "qty": 1}, stop_price=950.0)["stop_price"], 950.0)

    # drop — 보유 제거
    def testdrop(self):
        pb = PositionBook(BrokerStub({}), {})
        pb.bought = {"005930": {"qty": 1}}
        pb.drop("005930")
        self.assertNotIn("005930", pb.bought)

    # pend — 대기 매수를 실제 잔고로 반영 후 pending 비움
    async def testpend(self):
        broker = BrokerStub({"005930": {"avg_price": 1000, "qty": 2, "name": "삼성전자"}})
        pb = PositionBook(broker, {})
        pb.pending_buys = {"005930"}
        await pb.pend()
        self.assertIn("005930", pb.bought)
        self.assertNotIn("005930", pb.pending_buys)
        self.assertEqual(pb.bought["005930"]["qty"], 2)

    # recon — 분할·지연 체결로 늘어난 수량·평단을 추적에 반영, 손절가 유지, 재기동 복원용으로 저장
    def testrecon(self):
        broker = BrokerStub({})
        broker.cache = CacheStub()
        broker.cache.redis = RedisStub()
        pb = PositionBook(broker, {})
        pb.bought = {"111111": {"avg_price": 1000, "qty": 30, "name": "분할", "stop_price": 950.0}}
        pb.recon({"111111": {"code": "111111", "name": "분할", "qty": 100, "avg_price": 1010, "current_price": 1000}})
        want = {"avg_price": 1010, "qty": 100, "name": "분할", "stop_price": 950.0}
        self.assertEqual(pb.bought["111111"], want)
        self.assertEqual(json.loads(broker.cache.redis.saved["bot:state"])["111111"], want)

    # recon — 잔고에 없는 추적 종목은 그대로 (오류 응답의 빈 output1이 빈 잔고로 보일 수 있어 빠졌다고 제거하지 않음)
    def testreconkeep(self):
        pb = PositionBook(BrokerStub({}), {})
        held = {"avg_price": 1000, "qty": 30, "name": "보유", "stop_price": 950.0}
        pb.bought = {"111111": dict(held)}
        pb.recon({})
        self.assertEqual(pb.bought, {"111111": held})

    # recon — 잔고 행의 수량·평단이 0이면 그대로 (평단 0이 들어가면 손절 수익률 계산이 0으로 나눔)
    def testreconzero(self):
        held = {"avg_price": 1000, "qty": 30, "name": "보유", "stop_price": 950.0}
        for row in ({"qty": 0, "avg_price": 1010}, {"qty": 100, "avg_price": 0}):
            with self.subTest(row=row):
                pb = PositionBook(BrokerStub({}), {})
                pb.bought = {"111111": dict(held)}
                pb.recon({"111111": {"code": "111111", "name": "보유", "current_price": 1000, **row}})
                self.assertEqual(pb.bought, {"111111": held})

    # untracked — 계좌 보유 중 봇 미추적 종목만 반환
    async def testorphans(self):
        broker = BrokerStub({
            "005930": {"avg_price": 1000, "qty": 2, "name": "삼성전자"},
            "000660": {"avg_price": 2000, "qty": 1, "name": "SK하이닉스"},
        })
        pb = PositionBook(broker, {})
        pb.bought = {"005930": {"qty": 2}}
        self.assertEqual(list(await pb.untracked()), ["000660"])

    # untracked — 전부 추적 중이면 빈 결과
    async def testnoorphan(self):
        broker = BrokerStub({"005930": {"avg_price": 1000, "qty": 2, "name": "삼성전자"}})
        pb = PositionBook(broker, {})
        pb.bought = {"005930": {"qty": 2}}
        self.assertEqual(await pb.untracked(), {})


if __name__ == "__main__":
    unittest.main()
