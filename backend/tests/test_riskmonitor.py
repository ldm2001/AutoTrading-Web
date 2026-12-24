import asyncio
import copy
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.trading.journal as journal_module
import service.trading.positionbook as positionbook_module
import service.trading.riskmonitor as rm_module
from service.kis.trade import Trade
from service.trading.journal import TradeJournal
from service.trading.positionbook import PositionBook
from service.trading.riskmonitor import RiskMonitor


# 알림 스텁
class NotifierStub:
    def __init__(self) -> None:
        self.msgs: list[str] = []

    async def msg(self, text: str) -> None:
        self.msgs.append(text)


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


# Redis 없는 캐시 스텁
class CacheStub:
    redis = None


# broker 스텁
class BrokerStub:
    cache = CacheStub()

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


# 실제 포지션 장부에 보유만 채운 것 (저장소 없음)
def book(bought: dict, broker: BrokerStub | None = None) -> PositionBook:
    pb = PositionBook(broker or BrokerStub(), {})
    pb.bought = bought
    return pb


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
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertIn("005930", pos.selling)
        self.assertEqual(len(journal.recs), 1)

    # 익절 신호 → 매도 + 제거
    async def testtpexit(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(140000)
        r = RiskMonitor(broker, pos, JournalStub(), NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertIn("005930", pos.selling)

    # 손절 매도 성공 후 시세 재조회가 실패해도 판정가로 기록·제거 — 재조회하면 보유로 남아 재매도 시도
    async def testslprice(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66500)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(RuntimeError("kis down"))
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertIn("005930", pos.selling)
        self.assertEqual(journal.recs[0][4], 66500)

    # 익절 매도 성공 후 시세 재조회가 실패해도 판정가로 기록·제거
    async def testtpprice(self):
        async def sl(*_a, **_k):
            return (False, 6.0, 74200)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(RuntimeError("kis down"))
        journal = JournalStub()
        r = RiskMonitor(broker, pos, journal, NotifierStub(), {})
        await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertIn("005930", pos.selling)
        self.assertEqual(journal.recs[0][4], 74200)

    # 손절 매도 접수 뒤 기록이 실패해도 보유에서 제거 — 남으면 2초마다 같은 종목 재매도(수동 보유분까지)·알림 폭주
    async def testslrecord(self):
        async def sl(*_a, **_k):
            return (True, -5.0, 66000)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        notifier = NotifierStub()
        r = RiskMonitor(broker, pos, FaultyJournal(OSError("disk full")), notifier, {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            for _ in range(3):
                await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertNotIn("005930", pos.bought)
        self.assertTrue(any("[매도 기록 오류]" in m and "005930" in m and "매도 접수" in m for m in notifier.msgs))

    # 익절도 같은 순서 — 기록 실패가 재매도로 번지지 않게
    async def testtprecord(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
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
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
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
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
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
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
        broker = BrokerStub(66000)
        r = RiskMonitor(broker, pos, JournalStub(), FaultyNotifier(), {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            await r.risk()
        self.assertEqual(broker.sold, [("005930", 1)])
        self.assertNotIn("005930", pos.bought)
        self.assertEqual([rec[5] for rec in r.journal.recs], [True])

    # 익절 알림 전송이 실패해도 매도는 그 자리에서 진행
    async def testtpalert(self):
        async def sl(*_a, **_k):
            return (False, 100.0, 140000)
        rm_module.stoploss = sl
        pos = book({"005930": {"name": "삼성", "qty": 2, "avg_price": 70000}})
        broker = BrokerStub(140000)
        r = RiskMonitor(broker, pos, JournalStub(), FaultyNotifier(), {})
        with mock.patch.object(rm_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            await r.risk()
        self.assertEqual(broker.sold, [("005930", 2)])
        self.assertNotIn("005930", pos.bought)

    # riskgate — 2초 스로틀
    async def testthrottle(self):
        pos = book({"005930": {"name": "삼성", "qty": 1, "avg_price": 70000}})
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


# 잔고 항목 해석 — 주문할 수 있는 수량은 모르면 전량, 보유보다 크게 와도 보유까지만
class LotsTest(unittest.TestCase):
    def testlots(self):
        cases = [
            ({"qty": 10, "sellable": 4}, (10, 4)),
            ({"qty": 10, "sellable": 0}, (10, 0)),
            ({"qty": 10, "sellable": 12}, (10, 10)),
            ({"qty": 10, "sellable": None}, (10, 10)),
            (None, (0, 0)),
        ]
        for info, want in cases:
            with self.subTest(info=info):
                self.assertEqual(rm_module.lots(info), want)


# 확정 거부 — KIS가 사유 코드를 붙인 것만. 관문(EGW) 오류나 빈 응답은 주문이 어떻게 됐는지 모름
class DenialTest(unittest.TestCase):
    def testdenial(self):
        for data, firm in (
            ({"rt_cd": "1", "msg_cd": "APBK0400"}, True),
            ({"rt_cd": "1", "msg_cd": "EGW00201"}, False),
            ({"rt_cd": "1", "msg_cd": ""}, False),
            ({}, False),
            (None, False),
        ):
            with self.subTest(data=data):
                self.assertIs(rm_module.denial(data), firm)


# 시계 대역 — 함께 움직이되 원점은 다름 (두 시계를 섞어 빼면 드러나게)
class ClockStub:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now + 1_700_000_000


# 매도 응답을 순서대로 돌려주는 broker — 마지막 응답은 되풀이, 예외면 던짐
class SaleStub(BrokerStub):
    def __init__(self, clock: ClockStub, *replies) -> None:
        super().__init__()
        self.clock = clock
        self.replies = list(replies)
        self.turns: list[float] = []
        self.items: dict[str, dict] = {}

    async def sale(self, code: str, qty: int) -> dict:
        self.sold.append((code, qty))
        self.turns.append(self.clock.now)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def holdings(self) -> tuple[dict, dict]:
        return self.items, {}


OKAY = {"success": True, "data": {"rt_cd": "0"}}
REFUSED = {"success": False, "data": {"rt_cd": "1", "msg_cd": "APBK0400", "msg1": "주문 가능한 수량을 초과했습니다. 12345678-01"}}
# 관문(EGW) 오류 — 주문이 계좌까지 닿지 못한 것
CONGESTED = {"success": False, "data": {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}}


# 매도 시험 공통 — 가짜 시계, 실제 장부·기록, 종목별 손절 판정
class SellCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = ClockStub()
        self.falling = {"005930", "000660"}
        self.notifier = NotifierStub()

        async def sl(_broker, code, *_a, **_k):
            return (code in self.falling, -5.0 if code in self.falling else 0.0, 66000)

        for target, name, value in (
            (rm_module, "stoploss", sl),
            (rm_module, "wfout", lambda *a, **_k: self.exits.append(a)),
            (rm_module, "time", self.clock),
            (positionbook_module, "time", self.clock),
            (journal_module, "traderec", lambda _e: None),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.exits: list[tuple] = []

    def rig(self, *replies, codes: tuple[str, ...] = ("005930",)) -> RiskMonitor:
        self.broker = SaleStub(self.clock, *replies)
        self.pos = book({c: {"name": f"종목{c}", "qty": 10, "avg_price": 70000, "stop_price": 67000.0} for c in codes}, self.broker)
        self.journal = TradeJournal(self.notifier, lambda: None)
        return RiskMonitor(self.broker, self.pos, self.journal, self.notifier, {})

    # 1초 간격으로 seconds초 동안 감시
    async def watch(self, r: RiskMonitor, seconds: int) -> None:
        for _ in range(seconds):
            await r.risk()
            self.clock.now += 1

    # 1초 간격으로 seconds초 동안 봇 루프처럼 감시
    async def span(self, r: RiskMonitor, seconds: int) -> None:
        for _ in range(seconds):
            await r.riskgate()
            self.clock.now += 1

    def hold(self, qty: int, sellable: int | None, code: str = "005930") -> None:
        self.broker.items[code] = {"code": code, "name": f"종목{code}", "qty": qty, "avg_price": 70000, "current_price": 65000, "sellable": sellable}

    def alerts(self, tag: str) -> list[str]:
        return [m for m in self.notifier.msgs if m.startswith(tag)]


# 매도 거부·예외 — 재주문 간격을 늘리고, 알림은 줄이되 조용히 묻지 않음
class SetbackTest(SellCase):
    # 거부가 이어지면 2→5→10→30초 간격 — 전엔 2초마다 재주문했음
    async def testbackoff(self):
        r = self.rig(REFUSED)
        await self.watch(r, 110)
        self.assertEqual([t - 1000 for t in self.broker.turns], [0, 2, 7, 17, 47, 77, 107])
        self.assertIn("005930", self.pos.bought)

    # KIS가 거부한 게 아니면(응답 없음·관문 오류) 10초까지만 늘림 — 장애가 풀린 뒤의 손절이 30초씩 밀리지 않게
    async def testoutage(self):
        for reply in (TimeoutError(), CONGESTED):
            with self.subTest(reply=reply), self.assertLogs(level="WARNING"):
                self.clock.now = 1000.0
                r = self.rig(reply)
                await self.watch(r, 60)
                self.assertEqual([t - 1000 for t in self.broker.turns], [0, 2, 7, 17, 27, 37, 47, 57])

    # 알림·기록은 1·3회째와 10회마다, [손절]은 처음 한 번 — 재주문마다 보내면 대기열이 차서 다른 경보가 밀림
    async def testcadence(self):
        r = self.rig(REFUSED)
        await self.watch(r, 17 + 30 * 17)
        self.assertEqual(len(self.broker.sold), 20)
        self.assertEqual(len(self.alerts("[손절]")), 1)
        fails = self.alerts("[매도 실패]")
        self.assertEqual([m.split("연속 ")[1].split("회")[0] for m in fails], ["1", "3", "10", "20"])
        self.assertEqual(len(self.journal.logs), 4)

    # 시세가 손절선을 오르내려도 같은 건 — 그때마다 새 건으로 보면 알림 제한이 풀림
    async def testflicker(self):
        r = self.rig(REFUSED)
        for _ in range(20):
            await self.watch(r, 2)
            self.falling ^= {"005930"}
        self.assertEqual(len(self.alerts("[손절]")), 1)
        self.assertLessEqual(len(self.alerts("[매도 실패]")), 2)

    # 마지막 실패 뒤 10분 넘게 조용했으면 새 건 — 오전 실패 때문에 오후 첫 실패를 숨기지 않게
    async def testepisode(self):
        r = self.rig(REFUSED)
        await self.watch(r, 1)
        self.falling.clear()
        await self.watch(r, 1)
        self.clock.now += 600
        self.falling.add("005930")
        await self.watch(r, 1)
        self.assertEqual(len(self.alerts("[손절]")), 2)
        self.assertEqual(len([m for m in self.alerts("[매도 실패]") if "연속 1회" in m]), 2)

    # 거부 경보엔 KIS 사유를 담되 계좌번호로 보이는 숫자는 가림
    async def testreason(self):
        await self.rig(REFUSED).risk()
        alert = self.alerts("[매도 실패]")[0]
        self.assertIn("APBK0400 주문 가능한 수량을 초과했습니다.", alert)
        self.assertNotIn("12345678", alert)

    # 매도 호출 예외 = 접수 여부 불명 — 경보하고 보유로 남겨 다시 시도. 예외 원문(계좌번호)은 경보에 없음
    async def testexception(self):
        r = self.rig(TimeoutError("url?CANO=12345678"), OKAY)
        with self.assertLogs(level="ERROR"):
            await self.watch(r, 1)
        alert = self.alerts("[매도 실패]")[0]
        self.assertIn("결과 불명(TimeoutError)", alert)
        self.assertNotIn("12345678", "".join(self.notifier.msgs))
        self.assertIn("005930", self.pos.bought)
        await self.watch(r, 2)
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)
        self.assertIn("005930", self.pos.selling)

    # 한 종목이 재시도 대기 중이어도 다른 종목 손절은 그대로
    async def testneighbor(self):
        r = self.rig(REFUSED, OKAY, codes=("005930", "000660"))
        self.falling = {"005930"}
        await self.watch(r, 1)
        self.falling = {"005930", "000660"}
        await r.risk()
        self.assertEqual(self.broker.sold, [("005930", 10), ("000660", 10)])

    # 앞 종목의 시세 조회가 실패해도 뒤 종목 손절은 그대로
    async def testblind(self):
        r = self.rig(OKAY, codes=("005930", "000660"))

        async def sl(_broker, code, *_a, **_k):
            if code == "005930":
                raise RuntimeError("down")
            return True, -5.0, 66000

        with mock.patch.object(rm_module, "stoploss", sl), self.assertLogs(level="WARNING"):
            await r.risk()
        self.assertEqual(self.broker.sold, [("000660", 10)])

    # 매도가 먼저, 알림은 뒤 — 느린 브라우저가 알림 전송을 붙잡으면 매도가 그만큼 밀림
    async def testsequence(self):
        r = self.rig(OKAY)
        steps: list[str] = []
        sale, msg = self.broker.sale, self.notifier.msg

        async def tracedsale(code: str, qty: int) -> dict:
            steps.append("sale")
            return await sale(code, qty)

        async def tracedmsg(text: str) -> None:
            steps.append(text.split("]")[0] + "]")
            await msg(text)

        self.broker.sale, self.notifier.msg = tracedsale, tracedmsg
        await r.risk()
        self.assertEqual(steps, ["sale", "[손절]", "[매도 접수]"])

    # 예상 못 한 오류도 로그로만 끝내지 않고 경보 — 같은 간격·횟수 제한, 다른 종목은 계속
    async def testglitch(self):
        r = self.rig(OKAY, codes=("005930", "000660"))
        del self.pos.bought["005930"]["qty"]
        with self.assertLogs(level="ERROR"):
            await self.watch(r, 2)
        self.assertEqual(self.broker.sold, [("000660", 10)])
        alerts = [m for m in self.alerts("[매도 실패]") if "종목005930" in m]
        self.assertEqual(len(alerts), 1)
        self.assertIn("KeyError", alerts[0])

    # 봇을 다시 시작하면 실패 누적도 초기화
    # 실패를 알린 뒤의 접수는 몇 번째든 알림 — 알리지 않으면 마지막 소식이 '실패, 재시도 중'으로 남아 수동 매도와 겹침
    async def testrecovery(self):
        r = self.rig(REFUSED, REFUSED, OKAY)
        await self.watch(r, 30)
        self.assertEqual(len(self.broker.sold), 3)
        self.assertEqual(len(self.alerts("[매도 실패]")), 1)
        self.assertEqual(len(self.alerts("[매도 접수]")), 1)

    # 봇을 다시 켜면 지난 실패의 흔적이 전부 사라짐
    async def testblank(self):
        r = self.rig(REFUSED)

        def marks() -> dict:
            return copy.deepcopy({k: v for k, v in vars(r).items() if k.startswith("_")})

        fresh = marks()
        self.pos.handoff("000660", 10)
        self.hold(10, 10, "000660")
        with mock.patch.object(self.broker, "holdings", side_effect=RuntimeError()):
            await r.sellpos()
        await r.riskgate()
        await r.slfail("005930", {}, RuntimeError())
        self.assertEqual([k for k, v in marks().items() if v == fresh[k]], [])
        r.blank()
        self.assertEqual(marks(), fresh)
        await r.risk()
        self.assertEqual(len(self.broker.sold), 2)


# 매도 접수 뒤 체결 확인 — 잔고에서 사라져야 끝. 하한가 잔량·접수 뒤 거부를 '완료'로 넘기지 않음
class SettlementTest(SellCase):
    # 정상 체결 — 잔고에서 사라지면 조용히 추적 종료
    async def testfill(self):
        r = self.rig(OKAY)
        self.hold(10, 0)
        await self.span(r, 5)
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.broker.items.clear()
        await self.span(r, 60)
        self.assertEqual(self.pos.slots(), set())
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.assertEqual([m.split("]")[0] + "]" for m in self.notifier.msgs], ["[손절]", "[매도 접수]"])

    # 잔고에서 30초 이어서 안 보여야 체결 — 한두 번 비어 보인 건 잘못 온 응답(또는 캐시에 남은 같은 응답)일 수 있음
    async def testabsence(self):
        r = self.rig(OKAY)
        await self.span(r, 30)
        self.assertEqual(set(self.pos.selling), {"005930"})
        await self.span(r, 1)
        self.assertEqual(self.pos.slots(), set())

    # 비어 보이다 다시 보이고 걸린 주문도 없음 — 체결로 넘기지 않고 다시 매도 (넘기면 손절 감시 없이 남음)
    async def testvoid(self):
        r = self.rig(OKAY)
        await self.span(r, 15)
        self.hold(10, 10)
        await self.span(r, 40)
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)

    # 중간에 다시 보이면 처음부터 셈
    async def testreappearance(self):
        r = self.rig(OKAY)
        await self.span(r, 21)
        self.hold(10, 0)
        await self.span(r, 10)
        self.broker.items.clear()
        await self.span(r, 39)
        self.assertEqual(set(self.pos.selling), {"005930"})
        await self.span(r, 1)
        self.assertEqual(self.pos.slots(), set())

    # 조회가 실패한 동안은 안 보인 시간으로 치지 않음 — 장애 앞뒤로 한 번씩 비어 보인 것뿐일 수 있음
    async def testoutage(self):
        r = self.rig(OKAY)
        blank = self.broker.holdings

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("down")

        await self.span(r, 11)
        self.broker.holdings = down
        await self.span(r, 10)
        self.broker.holdings = blank
        await self.span(r, 59)
        self.assertEqual(set(self.pos.selling), {"005930"})
        await self.span(r, 1)
        self.assertEqual(self.pos.slots(), set())

    # 확인 간격이 잔고 캐시 수명보다 짧으면 캐시에 남은 같은 응답을 새 조회로 세게 됨
    def testlifetime(self):
        self.assertGreaterEqual(rm_module._POLL, Trade.TTL_HOLDINGS)

    # 매수 스캔처럼 감시가 오래 멈춘 앞뒤로 한 번씩 비어 보인 것뿐이면 체결이 아님 — 시간만 재면 응답 두 번으로 넘어감
    async def testpause(self):
        r = self.rig(OKAY)
        await self.span(r, 1)
        self.clock.now += 180
        await self.span(r, 1)
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.hold(10, 10)
        await self.span(r, 15)
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)

    # 매도 전부터 안 보이던 시간은 치지 않음 — 접수된 뒤로 다시 셈
    async def testresale(self):
        r = self.rig(REFUSED, OKAY)
        await self.span(r, 40)
        self.assertEqual(len(self.broker.sold), 2)
        self.assertEqual(set(self.pos.selling), {"005930"})
        await self.span(r, 1)
        self.assertEqual(self.pos.slots(), set())

    # 하한가 잔량 — 주문이 호가에 남아 있으면 취소·재주문 없이 기다리고(시간 우선순위 유지) 경보는 한 번, 체결되면 알림
    async def testqueued(self):
        r = self.rig(OKAY)
        self.hold(10, 0)
        await self.span(r, 30)
        self.assertEqual(self.alerts("[매도 미체결]"), [])
        await self.span(r, 600)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.assertEqual(len(self.alerts("[매도 미체결]")), 1)
        self.broker.items.clear()
        await self.span(r, 45)
        self.assertEqual(len(self.alerts("[매도 체결 확인]")), 1)
        self.assertEqual(self.pos.selling, {})

    # 일부만 걸려 있어도 기다림 — 다시 내면 수동 보유분까지 팔릴 수 있음
    async def testmixed(self):
        r = self.rig(OKAY)
        self.hold(10, 4)
        await self.span(r, 60)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.assertEqual(len(self.alerts("[매도 미체결]")), 1)

    # 접수 직후엔 잔고 반영이 늦을 수 있음 — 30초 전에는 되돌리지 않음 (되돌리면 이중 주문)
    async def testgrace(self):
        r = self.rig(OKAY)
        self.hold(10, 10)
        await self.span(r, 30)
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.assertEqual(self.broker.sold, [("005930", 10)])

    # 접수 뒤 거부·취소로 주문이 사라지고 주식이 남음 — 남은 수량만 원래 손절가로 보유에 되돌려 다시 매도
    async def testvanished(self):
        r = self.rig(OKAY)
        self.hold(4, 4)
        await self.span(r, 32)
        self.assertEqual(self.pos.bought["005930"], {"name": "종목005930", "qty": 4, "avg_price": 70000, "stop_price": 67000.0})
        self.assertEqual(self.pos.selling, {})
        self.assertIn(" 4주 @65,000 — 접수 뒤 4주 남음, 걸린 주문 없음 · 연속", self.alerts("[매도 실패]")[0])
        await self.span(r, 5)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 4)])

    # 주문 수량보다 잔고가 많으면(수동 보유) 되돌리는 건 주문 수량까지만
    async def testmanual(self):
        r = self.rig(OKAY)
        self.hold(25, 25)
        await self.span(r, 32)
        self.assertEqual(self.pos.bought["005930"]["qty"], 10)

    # 접수와 소멸이 되풀이돼도 알림은 1·3·10회째만 — 접수로 횟수를 지우면 주기마다 두 건씩 쌓임
    async def testcycle(self):
        r = self.rig(OKAY)
        self.hold(10, 10)
        await self.span(r, 1800)
        self.assertGreater(len(self.broker.sold), 40)
        self.assertLessEqual(len(self.alerts("[매도 실패]")), 6)
        self.assertLessEqual(len(self.alerts("[매도 접수]")), 7)
        self.assertEqual(len(self.alerts("[손절]")), 1)

    # 주문가능수량을 모르면 걸린 주문으로 보지 않음 — 그렇게 보면 손절이 영영 멈춤 (걸린 주문이 있으면 KIS가 재주문을 거부)
    async def testunknown(self):
        r = self.rig(OKAY)
        self.hold(10, None)
        await self.span(r, 40)
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)

    # 잔고 조회 실패는 체결이 아님 — 대기를 유지하고 한 번 경보, 조회는 30초로 늦춰 손절 감시를 굶기지 않음
    async def testlookupfault(self):
        r = self.rig(OKAY)
        looks: list[float] = []

        async def down() -> tuple[dict, dict]:
            looks.append(self.clock.now)
            raise RuntimeError("url?CANO=12345678")

        self.broker.holdings = down
        await self.span(r, 25)
        self.assertEqual(self.alerts("[매도 체결 미확인]"), [])
        await self.span(r, 100)
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.assertEqual(len(self.alerts("[매도 체결 미확인]")), 1)
        self.assertEqual(self.alerts("[매도 미체결]"), [])
        self.assertNotIn("12345678", "".join(self.notifier.msgs))
        self.assertLessEqual(len(looks), 5)

    # 대조 코드가 예상 못 한 오류를 내도 손절 감시는 계속 — 루프로 번지면 재시작을 기다리는 동안 손절이 멈춤
    async def testtallyfault(self):
        r = self.rig(OKAY, codes=("005930", "000660"))
        self.falling = {"005930"}

        async def broken(_items: dict) -> None:
            raise KeyError("sent")

        r.tally = broken
        await self.span(r, 40)
        self.falling = {"005930", "000660"}
        await self.span(r, 3)
        self.assertEqual(self.broker.sold, [("005930", 10), ("000660", 10)])
        self.assertEqual(len(self.alerts("[매도 체결 미확인]")), 1)

    # 잔고 조회가 응답하지 않아도 상한에서 끊고 감시 계속
    async def testhang(self):
        r = self.rig(OKAY)

        async def stuck() -> tuple[dict, dict]:
            await asyncio.sleep(30)
            return {}, {}

        self.broker.holdings = stuck
        with mock.patch.object(rm_module, "_LOOKUP", 0.01):
            await asyncio.wait_for(r.riskgate(), 1)
        self.assertEqual(set(self.pos.selling), {"005930"})

    # 체결 대기가 있을 때만, 10초 간격으로 조회 — 평소엔 추가 조회 없음
    async def testinterval(self):
        r = self.rig(OKAY)
        looks: list[float] = []

        async def counted() -> tuple[dict, dict]:
            looks.append(self.clock.now)
            return self.broker.items, {}

        self.broker.holdings = counted
        self.falling.clear()
        await self.span(r, 20)
        self.assertEqual(looks, [])
        self.falling.add("005930")
        self.hold(10, 0)
        await self.span(r, 41)
        self.assertEqual([t - looks[0] for t in looks], [0, 10, 20, 30, 40])

    # 계속 거부되는데 잔고에도 없음 = 이미 팔린 종목 — 90초 이어서 확인되면 추적을 끝내고 경보 (전엔 재주문이 끝없이 이어짐)
    async def testsold(self):
        r = self.rig(REFUSED)
        await self.span(r, 90)
        self.assertIn("005930", self.pos.bought)
        self.assertEqual(self.alerts("[매도 대상 없음]"), [])
        await self.span(r, 1)
        self.assertEqual(self.pos.slots(), set())
        self.assertEqual(len(self.alerts("[매도 대상 없음]")), 1)
        await self.span(r, 60)
        self.assertEqual(len(self.broker.sold), 6)
        # 같은 종목을 다시 사면 처음부터 셈
        self.assertEqual((r.streak("005930"), r._told), (0, set()))

    # KIS가 거부한 게 아니면(응답 없음·관문 오류) 잔고에 오래 없어도 추적 유지 — 주문도 잔고도 못 믿는 장애 중에 보유를 놓지 않음
    async def testdoubt(self):
        for reply in (TimeoutError(), CONGESTED):
            with self.subTest(reply=reply):
                r = self.rig(reply)
                await self.span(r, 300)
                self.assertIn("005930", self.pos.bought)
                self.assertEqual(self.alerts("[매도 대상 없음]"), [])

    # 안 보이기 전의 거부는 근거가 아님 — 안 보이는 동안 다시 거부돼야 이미 팔린 것
    async def testoldrefusal(self):
        r = self.rig(REFUSED)
        await self.span(r, 1)
        self.falling.clear()
        await self.span(r, 300)
        self.assertIn("005930", self.pos.bought)
        self.falling.add("005930")
        await self.span(r, 20)
        self.assertEqual(self.pos.slots(), set())

    # 매도에 실패한 적 없는 종목은 잔고에 없어도 추적 유지 — 잘못 온 빈 잔고 때문에 손절 감시를 놓지 않음
    async def testbystander(self):
        r = self.rig(REFUSED, codes=("005930", "000660"))
        self.falling = {"005930"}
        await self.span(r, 120)
        self.assertEqual(set(self.pos.bought), {"000660"})

    # 수동 매도 주문이 걸린 다른 보유는 봇의 매도가 아님 — 체결 대기로 옮기거나 수량을 줄이면 남은 주식의 손절 감시가 빠짐
    async def testmanualorder(self):
        r = self.rig(REFUSED, codes=("005930", "000660", "035420"))
        self.falling = {"005930"}
        self.hold(10, 10)
        self.hold(10, 0, "000660")
        self.hold(10, 4, "035420")
        await self.span(r, 30)
        self.assertEqual(({c: i["qty"] for c, i in self.pos.bought.items()}, self.pos.selling), ({"005930": 10, "000660": 10, "035420": 10}, {}))
        self.assertEqual(self.alerts("[매도 대기]"), [])

    # 한 번 비어 보인 잔고로 보유를 버리지 않음 — 중간에 다시 보이면 처음부터
    async def testblip(self):
        r = self.rig(REFUSED)
        for _ in range(10):
            self.broker.items.clear()
            await self.span(r, 10)
            self.hold(10, 10)
            await self.span(r, 10)
        self.assertIn("005930", self.pos.bought)
        self.assertEqual(self.alerts("[매도 대상 없음]"), [])

    # 거부됐는데 주문가능수량 0 = 이미 매도 주문이 걸려 있음(응답을 못 받은 앞 주문·수동 주문) — 재주문을 멈추고 그 주문을 기다림
    async def testlocked(self):
        r = self.rig(REFUSED, OKAY)
        self.hold(15, 0)
        await self.span(r, 300)
        self.assertEqual(len(self.broker.sold), 1)
        self.assertEqual({c: i["qty"] for c, i in self.pos.selling.items()}, {"005930": 10})
        self.assertEqual(len(self.alerts("[매도 대기]")), 1)
        self.assertEqual(self.alerts("[매도 미체결]"), [])
        self.hold(10, 10)
        await self.span(r, 20)
        self.assertEqual(len(self.broker.sold), 2)

    # 일부만 주문 가능(수동 주문이 몇 주를 묶음)하면 가능한 수량으로 줄여 매도 — 전량을 고집하면 계속 거부
    async def testpartial(self):
        r = self.rig(REFUSED, OKAY)
        self.hold(10, 7)
        await self.span(r, 5)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 7)])

    # 수동으로 일부 판 뒤의 거부 — 추적 수량을 잔고에 맞춰 다시 매도
    async def testshrunk(self):
        r = self.rig(REFUSED, OKAY)
        self.hold(6, 6)
        await self.span(r, 5)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 6)])

    # 보유가 없어도 체결 대기가 남아 있으면 확인을 계속 (마지막 종목 매도 뒤·재기동 복원)
    async def testleftover(self):
        r = self.rig(OKAY)
        self.pos.handoff("005930", 10)
        self.assertEqual(self.pos.bought, {})
        await self.span(r, 31)
        self.assertEqual(self.pos.selling, {})

    # 걸려 있다고 알린 주문이 사라지면 횟수와 관계없이 알림 — 마지막 알림이 실제 상태와 달라지지 않게
    async def testlatevanished(self):
        r = self.rig(REFUSED, OKAY)
        self.hold(10, 0)
        await self.span(r, 60)
        self.assertEqual(len(self.alerts("[매도 대기]")), 1)
        self.hold(10, 10)
        await self.span(r, 20)
        self.assertEqual(len(self.alerts("[매도 실패]")), 2)
        self.assertIn("10주 남음", self.alerts("[매도 실패]")[1])
        self.assertEqual(len(self.alerts("[매도 접수]")), 1)

    # 오래전 비어 보인 기록은 이번 건의 근거가 아님 — 조회가 끊겼으면 처음부터 셈
    async def testoldblip(self):
        r = self.rig(REFUSED)
        self.hold(10, 10)
        await self.span(r, 1)
        self.falling.clear()
        await self.span(r, 574)
        # 실패 기록이 만료되기 직전의 조회에서 두 번 비어 보이고, 만료 뒤로는 조회가 없음
        self.broker.items.clear()
        await self.span(r, 30)
        self.hold(10, 10)
        await self.span(r, 100)
        self.falling.add("005930")
        self.broker.items.clear()
        await self.span(r, 5)
        self.assertIn("005930", self.pos.bought)

    # 앞 종목이 아직 기다릴 때여도 뒤 종목은 같은 조회에서 대조 — 여기서 멈추면 사라진 주문의 재매도가 밀림
    async def testcrowd(self):
        r = self.rig(REFUSED, codes=("고요", "소실", "일부", "대기", "공백", "취소"))
        self.falling = {"소실", "일부"}
        await r.risk()
        for code in ("취소", "대기", "공백"):
            self.pos.handoff(code, 10)
        self.pos.selling = {c: self.pos.selling[c] for c in ("대기", "공백", "취소")}
        self.pos.selling["취소"]["sent"] -= 60
        self.hold(10, 0, "대기")
        self.hold(10, 10, "취소")
        self.hold(10, 7, "일부")
        await r.tally(self.broker.items)
        self.assertEqual({c: i["qty"] for c, i in self.pos.bought.items()}, {"고요": 10, "소실": 10, "일부": 7, "취소": 10})
        self.assertEqual(set(self.pos.selling), {"대기", "공백"})

    # 경보했다는 표식도 저장 — 재기동할 때마다 같은 경보를 되풀이하지 않게
    async def testlatesave(self):
        r = self.rig(OKAY)
        self.hold(10, 0)
        states: list[dict] = []
        self.pos.snap = lambda: states.append(copy.deepcopy(self.pos.selling))
        await self.span(r, 45)
        self.assertTrue(states[-1]["005930"]["late"])


