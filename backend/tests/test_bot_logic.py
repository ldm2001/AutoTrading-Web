import asyncio
import contextlib
import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import httpx
from config import settings
import service.trading.bot as bot_module
import service.trading.entryengine as entry_module
import service.trading.journal as journal_module
import service.trading.riskmonitor as risk_module
from service.trading.bot import Bot
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

async def noop(_text: str) -> None:
    return None

class CacheStub:
    redis = None

class QueueStub:
    async def boot(self) -> None:
        return None

class BrokerStub:
    def __init__(self, holdings: dict[str, dict] | None = None) -> None:
        self.cache = CacheStub()
        self._holdings = holdings or {}
        self.sells: list[tuple[str, int]] = []
        self.buys: list[tuple[str, int]] = []
        self.sell_results: dict[str, bool] = {}
        self.buy_delay = 0.0
        self.index_rows: list[dict] = []

    async def cash(self) -> int:
        return 1_000_000

    async def indices(self, stale: bool = True) -> list[dict]:
        return self.index_rows

    async def holdings(self) -> tuple[dict[str, dict], dict]:
        return self._holdings, {
            "scts_evlu_amt": "0",
            "evlu_pfls_smtl_amt": "0",
            "tot_evlu_amt": "0",
        }

    async def raw(self, code: str) -> int:
        return self._holdings.get(code, {}).get("current_price", 0)

    async def purchase(self, code: str, qty: int) -> dict:
        if self.buy_delay:
            import asyncio
            await asyncio.sleep(self.buy_delay)
        self.buys.append((code, qty))
        return {"success": True, "data": {"msg1": "accepted"}}

    async def sale(self, code: str, qty: int) -> dict:
        self.sells.append((code, qty))
        return {"success": self.sell_results.get(code, True)}


# 장중 루프 1회차 시험대 — 손절·스캔은 비우고 장마감 판정에서 끝냄 (시각은 호출 쪽이 clock을 고정)
def oneshot(bot: Bot) -> None:
    async def idle() -> None:
        return None

    async def done(_now: datetime.datetime) -> bool:
        return True

    bot.running = True
    bot.riskgate = idle
    bot.sweep = idle
    bot.closeout = done


class TradingBotLogicTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._original_append = getattr(bot_module, "order_log_append", None)
        if self._original_append:
            bot_module.order_log_append = lambda _entry: None
        self._original_trade_append = getattr(journal_module, "traderec", None)
        if self._original_trade_append:
            journal_module.traderec = lambda _entry: None

    def tearDown(self) -> None:
        if self._original_append:
            bot_module.order_log_append = self._original_append
        if self._original_trade_append:
            journal_module.traderec = self._original_trade_append

    async def testacctholds(self):
        broker = BrokerStub({
            "999999": {
                "code": "999999",
                "name": "수동보유",
                "qty": 3,
                "avg_price": 1000,
                "current_price": 1100,
                "eval_amount": 3300,
                "profit_loss_percent": 10.0,
            }
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])

        await bot.loop()

        self.assertEqual(bot.bought, {})

    async def testsalefault(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "성공", "qty": 2, "avg_price": 1000, "current_price": 1100},
            "222222": {"code": "222222", "name": "실패", "qty": 4, "avg_price": 2000, "current_price": 1900},
            "999999": {"code": "999999", "name": "수동", "qty": 1, "avg_price": 3000, "current_price": 3100},
        })
        broker.sell_results = {"111111": True, "222222": False}
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.bought = {
            "111111": {"name": "성공", "qty": 2, "avg_price": 1000},
            "222222": {"name": "실패", "qty": 4, "avg_price": 2000},
        }

        await bot.sellpos()

        self.assertEqual(broker.sells, [("111111", 2), ("222222", 4)])
        self.assertEqual(list(bot.bought), ["222222"])

    async def testentryfill(self):
        async def buysig(_sym: str, _prediction: object) -> dict:
            return {
                "signal": "buy",
                "score": 90,
                "price": 1000,
                "factors": [],
                "stop_price": 900,
            }

        broker = BrokerStub({
            "111111": {
                "code": "111111",
                "name": "실체결",
                "qty": 7,
                "avg_price": 1200,
                "current_price": 1210,
            }
        })
        bot = Bot(broker, QueueStub(), {"111111": "실체결"}, lambda: ["111111"])
        original_evaluate = entry_module.verdict
        entry_module.verdict = buysig
        try:
            await bot.ent("111111", 10_000)
        finally:
            entry_module.verdict = original_evaluate

        self.assertEqual(broker.buys, [("111111", 10)])
        self.assertEqual(bot.bought["111111"]["avg_price"], 1200)
        self.assertEqual(bot.bought["111111"]["qty"], 7)
        self.assertEqual(bot.bought["111111"]["name"], "실체결")

    async def testinflight(self):
        async def buysig(_sym: str, _prediction: object) -> dict:
            return {
                "signal": "buy",
                "score": 90,
                "price": 1000,
                "factors": [],
                "stop_price": 900,
            }

        broker = BrokerStub()
        broker.buy_delay = 0.01
        bot = Bot(broker, QueueStub(), {"111111": "대기체결"}, lambda: ["111111"])
        original_evaluate = entry_module.verdict
        entry_module.verdict = buysig
        try:
            import asyncio
            await asyncio.gather(
                bot.ent("111111", 10_000),
                bot.ent("111111", 10_000),
            )
        finally:
            entry_module.verdict = original_evaluate

        self.assertEqual(broker.buys, [("111111", 10)])
        self.assertEqual(bot.pendbuys, {"111111"})

    # 국면 게이트가 신규매수를 막아도 대기 매수는 잔고와 재대조 — 건너뛰면 손절·장마감 청산 대상에서 빠짐
    async def testsweeppend(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "대기체결", "qty": 7, "avg_price": 1200, "current_price": 1210},
        })
        broker.index_rows = [{"code": "KOSPI", "change_percent": -2.5}]
        bot = Bot(broker, QueueStub(), {}, lambda: ["222222"])
        bot.notifier.msg = noop
        bot.pendbuys = {"111111"}

        await bot.sweep()

        self.assertIn("111111", bot.bought)
        self.assertEqual(bot.bought["111111"]["qty"], 7)
        self.assertEqual(bot.pendbuys, set())
        self.assertEqual(broker.buys, [])

    # 대기 매수도 보유 한도에 셈 — 결과 불명 주문은 체결됐을 수 있어 bought만 세면 한도를 넘겨 삼
    async def testpendcap(self):
        async def buysig(_sym: str, _prediction: object) -> dict:
            return {"signal": "buy", "score": 90, "price": 1000, "factors": [], "stop_price": 900}

        broker = BrokerStub()
        broker.index_rows = [{"code": "KOSPI", "change_percent": 0.1}]
        bot = Bot(broker, QueueStub(), {}, lambda: ["444444"])
        bot.notifier.msg = noop
        bot.bought = {
            f"10000{i}": {"name": "보유", "qty": 1, "avg_price": 1000}
            for i in range(settings.target_buy_count - 1)
        }
        bot.pendbuys = {"333333"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(entry_module, "verdict", buysig), \
                mock.patch.object(entry_module, "wfin", lambda *_a, **_k: None):
            bot.entries.evals = Path(tmp)
            await bot.sweep()

        self.assertEqual(broker.buys, [])

    # 결과 불명 매수 → 다음 sweep이 잔고와 대조해 체결분을 보유로 편입(손절가 승계), 같은 종목 재매수 없음
    async def testlatefill(self):
        async def buysig(_sym: str, _prediction: object) -> dict:
            return {"signal": "buy", "score": 90, "price": 1000, "factors": [], "stop_price": 900}

        broker = BrokerStub()
        broker.index_rows = [{"code": "KOSPI", "change_percent": 0.1}]
        accepted = broker.purchase

        # 주문은 접수됐는데 응답이 시간 초과
        async def lost(code: str, qty: int) -> dict:
            await accepted(code, qty)
            raise TimeoutError("read timeout")

        broker.purchase = lost
        bot = Bot(broker, QueueStub(), {"111111": "지연"}, lambda: ["111111"])
        bot.notifier.msg = noop
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(entry_module, "verdict", buysig), \
                mock.patch.object(entry_module, "wfin", lambda *_a, **_k: None):
            bot.entries.evals = Path(tmp)
            with self.assertLogs("service.trading.entryengine", level="ERROR"):
                await bot.sweep()
            broker._holdings = {
                "111111": {"code": "111111", "name": "지연", "qty": 330, "avg_price": 1000, "current_price": 1000},
            }
            await bot.sweep()

        self.assertEqual(len(broker.buys), 1)
        self.assertEqual(bot.bought["111111"]["qty"], 330)
        self.assertEqual(bot.bought["111111"]["stop_price"], 900)
        self.assertEqual(bot.pendbuys, set())

    # 장마감 청산 직전 대기 매수 재대조 — 마지막 스캔 뒤 잔고에 반영된 매수분이 오버나이트로 남지 않게
    async def testsellpos(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "지연체결", "qty": 5, "avg_price": 1000, "current_price": 1010},
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.pendbuys = {"111111"}

        await bot.sellpos()

        self.assertEqual(broker.sells, [("111111", 5)])
        self.assertEqual(bot.bought, {})
        self.assertEqual(bot.pendbuys, set())

    # 장마감 매도 실패분은 60초 뒤 재시도 — 1회 시도로 끝내면 실패 종목이 오버나이트
    async def testeodretry(self):
        broker = BrokerStub({
            "222222": {"code": "222222", "name": "실패", "qty": 4, "avg_price": 2000, "current_price": 1900},
        })
        broker.sell_results = {"222222": False}
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.notifier.msg = noop
        bot.bought = {"222222": {"name": "실패", "qty": 4, "avg_price": 2000}}
        day = datetime.datetime(2026, 10, 22)

        await bot.closeout(day.replace(hour=15, minute=15, second=5))
        await bot.closeout(day.replace(hour=15, minute=15, second=30))
        broker.sell_results = {}
        await bot.closeout(day.replace(hour=15, minute=16, second=5))

        self.assertEqual(broker.sells, [("222222", 4), ("222222", 4)])
        self.assertEqual(bot.bought, {})

    # 장마감 청산 중 잔고 조회 예외는 경보 후 재시도 — 루프로 전파되면 15:15 이후라 재시작 없이 종료
    async def testeodfault(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "보유", "qty": 2, "avg_price": 1000, "current_price": 1100},
        })
        healthy = broker.holdings
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("kis down")
            return await healthy()

        broker.holdings = flaky
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.notifier.msg = cap
        bot.bought = {"111111": {"name": "보유", "qty": 2, "avg_price": 1000}}
        day = datetime.datetime(2026, 10, 22)

        with self.assertLogs("service.trading.bot", level="ERROR"):
            await bot.closeout(day.replace(hour=15, minute=15, second=5))
        await bot.closeout(day.replace(hour=15, minute=16, second=5))

        self.assertTrue(any("[장마감 청산 오류]" in m for m in captured))
        self.assertEqual(broker.sells, [("111111", 2)])
        self.assertEqual(bot.bought, {})

    # 장마감 알림이 실패해도(웹소켓 방송 중 접속 변경 등) 청산·재시도·종료 판정은 그대로 — 예외가 루프로 번지면 15:15 이후라 재시작 없이 보유째 오버나이트
    async def testeodmute(self):
        async def down(_text: str) -> None:
            raise RuntimeError("Set changed size during iteration")

        for point in ("start", "fault", "exit"):
            with self.subTest(point=point):
                broker = BrokerStub({
                    "111111": {"code": "111111", "name": "보유", "qty": 2, "avg_price": 1000, "current_price": 1100},
                })
                healthy = broker.holdings
                calls = {"n": 0}

                async def flaky():
                    calls["n"] += 1
                    if point == "fault" and calls["n"] == 1:
                        raise RuntimeError("kis down")
                    return await healthy()

                broker.holdings = flaky
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                bot.notifier.msg = down
                bot.bought = {"111111": {"name": "보유", "qty": 2, "avg_price": 1000}}
                day = datetime.datetime(2026, 10, 22)
                with mock.patch.object(risk_module, "wfout", lambda *_a, **_k: None), \
                        self.assertLogs(level="WARNING"):
                    if point == "exit":
                        done = await bot.closeout(day.replace(hour=15, minute=20, second=1))
                    else:
                        await bot.closeout(day.replace(hour=15, minute=15, second=5))
                        await bot.closeout(day.replace(hour=15, minute=16, second=5))

                if point == "exit":
                    self.assertTrue(done)
                else:
                    self.assertEqual(broker.sells, [("111111", 2)])
                    self.assertEqual(bot.bought, {})

    # 경보엔 예외 종류·상태 코드만 — httpx 상태 오류 문자열엔 요청 URL(CANO=계좌번호 전체)이 들어 있어 디스코드로 새면 안 됨
    async def testcano(self):
        req = httpx.Request("GET", "https://kis.invalid/uapi/domestic-stock/v1/trading/inquire-balance", params={"CANO": "12345678"})

        async def leak(*_a, **_k):
            httpx.Response(500, request=req).raise_for_status()

        tags = {"sweep": "[매수 스캔 건너뜀]", "eod": "[장마감 청산 오류]", "summary": "[시작 요약 실패]"}
        for point, tag in tags.items():
            with self.subTest(point=point):
                broker = BrokerStub()
                broker.index_rows = [{"code": "KOSPI", "change_percent": 0.1}]
                if point == "eod":
                    broker.holdings = leak
                else:
                    broker.cash = leak
                bot = Bot(broker, QueueStub(), {}, lambda: ["111111"])
                captured: list[str] = []

                async def cap(text: str) -> None:
                    captured.append(text)

                bot.notifier.msg = cap
                with self.assertLogs("service.trading.bot", level="WARNING"):
                    await {"sweep": bot.sweep, "eod": bot.eod, "summary": bot.summary}[point]()

                alert = next(m for m in captured if m.startswith(tag))
                self.assertNotIn("12345678", alert)
                self.assertIn("HTTPStatusError 500", alert)

    # 장마감 매도 접수 뒤 기록이 실패해도 그 종목은 보유에서 빼고 다음 종목 계속 — 남으면 60초 뒤 재시도가 같은 종목을 또 팖
    async def testeodrecord(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "첫째", "qty": 2, "avg_price": 1000, "current_price": 1100},
            "222222": {"code": "222222", "name": "둘째", "qty": 4, "avg_price": 2000, "current_price": 1900},
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.notifier.msg = noop
        bot.bought = {
            "111111": {"name": "첫째", "qty": 2, "avg_price": 1000},
            "222222": {"name": "둘째", "qty": 4, "avg_price": 2000},
        }

        def full(_entry: dict) -> None:
            raise OSError("disk full")

        journal_module.traderec = full
        with mock.patch.object(risk_module, "wfout", lambda *_a, **_k: None), \
                self.assertLogs(level="ERROR"):
            first = await bot.eod()
            await bot.eod()

        self.assertTrue(first)
        self.assertEqual(broker.sells, [("111111", 2), ("222222", 4)])
        self.assertEqual(bot.bought, {})

    # 장마감 매도 기록 도중 취소돼도(봇 중지) 접수분은 이미 보유에서 빠짐 — 재기동 뒤 같은 종목 재매도 방지
    async def testeodcancel(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "첫째", "qty": 2, "avg_price": 1000, "current_price": 1100},
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.notifier.msg = noop
        bot.bought = {"111111": {"name": "첫째", "qty": 2, "avg_price": 1000}}

        def cancel(_entry: dict) -> None:
            raise asyncio.CancelledError()

        journal_module.traderec = cancel
        with mock.patch.object(risk_module, "wfout", lambda *_a, **_k: None), \
                self.assertRaises(asyncio.CancelledError):
            await bot.sellpos()

        self.assertEqual(broker.sells, [("111111", 2)])
        self.assertEqual(bot.bought, {})

    # 장중 30분 잔고 점검이 분할·지연 체결 수량·평단을 추적에 반영(손절가 유지) — 스캔이 길어 정각 10초를 넘겨도 거르지 않음
    async def testcheckup(self):
        for stamp in (datetime.datetime(2026, 10, 22, 10, 30, 5), datetime.datetime(2026, 10, 22, 10, 30, 40)):
            with self.subTest(stamp=stamp):
                broker = BrokerStub({
                    "111111": {"code": "111111", "name": "분할", "qty": 100, "avg_price": 1010, "current_price": 1000},
                })
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                captured: list[str] = []

                async def cap(text: str) -> None:
                    captured.append(text)

                bot.msg = cap
                bot.bought = {"111111": {"name": "분할", "qty": 30, "avg_price": 1000, "stop_price": 950}}
                oneshot(bot)
                with mock.patch.object(bot_module, "clock", lambda: stamp):
                    await bot.loop()

                self.assertEqual(bot.bought["111111"]["qty"], 100)
                self.assertEqual(bot.bought["111111"]["avg_price"], 1010)
                self.assertEqual(bot.bought["111111"]["stop_price"], 950)
                # 추적 중인 종목은 미추적 경보 대상 아님
                self.assertFalse([m for m in captured if m.startswith("[잔고 대조]")])

    # 구간 첫 회차엔 잔고 점검이 손절 판단보다 먼저 — 분할 체결 잔량까지 한 번에 손절 (뒤면 추적분만 팔고 잔량은 미추적으로 남음)
    async def testcheckorder(self):
        broker = BrokerStub({
            "111111": {"code": "111111", "name": "분할", "qty": 100, "avg_price": 1010, "current_price": 950},
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.msg = noop
        bot.notifier.msg = noop
        bot.bought = {"111111": {"name": "분할", "qty": 30, "avg_price": 1000, "stop_price": 960}}
        oneshot(bot)
        del bot.riskgate

        async def hit(*_a, **_k):
            return True, -5.9, 950

        with mock.patch.object(bot_module, "clock", lambda: datetime.datetime(2026, 10, 22, 10, 30, 5)), \
                mock.patch.object(risk_module, "stoploss", hit), \
                mock.patch.object(risk_module, "wfout", lambda *_a, **_k: None):
            await bot.loop()

        self.assertEqual(broker.sells, [("111111", 100)])
        self.assertEqual(bot.bought, {})

    # 잔고 점검은 30분 구간당 1회 — 틱마다 도는 루프가 정각 10초 동안 잔고를 거듭 조회하지 않게
    async def testcheckslot(self):
        broker = BrokerStub()
        healthy = broker.holdings
        calls = {"n": 0}

        async def counted():
            calls["n"] += 1
            return await healthy()

        broker.holdings = counted
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.msg = noop
        oneshot(bot)

        # 손절 게이트 자리에서 틱 이벤트를 세워 회차 사이 5초 대기를 건너뜀
        async def tick() -> None:
            bot._tick_event.set()

        rounds = {"n": 0}

        async def third(_now: datetime.datetime) -> bool:
            rounds["n"] += 1
            return rounds["n"] >= 3

        bot.riskgate = tick
        bot.closeout = third
        stamps = iter([
            datetime.datetime(2026, 10, 22, 10, 30, 5),
            datetime.datetime(2026, 10, 22, 10, 30, 7),
            datetime.datetime(2026, 10, 22, 11, 0, 1),
        ])
        with mock.patch.object(bot_module, "clock", lambda: next(stamps)):
            await bot.loop()

        # 시작 요약 1회 + 30분 구간 두 개(10:30, 11:00)
        self.assertEqual(calls["n"], 3)

    # 잔고 점검 실패는 로그만 — 루프 밖으로 번지면 봇 비정상 정지·재시작 동안 손절 공백
    async def testcheckfault(self):
        broker = BrokerStub()
        healthy = broker.holdings
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("kis down")
            return await healthy()

        broker.holdings = flaky
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.msg = noop
        oneshot(bot)
        with mock.patch.object(bot_module, "clock", lambda: datetime.datetime(2026, 10, 22, 10, 30, 5)), \
                self.assertLogs("service.trading.bot", level="WARNING"):
            await bot.loop()

        self.assertEqual(calls["n"], 2)

    # 장중 잔고 점검이 새로 생긴 미추적 보유를 1회 경보 — 기동 때 알린 수동 보유·체결 반영 대기 중인 매수는 알리지 않음
    async def teststray(self):
        manual = {"code": "999999", "name": "수동보유", "qty": 3, "avg_price": 1000, "current_price": 1100}
        broker = BrokerStub({"999999": manual})
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap

        async def quickloop() -> None:
            return None

        bot.loop = quickloop
        # 지난 기동에서 알린 종목 기억 — 재기동 때 비워져야 오늘 새로 생긴 같은 종목도 알림
        bot._strays = {"111111"}
        with mock.patch.object(journal_module, "traderows", lambda: []):
            await bot.boot()
            await bot._task
        del bot.loop

        # 봇 청산 뒤 남은 잔량(분할 체결 뒤 손절 등) + 결과 불명 매수의 체결분
        broker._holdings = {
            "999999": manual,
            "111111": {"code": "111111", "name": "잔량", "qty": 70, "avg_price": 1000, "current_price": 990},
            "222222": {"code": "222222", "name": "대기", "qty": 5, "avg_price": 2000, "current_price": 2000},
        }
        bot.pendbuys = {"222222"}
        oneshot(bot)
        with mock.patch.object(bot_module, "clock", lambda: datetime.datetime(2026, 10, 22, 10, 30, 40)):
            await bot.loop()
            await bot.loop()

        alerts = [m for m in captured if m.startswith("[잔고 대조]")]
        self.assertEqual(len(alerts), 1)
        self.assertIn("잔량(111111)", alerts[0])
        self.assertNotIn("999999", alerts[0])
        self.assertNotIn("222222", alerts[0])

    # 매수 스캔의 조회 실패(대기 매수 재대조의 잔고·예수금)는 경보 후 이번 회차만 건너뜀 — 매수 없음, 경보가 실패해도 예외를 밖으로 내지 않음
    async def testscanfault(self):
        async def buysig(_sym: str, _prediction: object) -> dict:
            return {"signal": "buy", "score": 90, "price": 1000, "factors": [], "stop_price": 900}

        async def down(*_a, **_k):
            raise RuntimeError("kis down")

        for point in ("pend", "cash", "alert"):
            with self.subTest(point=point):
                broker = BrokerStub()
                broker.index_rows = [{"code": "KOSPI", "change_percent": 0.1}]
                if point == "pend":
                    broker.holdings = down
                else:
                    broker.cash = down
                bot = Bot(broker, QueueStub(), {}, lambda: ["111111"])
                bot.notifier.msg = noop
                bot.pendbuys = {"222222"}
                captured: list[str] = []
                failing = point == "alert"

                async def cap(text: str) -> None:
                    if failing:
                        raise RuntimeError("ws send failed")
                    captured.append(text)

                bot.msg = cap
                with tempfile.TemporaryDirectory() as tmp, \
                        mock.patch.object(entry_module, "verdict", buysig), \
                        mock.patch.object(entry_module, "wfin", lambda *_a, **_k: None), \
                        self.assertLogs("service.trading.bot", level="WARNING"):
                    bot.entries.evals = Path(tmp)
                    await bot.sweep()

                self.assertEqual(broker.buys, [])
                if not failing:
                    self.assertEqual(len([m for m in captured if m.startswith("[매수 스캔 건너뜀]")]), 1)

    # 매수 스캔이 예외로 끝나도 루프는 계속 — 다음 회차 손절 감시가 그대로 돎 (루프가 죽으면 30·120·600초 재시작 대기 동안 손절 공백)
    async def testscanloop(self):
        broker = BrokerStub()
        broker.index_rows = [{"code": "KOSPI", "change_percent": 0.1}]
        healthy = broker.cash
        calls = {"n": 0}

        # 기동 요약 조회만 성공, 스캔의 예수금 조회부터 실패
        async def flaky() -> int:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("kis down")
            return await healthy()

        broker.cash = flaky
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        bot.msg = noop
        bot.notifier.msg = noop
        oneshot(bot)
        del bot.sweep
        rounds = {"risk": 0, "close": 0}

        # 손절 게이트 자리 — 회차를 세고 틱 이벤트를 세워 회차 사이 5초 대기를 건너뜀
        async def tick() -> None:
            rounds["risk"] += 1
            bot._tick_event.set()

        async def second(_now: datetime.datetime) -> bool:
            rounds["close"] += 1
            return rounds["close"] >= 2

        bot.riskgate = tick
        bot.closeout = second
        stamps = iter([
            datetime.datetime(2026, 10, 22, 10, 5, 0),
            datetime.datetime(2026, 10, 22, 10, 5, 3),
        ])
        with mock.patch.object(bot_module, "clock", lambda: next(stamps)), \
                self.assertLogs("service.trading.bot", level="WARNING"):
            await bot.loop()

        self.assertEqual(calls["n"], 2)
        self.assertEqual(rounds["risk"], 2)

    # 기동 요약(잔고·예수금 안내)이 실패해도 경보만 — 루프 밖으로 번지면 장 시작 전 기동은 재시작 없이 그날 정지, 장중 재기동은 재시작 횟수만 소진
    async def testsummaryfault(self):
        async def down(*_a, **_k):
            raise RuntimeError("kis down")

        for point in ("cash", "holdings", "send"):
            with self.subTest(point=point):
                broker = BrokerStub()
                if point == "cash":
                    broker.cash = down
                elif point == "holdings":
                    broker.holdings = down
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                captured: list[str] = []
                failing = point == "send"

                async def cap(text: str) -> None:
                    if failing:
                        raise RuntimeError("ws send failed")
                    captured.append(text)

                bot.msg = cap
                oneshot(bot)
                rounds = {"risk": 0}

                async def counted() -> None:
                    rounds["risk"] += 1

                bot.riskgate = counted
                with mock.patch.object(bot_module, "clock", lambda: datetime.datetime(2026, 10, 22, 10, 31, 5)), \
                        self.assertLogs("service.trading.bot", level="WARNING"):
                    await bot.loop()

                self.assertEqual(rounds["risk"], 1)
                if not failing:
                    self.assertEqual(len([m for m in captured if m.startswith("[시작 요약 실패]")]), 1)

    # 15:20 이후 잔여(보유·대기) 있으면 오버나이트 경보 후 종료 — 무경보면 다음 날 복원 대조로만 인지
    async def testleftover(self):
        bot = Bot(BrokerStub(), QueueStub(), {}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.notifier.msg = cap
        bot.bought = {"222222": {"name": "실패", "qty": 4, "avg_price": 2000}}
        bot.pendbuys = {"333333"}

        done = await bot.closeout(datetime.datetime(2026, 10, 22, 15, 20, 1))

        self.assertTrue(done)
        alert = next(m for m in captured if "[장마감 청산 미완료]" in m)
        self.assertIn("222222", alert)
        self.assertIn("333333", alert)

    async def testbootorphan(self):
        broker = BrokerStub({
            "999999": {
                "code": "999999",
                "name": "수동보유",
                "qty": 3,
                "avg_price": 1000,
                "current_price": 1100,
            }
        })
        bot = Bot(broker, QueueStub(), {}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap

        # 즉시 종료 loop — start가 띄우는 run 태스크를 바로 끝냄
        async def quickloop() -> None:
            return None

        bot.loop = quickloop

        original_rows = journal_module.traderows
        journal_module.traderows = lambda: []
        try:
            await bot.boot()
            await bot._task
        finally:
            journal_module.traderows = original_rows

        self.assertTrue(any("미추적" in m and "수동보유(999999)" in m for m in captured))

    # 서버가 봇 꺼진 채 뜨면 보유 종목 경보 — 이 상태에선 손절·익절·장마감 청산이 돌지 않음 (이름이 비면 종목명 사전으로)
    async def testidle(self):
        broker = BrokerStub({
            "999999": {"code": "999999", "name": "수동보유", "qty": 3, "avg_price": 1000, "current_price": 1100},
            "888888": {"code": "888888", "name": "", "qty": 1, "avg_price": 500, "current_price": 500},
        })
        bot = Bot(broker, QueueStub(), {"888888": "사전이름"}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap
        await bot.standby()

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].startswith("[봇 꺼진 채 기동]"))
        self.assertIn("2종목", captured[0])
        self.assertIn("수동보유(999999)", captured[0])
        self.assertIn("사전이름(888888)", captured[0])

    # 보유가 없으면 조용히 — 재기동마다 빈 경보가 쌓이면 진짜 경보가 묻힘
    async def testflat(self):
        bot = Bot(BrokerStub(), QueueStub(), {}, lambda: [])
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap
        await bot.standby()

        self.assertEqual(captured, [])

    # 잔고 조회 실패·KIS 인증 실패면 '확인 못 함' 경보 — 조용히 넘기면 보유가 있어도 아무도 모름, 인증 실패 땐 토큰 재요청 없이
    # httpx 상태 오류 문자열엔 요청 URL(CANO=계좌번호 전체)이 들어 있음 — 디스코드로는 오류 종류·상태 코드만
    async def testblind(self):
        req = httpx.Request("GET", "https://kis.invalid/uapi/domestic-stock/v1/trading/inquire-balance", params={"CANO": "12345678"})
        for ready in (True, False):
            with self.subTest(ready=ready):
                broker = BrokerStub()
                calls = {"n": 0}

                async def down() -> tuple[dict[str, dict], dict]:
                    calls["n"] += 1
                    httpx.Response(500, request=req).raise_for_status()
                    return {}, {}

                broker.holdings = down
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                captured: list[str] = []

                async def cap(text: str) -> None:
                    captured.append(text)

                bot.msg = cap
                watch = self.assertLogs("service.trading.bot", level="WARNING") if ready else contextlib.nullcontext()
                with watch:
                    await bot.standby(ready)

                self.assertEqual(len(captured), 1)
                self.assertTrue(captured[0].startswith("[기동 점검 실패]"))
                self.assertIn("봇 꺼짐", captured[0])
                self.assertNotIn("12345678", captured[0])
                self.assertEqual(calls["n"], 1 if ready else 0)
                if ready:
                    self.assertIn("HTTPStatusError 500", captured[0])

    # 봇이 이미 켜졌거나 조회 중에 켜지면 경보 없음 — 켜진 봇은 boot()의 복원 대조가 맡아 '봇 꺼짐' 경보는 오보
    async def testbusy(self):
        manual = {"code": "999999", "name": "수동보유", "qty": 3, "avg_price": 1000, "current_price": 1100}
        for point in ("before", "during", "fault"):
            with self.subTest(point=point):
                broker = BrokerStub({"999999": manual})
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                calls = {"n": 0}
                held = broker.holdings

                async def racing() -> tuple[dict[str, dict], dict]:
                    calls["n"] += 1
                    bot.running = True
                    if point == "fault":
                        raise RuntimeError("kis down")
                    return await held()

                broker.holdings = racing
                captured: list[str] = []

                async def cap(text: str) -> None:
                    captured.append(text)

                bot.msg = cap
                if point == "before":
                    bot.running = True
                watch = self.assertLogs("service.trading.bot", level="WARNING") if point == "fault" else contextlib.nullcontext()
                with watch:
                    await bot.standby()

                self.assertEqual(captured, [])
                self.assertEqual(calls["n"], 0 if point == "before" else 1)

    # 경보 전송이 실패해도 예외가 기동 쪽으로 번지지 않음 — 로그만
    async def testmute(self):
        manual = {"code": "999999", "name": "수동보유", "qty": 3, "avg_price": 1000, "current_price": 1100}

        async def down() -> tuple[dict[str, dict], dict]:
            raise RuntimeError("kis down")

        async def broken(_text: str) -> None:
            raise RuntimeError("ws send failed")

        for point in ("held", "fault", "auth"):
            with self.subTest(point=point):
                broker = BrokerStub({"999999": manual})
                if point == "fault":
                    broker.holdings = down
                bot = Bot(broker, QueueStub(), {}, lambda: [])
                bot.msg = broken
                with self.assertLogs("service.trading.bot", level="WARNING") as logs:
                    await bot.standby(point != "auth")

                self.assertTrue(any("Alert failed" in line for line in logs.output))

if __name__ == "__main__":
    unittest.main()
