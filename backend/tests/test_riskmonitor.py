import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.trading.riskmonitor as rm_module
from service.trading.riskmonitor import RiskMonitor


# 알림 스텁
class NotifierStub:
    def __init__(self) -> None:
        self.msgs: list[str] = []

    async def msg(self, text: str) -> None:
        self.msgs.append(text)


# 포지션 스텁
class PositionStub:
    def __init__(self, bought: dict) -> None:
        self.bought = bought
        self.dropped: list[str] = []

    def drop(self, code: str) -> None:
        self.bought.pop(code, None)
        self.dropped.append(code)

    def acct(self, code: str, info: dict, stop_price=None) -> dict:
        return info

    def snap(self) -> None:
        return None


# 기록 스텁
class JournalStub:
    def __init__(self) -> None:
        self.recs: list = []

    async def rec(self, *a) -> None:
        self.recs.append(a)


# 기록 실패 스텁 — 거래 파일 기록·체결 알림 중 예외 (디스크 가득 등)
class FaultyJournal(JournalStub):
    def __init__(self, err: BaseException) -> None:
        super().__init__()
        self.err = err

    async def rec(self, *a) -> None:
        self.recs.append(a)
        raise self.err


# 알림 실패 스텁 — 손절·익절 알림 전송 중 예외 (WS 브로드캐스트 중 접속 목록 변경 등)
class FaultyNotifier(NotifierStub):
    async def msg(self, text: str) -> None:
        raise RuntimeError("Set changed size during iteration")


# broker 스텁
class BrokerStub:
    def __init__(self, raw: int = 0) -> None:
        self._raw = raw
        self.sold: list = []

    async def sale(self, code: str, qty: int) -> dict:
        self.sold.append((code, qty))
        return {"success": True}

    async def raw(self, code: str) -> int:
        if isinstance(self._raw, Exception):
            raise self._raw
        return self._raw

    async def holdings(self):
        return {}, {}


# RiskMonitor — 손절/익절 청산 + 스로틀
class RiskMonitorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._sl = rm_module.stoploss

    def tearDown(self) -> None:
        rm_module.stoploss = self._sl

    # 손절 신호 → 매도 + 제거 + 기록
    async def testslexit(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertIn("005930", pos.dropped)
        self.assertEqual(len(journal.recs), 1)

    # 익절 신호 → 매도 + 제거
    async def testtpexit(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(140000)
        r = RiskMonitor(broker, pos, JournalStub(), NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertIn("005930", pos.dropped)

    # 손절 매도 성공 후 시세 재조회가 실패해도 판정가로 기록·제거 — 재조회하면 보유로 남아 재매도 시도
    async def testslprice(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66500)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(RuntimeError("kis down"))
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertIn("005930", pos.dropped)
        self.assertEqual(journal.recs[0][4], 66500)

    # 익절 매도 성공 후 시세 재조회가 실패해도 판정가로 기록·제거
    async def testtpprice(self):
        async def sl(*_a, **_k):
            return (False, 6.0, 74200)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(RuntimeError("kis down"))
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertIn("005930", pos.dropped)
        self.assertEqual(journal.recs[0][4], 74200)

    # 손절 매도 접수 뒤 기록이 실패해도 보유에서 제거 — 남으면 2초마다 같은 종목 재매도(수동 보유분까지)·알림 폭주
    async def testslrecord(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        notifier = NotifierStub()
        r = RiskMonitor(broker, pos, FaultyJournal(OSError("disk full")), notifier, {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            for _ in range(3):
                await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertNotIn("005930", pos.bought)
        self.assertTrue(any("[매도 기록 오류]" in m and "005930" in m for m in notifier.msgs))

    # 익절도 같은 순서 — 기록 실패가 재매도로 번지지 않게
    async def testtprecord(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(140000)
        notifier = NotifierStub()
        r = RiskMonitor(broker, pos, FaultyJournal(OSError("disk full")), notifier, {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            for _ in range(3):
                await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertNotIn("005930", pos.bought)
        self.assertTrue(any("[매도 기록 오류]" in m and "005930" in m for m in notifier.msgs))

    # 매도 기록 오류 경보엔 예외 종류만 — 예외 원문(계좌번호가 섞일 수 있음)은 로그에만
    async def testcano(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        notifier = NotifierStub()
        r = RiskMonitor(BrokerStub(66000), pos, FaultyJournal(OSError("disk full CANO=12345678")), notifier, {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            await r.risk()
        alert = next(m for m in notifier.msgs if m.startswith("[매도 기록 오류]"))
        self.assertNotIn("12345678", alert)
        self.assertIn("OSError", alert)
        self.assertIn("005930", alert)

    # 기록 도중 태스크가 취소돼도(봇 중지) 매도 접수분은 이미 보유에서 빠져 있음 — 재기동 뒤 같은 종목 재매도 방지
    async def testslcancel(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        r = RiskMonitor(broker, pos, FaultyJournal(asyncio.CancelledError()), NotifierStub(), {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertRaises(asyncio.CancelledError):
            await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertNotIn("005930", pos.bought)

    # 손절 알림 전송이 실패해도 매도는 그 자리에서 진행 — 알림 채널 오류가 손절을 막지 않게
    async def testslalert(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        r = RiskMonitor(broker, pos, JournalStub(), FaultyNotifier(), {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertNotIn("005930", pos.bought)

    # 익절 알림 전송이 실패해도 매도는 그 자리에서 진행
    async def testtpalert(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = PositionStub({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(140000)
        r = RiskMonitor(broker, pos, JournalStub(), FaultyNotifier(), {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertNotIn("005930", pos.bought)

    # riskgate — 2초 스로틀
    async def testthrottle(self):
        pos = PositionStub({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        r = RiskMonitor(BrokerStub(), pos, JournalStub(), NotifierStub(), {})
        calls = {"n": 0}

        async def stub() -> None:
            calls["n"] += 1

        r.risk = stub
        await r.riskgate()
        await r.riskgate()
        self.assertEqual(calls["n"], 1)
        r._risk_last -= 3.0
        await r.riskgate()
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