# 매수 체결 확인 — 늦게·나눠 들어온 주식도 다음 5분 스캔을 기다리지 않고 바로 손절 감시에 넣음
class ArrivalTest(SellCase):
    # 다른 보유 없이 100주를 주문해 둔 상태, 매도는 접수되는 대로 체결됨
    def stage(self, *replies) -> RiskMonitor:
        r = self.rig(*(replies or (OKAY,)), codes=())
        accept = self.broker.sale

        async def sale(code: str, qty: int) -> dict:
            reply = await accept(code, qty)
            if reply["success"]:
                self.stock(-qty)
            return reply

        self.broker.sale = sale
        self.pos.order("005930", 100, 67000.0)
        return r

    # 잔고 증감 — 걸린 주문은 없는 상태
    def stock(self, n: int) -> None:
        left = self.broker.items.get("005930", {}).get("qty", 0) + n
        self.hold(left, left)
        if left <= 0:
            self.broker.items.clear()

    # 매도가 접수만 되고 안 팔림 — 수량은 그대로고 주문가능수량만 줆 (self.stock 자리에 넣어 씀)
    def lock(self, n: int) -> None:
        item = self.broker.items["005930"]
        self.hold(item["qty"], item["sellable"] + n)

    def tags(self) -> list[str]:
        return [m.split("]")[0] + "]" for m in self.notifier.msgs]

    # 늦게 들어온 매수 — 다른 보유가 없어도 확인을 이어가 손절 (전엔 다음 5분 스캔까지 손절 감시 밖)
    async def testlate(self):
        r = self.stage()
        await self.span(r, 20)
        self.stock(100)
        await self.span(r, 13)
        self.assertEqual(self.broker.sold, [("005930", 100)])
        self.assertEqual(self.exits[0][:2], ("005930", "stop"))
        await self.span(r, 40)
        self.assertEqual(self.pos.slots(), set())
        self.assertEqual(self.tags(), ["[손절]", "[매도 접수]"])

    # 먼저 보인 주식을 손절로 다 판 뒤에 들어온 나머지도 손절 — 전엔 미추적 보유로 남음
    async def testrest(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 45)
        self.assertEqual((self.broker.sold, self.pos.bought, self.pos.selling), ([("005930", 10)], {}, {}))
        self.stock(90)
        await self.span(r, 13)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 90)])
        self.assertEqual(self.alerts("[매도 실패]"), [])

    # 판 직후 들어온 나머지 — 앞 매도의 남은 주식으로 보고 실패로 알리지 않고, 늦어도 40초대에 전부 매도
    async def testswap(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 5)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.stock(90)
        await self.span(r, 60)
        self.assertEqual(sum(q for _, q in self.broker.sold), 100)
        await self.span(r, 40)
        self.assertEqual((self.pos.slots(), self.broker.items), (set(), {}))
        self.assertEqual(self.alerts("[매도 실패]"), [])

    # 판 10주가 잔고에서 늦게 빠지는 사이 80주가 들어와, 기다리던 90주가 다 온 것처럼 보임 — 매수 대기를 끝내면 마지막 10주가 알림 없이 남음
    async def testlag(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        accept = self.broker.sale

        async def strict(code: str, qty: int) -> dict:
            return await accept(code, qty) if qty <= 80 else REFUSED

        self.broker.sale = strict
        self.stock(10 + 80)
        await self.span(r, 5)
        self.stock(-10)
        await self.span(r, 60)
        self.stock(10)
        await self.span(r, 60)
        self.assertEqual((self.broker.sold, self.broker.items), ([("005930", 10), ("005930", 80), ("005930", 10)], {}))
        self.assertEqual(self.alerts("[매도 실패]"), [])

    # 먼저 낸 매도가 하한가에 걸려 있는 동안 들어온 나머지 — 걸린 몫은 기다리고 새로 들어온 만큼만 매도
    # 합친 주문도 계속 안 팔리면 늘어난 수량으로 다시 알리고, 한 번이라도 미체결을 알렸으면 체결도 알림
    async def testlocked(self):
        for wait, stay, told in ((10, 0, []), (40, 0, [10]), (10, 40, [100]), (40, 40, [10, 100])):
            with self.subTest(wait=wait, stay=stay):
                self.notifier.msgs.clear()
                r = self.stage()
                self.stock(10)
                await self.span(r, 3)
                self.hold(10, 0)
                await self.span(r, wait)
                self.hold(100, 90)
                await self.span(r, 13)
                self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 90)])
                self.assertEqual(self.pos.selling["005930"]["qty"], 100)
                self.assertEqual(self.pos.pending_buys, set())
                self.hold(100, 0)
                await self.span(r, stay)
                self.broker.items.clear()
                await self.span(r, 45)
                self.assertEqual(self.pos.slots(), set())
                self.assertEqual(self.alerts("[매도 실패]"), [])
                self.assertEqual([m.split(" ")[3] for m in self.alerts("[매도 미체결]")], [f"{n}주" for n in told])
                self.assertEqual([m.split(" ")[4] for m in self.alerts("[매도 체결 확인]")], ["100주"] if told else [])

    # 걸린 매도가 있는데 잔고가 오래 비어 보임 — 매도는 체결로 넘겨도 그사이 새로 추적한 매수는 남김 (전엔 함께 지워져 손절 밖)
    async def testblackout(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.falling.clear()
        self.hold(100, 90)
        await self.span(r, 13)
        self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"]), (90, 10))
        self.broker.items.clear()
        await self.span(r, 60)
        self.assertEqual((self.pos.stake("005930"), self.pos.selling), (90, {}))

    # 접수된 매도가 체결 없이 사라짐 — 남은 주식을 새 체결로 착각하지 않고 다시 팔고, 덜 들어온 매수는 계속 기다림
    # (전엔 매수가 다 들어온 줄 알고 대기를 끝내, 진짜 나머지가 손절·장마감 청산에서 빠짐)
    async def testvanish(self):
        r = self.stage()
        self.stock(50)
        await self.span(r, 3)
        self.stock(50)
        await self.span(r, 45)
        self.assertEqual(self.broker.sold, [("005930", 50)] * 2)
        self.assertEqual(self.pos.buying["005930"]["qty"], 50)
        self.assertEqual(len(self.alerts("[매도 실패]")), 1)
        self.stock(50)
        await self.span(r, 60)
        self.assertEqual(self.broker.sold, [("005930", 50)] * 3)
        self.assertEqual((self.pos.slots(), self.broker.items), (set(), {}))
        self.assertEqual(self.alerts("[매도 체결 확인]"), [])

    # 매도가 접수될 때마다 사라짐 — 매수가 덜 들어온 종목도 실패가 이어지는 것으로 세어 알림이 넘치지 않음
    async def testmirage(self):
        r = self.stage()
        self.stock(50)
        for _ in range(600):
            await self.span(r, 1)
            if not self.broker.items:
                self.stock(50)
        self.assertGreater(len(self.broker.sold), 8)
        self.assertEqual(self.pos.buying["005930"]["qty"], 50)
        self.assertEqual(self.alerts("[매도 체결 확인]"), [])
        self.assertLess(len(self.notifier.msgs), 10)

    # 매도 응답을 못 받은 사이 매수가 더 들어옴 — 잠긴 만큼은 그 주문을 기다리고, 새로 들어온 만큼만 추적
    # (전엔 잠긴 몫이 어디에도 안 남아 다음 조회 때 새 체결로 세고, 매수 대기를 먼저 끝냄)
    async def testsilence(self):
        # 앞서 걸려 있던 매도 수량, 응답을 못 받은 매도 수량
        for stuck, lost in ((0, 50), (10, 40)):
            with self.subTest(stuck=stuck):
                self.notifier.msgs.clear()
                self.falling.add("005930")
                r = self.stage(*[OKAY] * bool(stuck), TimeoutError(), OKAY)
                self.stock(stuck or lost)
                await self.span(r, 3)
                if stuck:
                    self.hold(stuck, 0)
                    await self.span(r, 3)
                    self.hold(50, lost)
                    await self.span(r, 12)
                self.assertEqual(self.broker.sold[-1], ("005930", lost))
                self.falling.clear()
                self.hold(80, 30)
                await self.span(r, 25)
                self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"], self.pos.buying["005930"]["qty"]), (30, 50, 20))
                self.assertEqual(len(self.alerts("[매도 대기]")), 1)
                self.hold(50, 50)
                await self.span(r, 60)
                self.assertEqual((self.pos.stake("005930"), self.pos.selling), (50, {}))

    # 응답을 못 받은 매도가 실은 접수돼 일부만 팔림 — 걸린 만큼만 체결 대기로 옮기고 나머지는 계속 감시, 알림도 실제 걸린 수량으로 한 번
    async def testhalf(self):
        # 잔고, 주문 가능 → 추적, 매도 대기, 덜 들어온 매수
        for held, free, expected in ((20, 0, (0, 20, 50)), (50, 20, (20, 30, 50)), (120, 20, (20, 50, 30))):
            with self.subTest(held=held, free=free):
                self.notifier.msgs.clear()
                self.falling.add("005930")
                r = self.stage(TimeoutError(), OKAY)
                self.stock(50)
                await self.span(r, 3)
                self.falling.clear()
                self.hold(held, free)
                await self.span(r, 12)
                self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"], self.pos.buying["005930"]["qty"]), expected)
                self.assertEqual([m.split(" — ")[0] for m in self.alerts("[매도 대기]")], [f"[매도 대기] 종목005930(005930) {expected[1]}주"])

    # 봇이 판 적 없는데 잠긴 주식은 사람이 낸 주문 — 매수가 덜 들어온 종목이어도 추적 그대로
    async def testoutsider(self):
        self.falling.clear()
        r = self.stage()
        self.stock(50)
        await self.span(r, 3)
        self.hold(50, 20)
        await self.span(r, 12)
        self.assertEqual((self.pos.stake("005930"), self.pos.selling), (50, {}))

    # 거부가 이어지는 보유를 팔 수 있는 만큼으로 줄여도 먼저 걸린 매도의 몫은 그대로 — 0으로 저장되면 재시작 뒤 걸린 매도를 끝난 것으로 봄
    async def testshrink(self):
        r = self.stage(OKAY, REFUSED)
        self.stock(50)
        await self.span(r, 3)
        self.assertEqual(self.broker.sold, [("005930", 50)])
        self.hold(50, 0)
        await self.span(r, 3)
        self.hold(80, 30)
        await self.span(r, 13)
        self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"], r.streak("005930") > 0), (30, 50, True))
        self.hold(70, 20)
        await self.span(r, 11)
        self.assertEqual(self.pos.stake("005930"), 20)
        # 재시작하면 매수 대기는 잊음
        self.pos.clearance("005930")
        await self.span(r, 11)
        self.assertEqual({c: i["qty"] for c, i in self.pos.selling.items()}, {"005930": 50})

    # 앞 매도에 가려진 10주 — 한 주씩 더 들어와 매도가 이어져도 30초가 지나면 되돌려 매도
    # (전엔 매도할 때마다 30초를 새로 세어, 매수가 다 들어올 때까지 10분 넘게 손절 밖)
    async def testdrip(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.stock(20)
        for _ in range(8):
            await self.span(r, 20)
            self.stock(1)
        self.assertEqual(self.broker.items["005930"]["qty"], 1)
        self.assertEqual(len(self.alerts("[매도 실패]")), 1)
        self.assertEqual([q for _, q in self.broker.sold][:3], [10, 10, 1])

    # 걸린 매도 두 건 중 하나가 팔리는 사이 새 주식이 들어옴 — 걸린 몫은 계속 기다리고, 안 걸린 몫은 30초 뒤 되돌려 매도
    # (전엔 남은 매도가 끝날 때까지 손절 밖)
    async def testhostage(self):
        r = self.stage()
        self.hold(10, 10)
        self.stock = self.lock
        await self.span(r, 3)
        self.hold(40, 30)
        await self.span(r, 13)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 30)])
        self.hold(50, 20)
        await self.span(r, 60)
        self.assertEqual((sum(q for _, q in self.broker.sold), self.broker.items["005930"]["sellable"]), (60, 0))
        self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"]), (0, 50))

    # 팔린 만큼 똑같이 새로 들어와 뒤이은 매도가 없어도 같음 — 남은 매도 하나가 계속 걸려 있어도 30초 뒤 되돌려 매도
    async def testpair(self):
        r = self.stage()
        self.hold(10, 10)
        self.stock = self.lock
        await self.span(r, 3)
        self.hold(20, 10)
        await self.span(r, 13)
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)
        self.hold(20, 10)
        await self.span(r, 45)
        self.assertEqual((self.broker.sold[2:], self.broker.items["005930"]["sellable"]), ([("005930", 10)], 0))

    # 매수가 다 들어온 뒤에도 같음 — 사라진 매도의 잔량이 다른 걸린 매도에 가려지지 않음
    async def testshadow(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.hold(100, 100)
        self.stock = self.lock
        await self.span(r, 13)
        self.assertEqual((self.broker.sold, self.pos.pending_buys), ([("005930", 10), ("005930", 90)], set()))
        await self.span(r, 40)
        self.assertEqual((self.broker.sold[2:], self.broker.items["005930"]["sellable"]), ([("005930", 10)], 0))

    # 되돌릴 때 방금 판 주식은 빼고 셈 — 잔고에서 아직 안 빠졌을 뿐이라 되돌리면 없는 주식을 다시 주문함
    async def testfresh(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.stock(20)
        await self.span(r, 24)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 10)])
        self.stock(30)
        for _ in range(12):
            if len(self.broker.sold) < 3:
                await self.span(r, 1)
        self.stock(30)
        await self.span(r, 16)
        self.assertEqual(self.broker.sold[2:], [("005930", 30), ("005930", 10)])
        # 되판 주식도 잔고에서 늦게 빠질 수 있음 — 되돌린 뒤엔 30초를 새로 셈
        await self.span(r, 14)
        self.assertEqual(self.broker.sold[4:], [])

    # 빈 잔고 응답 한 번 — 걸려 있는 봇의 매도까지 없어진 걸로 보지 않음
    # (전엔 그 매도를 모르는 매도로 다시 세어 매수 대기가 먼저 끝나고, 마지막에 들어온 주식을 놓침)
    async def testblink(self):
        r = self.stage(OKAY, CONGESTED)
        self.hold(10, 10)
        self.stock = self.lock
        await self.span(r, 3)
        self.hold(90, 80)
        await self.span(r, 13)
        seen, self.broker.items = self.broker.items, {}
        await self.span(r, 11)
        self.broker.items = seen
        await self.span(r, 11)
        self.assertEqual({c: o["qty"] for c, o in self.pos.buying.items()}, {"005930": 10})
        self.assertEqual((self.pos.stake("005930"), self.pos.selling["005930"]["qty"]), (80, 10))
        self.assertEqual(self.alerts("[매도 대기]"), [])

    # 빈 잔고를 본 직후 재시작 — 매도가 끝났다고 믿지 않고 잔고로 다시 확인 (전엔 바로 체결로 넘겨, 그 주문이 사라지면 손절 밖)
    async def testrestored(self):
        r = self.stage()
        self.hold(10, 10)
        self.stock = self.lock
        await self.span(r, 3)
        seen, self.broker.items = self.broker.items, {}
        await self.span(r, 11)
        self.assertEqual(self.pos.selling["005930"]["open"], 0)
        # 재시작하면 매수 대기는 잊음
        self.pos.clearance("005930")
        self.broker.items = seen
        await self.span(r, 11)
        self.assertIn("005930", self.pos.selling)
        self.hold(10, 10)
        await self.span(r, 45)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 10)])

    # 조금씩 이어 들어오는 매수 — 앞 매도에 가려 계속 쌓이지 않음 (전엔 50주까지 쌓이고 최대 110초 밀림)
    # 마지막 조각은 앞 매도의 잔량과 구분이 안 되면 30초 확인 뒤 매도 — 실패로 한 번 알릴 수 있음
    async def testtrickle(self):
        r = self.stage()
        for _ in range(10):
            self.stock(10)
            await self.span(r, 10)
            self.assertLessEqual(self.broker.items.get("005930", {}).get("qty", 0), 30)
        await self.span(r, 36)
        self.assertEqual((sum(q for _, q in self.broker.sold), self.broker.items), (100, {}))
        self.assertLessEqual(len(self.alerts("[매도 실패]")), 1)

    # 매수가 덜 들어온 종목은 매도 2초 뒤 잔고를 다시 봄 — 팔린 걸 먼저 봐 두면 뒤에 들어온 주식을 앞 매도의 잔량과 헷갈리지 않음
    async def testglance(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 5)
        self.stock(40)
        await self.span(r, 60)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 40)])
        self.assertEqual((self.pos.buying["005930"]["qty"], self.pos.selling), (50, {}))
        self.assertEqual(self.alerts("[매도 실패]"), [])

    # 매도 직후 곧바로 일부가 더 들어옴 — 앞 매도의 잔량과 구분이 안 돼 실패로 한 번 알릴 수 있지만, 전부 팔고 대기도 남김
    async def testblur(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 3)
        self.stock(40)
        await self.span(r, 60)
        self.assertEqual(self.broker.sold, [("005930", 10), ("005930", 30), ("005930", 10)])
        self.assertEqual((self.pos.buying["005930"]["qty"], self.broker.items), (60, {}))
        self.stock(50)
        await self.span(r, 60)
        self.assertEqual((sum(q for _, q in self.broker.sold), self.broker.items), (100, {}))
        self.assertEqual(len(self.alerts("[매도 실패]")), 1)
        self.assertIn("걸린 주문 없음 (덜 들어온 매수가 있어 새로 들어온 주식일 수도 있음)", self.alerts("[매도 실패]")[0])

    # 먼저 낸 매도가 다 팔렸으면 다음 매도와 합쳐 세지 않음 — 미체결 알림엔 지금 걸린 수량만
    async def testfinish(self):
        # 뒤의 80주로 매수가 끝나는 경우까지
        for first in (10, 20):
            with self.subTest(first=first):
                r = self.stage()
                self.broker.items.clear()
                self.notifier.msgs.clear()
                self.stock(first)
                await self.span(r, 5)
                self.stock(80)
                await self.span(r, 13)
                self.assertEqual(self.broker.sold, [("005930", first), ("005930", 80)])
                self.hold(80, 0)
                await self.span(r, 45)
                self.assertEqual([m.split(" ")[3] for m in self.alerts("[매도 미체결]")], ["80주"])

    # 판 주식은 다 빠졌고, 새로 들어와 보유 중인 주식 일부가 다른(수동) 매도 주문에 걸림 — 내 매도는 끝난 것으로 봄 (0주 남은 매도를 계속 기다리지 않음)
    async def testaside(self):
        r = self.stage()
        self.stock(10)
        self.stock = self.lock
        await self.span(r, 5)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.falling.clear()
        self.hold(100, 90)
        await self.span(r, 13)
        self.assertEqual((self.pos.bought["005930"]["qty"], self.pos.buying), (90, {}))
        self.hold(90, 85)
        await self.span(r, 45)
        self.assertEqual((self.pos.selling, self.pos.bought["005930"]["qty"]), ({}, 90))
        self.assertEqual(self.alerts("[매도 미체결]"), [])

    # 들어오는 동안의 가격 회복 — 새로 들어온 주식은 팔지 않고 손절가를 붙여 보유
    async def testrebound(self):
        r = self.stage()
        self.stock(10)
        await self.span(r, 5)
        self.falling.clear()
        self.stock(90)
        await self.span(r, 60)
        self.assertEqual(self.broker.sold, [("005930", 10)])
        self.assertEqual((self.pos.bought["005930"]["qty"], self.pos.bought["005930"]["stop_price"]), (90, 67000.0))
        self.assertEqual((self.pos.selling, self.pos.buying), ({}, {}))
        self.assertEqual(self.tags(), ["[손절]", "[매도 접수]"])

    # 덜 들어온 매수보다 많이 남았으면 매도 주문이 사라진 것 — 경보하고 전부 다시 매도, 나머지 매수는 계속 기다림
    async def testexcess(self):
        r = self.rig(OKAY, codes=())
        self.pos.order("005930", 100, 67000.0)
        self.hold(90, 90)
        await self.span(r, 30)
        self.assertEqual(self.broker.sold, [("005930", 90)])
        await self.span(r, 15)
        self.assertEqual(self.broker.sold, [("005930", 90), ("005930", 90)])
        self.assertIn("접수 뒤 90주 남음, 걸린 주문 없음", self.alerts("[매도 실패]")[0])
        self.assertEqual(self.pos.buying["005930"]["qty"], 10)

    # 먼저 낸 매도가 안 끝난 동안 나머지를 따로 추적하면, 경보엔 잔고 전체가 아니라 그 매도에서 남은 수량만 적음
    async def testremainder(self):
        for free, tag, why, kept in ((90, "[매도 미체결]", "잔고 10주 남음", 90), (100, "[매도 실패]", "접수 뒤 10주 남음", 100)):
            with self.subTest(free=free):
                self.notifier.msgs.clear()
                self.falling.add("005930")
                r = self.rig(OKAY, codes=())
                self.pos.order("005930", 100, 67000.0)
                self.hold(10, 10)
                await self.span(r, 3)
                self.assertEqual(self.broker.sold, [("005930", 10)])
                self.falling.clear()
                self.hold(100, free)
                await self.span(r, 40)
                self.assertEqual(len(self.alerts(tag)), 1)
                self.assertIn(why, self.alerts(tag)[0])
                self.assertEqual(self.pos.bought["005930"]["qty"], kept)

    # 팔린 것까지 확인된 매도의 실패 횟수는 지움 — 남아 있으면 나중에 들어온 나머지를 팔 때 손절 알림이 빠짐
    async def testrecount(self):
        r = self.stage(CONGESTED, OKAY)
        self.stock(10)
        await self.span(r, 60)
        self.assertEqual((self.broker.sold, self.pos.selling), ([("005930", 10)] * 2, {}))
        self.stock(90)
        await self.span(r, 13)
        self.assertEqual(self.broker.sold[2:], [("005930", 90)])
        self.assertEqual(len(self.alerts("[손절]")), 2)

    # 늦은 매수 여러 건이 한 번에 확인되면 그 자리에서 주문한 순서대로 모두 알림
    async def testseveral(self):
        r = self.stage()
        self.falling.clear()
        self.pos.order("000660", 100, 67000.0)
        await self.span(r, 45)
        self.hold(100, 100, "000660")
        self.hold(100, 100)
        for _ in range(20):
            if not self.alerts("[매수 체결 확인]"):
                await self.span(r, 1)
        self.assertEqual([m.split(" ")[3] for m in self.alerts("[매수 체결 확인]")], ["종목005930(005930)", "종목000660(000660)"])

    # 30초 안에 다 들어오면 조용히 추적만 시작
    async def testquick(self):
        r = self.stage()
        self.falling.clear()
        await self.span(r, 15)
        self.stock(100)
        await self.span(r, 60)
        self.assertEqual((self.pos.bought["005930"]["qty"], self.pos.pending_buys), (100, set()))
        self.assertEqual(self.notifier.msgs, [])

    # 30초 넘게 안 들어오면 한 번만 경보하고 계속 확인 — 다 들어오면 확인 알림도 한 번
    async def testoverdue(self):
        r = self.stage()
        self.falling.clear()
        self.stock(40)
        await self.span(r, 30)
        self.assertEqual(self.notifier.msgs, [])
        await self.span(r, 300)
        self.assertEqual(self.tags(), ["[매수 미체결]"])
        self.assertIn("종목005930(005930) 60주", self.notifier.msgs[0])
        # 조금씩 들어오는 동안엔 되풀이하지 않음
        self.stock(10)
        await self.span(r, 60)
        self.assertEqual(self.tags(), ["[매수 미체결]"])
        self.stock(50)
        await self.span(r, 60)
        self.assertEqual(self.tags(), ["[매수 미체결]", "[매수 체결 확인]"])
        self.assertIn("종목005930(005930)", self.notifier.msgs[1])

    # 확인 알림 직전에 팔렸어도 매수 확인으로 읽히게 — 매도 상태를 섞어 적지 않음
    async def testwording(self):
        r = self.stage()
        await self.span(r, 45)
        self.stock(100)
        await self.span(r, 20)
        self.assertEqual(self.broker.sold, [("005930", 100)])
        self.assertNotIn("매도", self.alerts("[매수 체결 확인]")[0])

    # 잔고 조회가 계속 실패하면 확인하지 못한다고 한 번 경보 (예외 원문의 계좌번호는 빼고), 풀리면 바로 손절 감시
    async def testoutage(self):
        r = self.stage()

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("inquire-balance?CANO=12345678")

        healthy, self.broker.holdings = self.broker.holdings, down
        with self.assertLogs(level="WARNING"):
            await self.span(r, 100)
        self.assertEqual(self.tags(), ["[매수 체결 미확인]"])
        self.assertIn("잔고 확인 실패(RuntimeError)", self.notifier.msgs[0])
        self.broker.holdings = healthy
        self.stock(100)
        await self.span(r, 33)
        self.assertEqual(self.broker.sold, [("005930", 100)])
        self.assertEqual(len(self.alerts("[매수 체결 확인]")), 1)

    # 다 들어올 때까지만 10초 간격으로 조회
    async def testinterval(self):
        r = self.stage()
        self.falling.clear()
        looks: list[float] = []

        async def counted() -> tuple[dict, dict]:
            looks.append(self.clock.now)
            return self.broker.items, {}

        self.broker.holdings = counted
        await self.span(r, 35)
        self.stock(100)
        await self.span(r, 60)
        self.assertEqual([t - looks[0] for t in looks], [0, 10, 20, 30, 40])


# 장마감 청산 — 한 종목의 오류나 잔고 조회 실패가 나머지 청산을 막지 않음
class ClosingTest(SellCase):
    PAIR = ("005930", "000660")

    # 접수된 종목은 체결 대기로 — 잔고에서 사라질 때까지 끝난 것으로 보지 않음
    async def testaccept(self):
        r = self.rig(OKAY)
        self.hold(10, 10)
        await r.sellpos()
        self.assertEqual(self.pos.bought, {})
        self.assertEqual(set(self.pos.selling), {"005930"})
        self.assertEqual([e[:4] for e in self.exits], [("005930", "eod", 65000, 10)])
        self.broker.items.clear()
        for left in ({"005930"}, {"005930"}, set()):
            self.clock.now += 60
            await r.sellpos()
            self.assertEqual(self.pos.slots(), left)
        self.assertEqual(self.broker.sold, [("005930", 10)])

    # 청산은 60초에 한 번만 조회 — 두 번 비어 보인 걸로 체결로 넘기지 않고, 다시 보이면 또 매도 (넘기면 알림 없이 오버나이트)
    async def testsparse(self):
        r = self.rig(OKAY)
        for seen in (True, False, False, True):
            self.broker.items.clear()
            if seen:
                self.hold(10, 10)
            await r.sellpos()
            self.clock.now += 60
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)

    # 장중 점검 직후의 청산은 캐시에 남은 같은 응답을 볼 수 있음 — 한 번으로 셈
    async def testecho(self):
        r = self.rig(OKAY)
        await r.riskgate()
        for wait, left in ((3, {"005930"}), (60, {"005930"}), (60, set())):
            self.clock.now += wait
            await r.sellpos()
            self.assertEqual(self.pos.slots(), left)

    # 장중에 비어 보인 잔고가 마감 때도 그대로여도 추적 수량으로 매도 — 캐시에 남은 같은 응답일 수 있고, 안 팔면 알림 없이 오버나이트
    async def testvoid(self):
        r = self.rig(REFUSED, OKAY)
        await r.riskgate()
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)
        self.assertEqual(set(self.pos.selling), {"005930"})

    # 이미 팔린 종목의 추적 종료도 주문을 낸 뒤에 판단 — 회차마다 최소 한 번은 팔아 봄
    async def testsold(self):
        r = self.rig(REFUSED)
        for left in ({"005930"}, {"005930"}, {"005930"}, set()):
            await r.sellpos()
            self.assertEqual(self.pos.slots(), left)
            self.clock.now += 60
        self.assertEqual(len(self.broker.sold), 4)
        self.assertEqual(len(self.alerts("[매도 대상 없음]")), 1)

    # 잔고 조회가 실패한 회차는 안 보인 것으로 치지 않음 — 앞뒤로 비어 보여도 처음부터 셈
    async def testoutage(self):
        r = self.rig(OKAY)
        blank = self.broker.holdings

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("down")

        await r.sellpos()
        for lookup, left in ((down, {"005930"}), (blank, {"005930"}), (down, {"005930"}), (blank, {"005930"}), (blank, {"005930"}), (blank, set())):
            self.clock.now += 60
            self.broker.holdings = lookup
            await r.sellpos()
            self.assertEqual(self.pos.slots(), left)

    # 앞 종목의 매도 예외 — 뒤 종목은 그대로 청산하고, 앞 종목은 경보와 함께 보유 유지
    async def testneighbor(self):
        r = self.rig(RuntimeError("url?CANO=12345678"), OKAY, codes=self.PAIR)
        for code in self.PAIR:
            self.hold(10, 10, code)
        await r.sellpos()
        self.assertEqual([c for c, _ in self.broker.sold], list(self.PAIR))
        self.assertEqual(set(self.pos.bought), {"005930"})
        self.assertEqual(set(self.pos.selling), {"000660"})
        self.assertIn("주문 결과 불명", self.alerts("[매도 실패]")[0])
        self.assertNotIn("12345678", "".join(self.notifier.msgs))

    # 잔고 조회 실패 — 경보하고 추적 수량으로라도 매도 (전엔 아무것도 팔지 않고 60초를 보냄)
    async def testlookupfault(self):
        r = self.rig(OKAY, codes=self.PAIR)

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("url?CANO=12345678")

        self.broker.holdings = down
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 10), ("000660", 10)])
        self.assertEqual(len(self.alerts("[장마감 청산 오류]")), 1)
        self.assertNotIn("12345678", "".join(self.notifier.msgs))

    # 덜 들어온 매수가 없으면 시도할 때마다 알림 — 조회가 늦게 실패해 앞 알림과 35초 차이여도 빠뜨리지 않음
    async def testreminder(self):
        r = self.rig(OKAY)

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("down")

        self.broker.holdings = down
        for _ in range(3):
            await r.sellpos()
            self.clock.now += 35
        self.assertEqual(len(self.alerts("[장마감 청산 오류]")), 3)

    # 알림까지 보낼 수 없어도 청산은 진행
    async def testmute(self):
        r = self.rig(OKAY, codes=self.PAIR)

        async def down() -> tuple[dict, dict]:
            raise RuntimeError("down")

        self.broker.holdings, r.notifier = down, FaultyNotifier()
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 10), ("000660", 10)])

    # 대조 코드가 예상 못 한 오류를 내도 매도는 진행 — 회차를 통째로 건너뛰면 오버나이트
    async def testtallyfault(self):
        r = self.rig(OKAY, codes=self.PAIR)

        async def broken(_items: dict) -> None:
            raise KeyError("sent")

        r.tally = broken
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 10), ("000660", 10)])
        self.assertEqual(len(self.alerts("[장마감 청산 오류]")), 1)

    # 현재가를 모르면 손익도 모름 — −100%로 기록하지 않음
    async def testblindprice(self):
        r = self.rig(OKAY)
        await r.sellpos()
        self.assertEqual([(e[0], e[4]) for e in self.exits], [("005930", None)])

    # 평단이 0으로 와도 계산 오류로 뒤 종목 청산이 끊기지 않음
    async def testblindavg(self):
        r = self.rig(OKAY, codes=self.PAIR)
        for code in self.PAIR:
            self.hold(10, 10, code)
            self.broker.items[code]["avg_price"] = self.pos.bought[code]["avg_price"] = 0
        await r.sellpos()
        self.assertEqual([(e[0], e[4]) for e in self.exits], [("005930", None), ("000660", None)])

    # 추적 수량도 잔고도 없는 항목은 0주 주문을 내지 않고 정리
    async def testempty(self):
        r = self.rig(OKAY, codes=self.PAIR)
        self.pos.bought["005930"]["qty"] = 0
        await r.sellpos()
        self.assertEqual((self.broker.sold, self.pos.slots()), ([("000660", 10)], {"000660"}))

    # 장중 손절 주문이 아직 걸려 있으면 다시 내지 않음
    async def testqueued(self):
        r = self.rig(OKAY)
        self.pos.handoff("005930", 10)
        self.hold(10, 0)
        self.clock.now += 60
        await r.sellpos()
        self.assertEqual(self.broker.sold, [])
        self.assertEqual(set(self.pos.selling), {"005930"})

    # 장중 손절 주문이 사라졌으면 같은 청산에서 바로 다시 매도 — 다음 재시도(60초)를 기다리지 않음
    async def testvanished(self):
        r = self.rig(OKAY)
        self.pos.handoff("005930", 10)
        self.hold(4, 4)
        self.clock.now += 60
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 4)])

    # 방금 거부된 종목도 마감 청산은 재시도 간격을 기다리지 않음
    async def testcooldown(self):
        r = self.rig(REFUSED, OKAY)
        self.hold(10, 10)
        await r.risk()
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 10)] * 2)

    # 일부가 수동 주문에 묶여 있으면 가능한 수량만 — 전량 주문은 통째로 거부됨
    async def testpartial(self):
        r = self.rig(OKAY)
        self.hold(10, 7)
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 7)])

    # 추적 수량보다 잔고가 많으면(지연 체결) 잔고 기준으로 청산 — 손익도 바뀐 평단으로
    async def testlatefill(self):
        r = self.rig(OKAY)
        self.hold(12, 12)
        self.broker.items["005930"]["avg_price"] = 50000
        await r.sellpos()
        self.assertEqual(self.broker.sold, [("005930", 12)])
        self.assertEqual([e[4] for e in self.exits], [30.0])

    # 거부가 이어져도 실패 알림은 1·3회째만
    async def testcadence(self):
        r = self.rig(REFUSED)
        self.hold(10, 10)
        for _ in range(5):
            await r.sellpos()
            self.clock.now += 60
        self.assertEqual(len(self.broker.sold), 5)
        self.assertEqual(len(self.alerts("[매도 실패]")), 2)
        self.assertIn("005930", self.pos.bought)


if __name__ == "__main__":
    unittest.main()
