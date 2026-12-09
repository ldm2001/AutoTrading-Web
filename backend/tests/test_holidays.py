import os
import sys
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.ai.predict as predict_module
import service.market.holidays as holidays_module
import service.trading.bot as bot_module
import service.trading.journal as journal_module
from config import settings
from service.market.holidays import mkt
from service.trading.bot import Bot
from tests.test_gate import poolstub


class MktTest(unittest.TestCase):
    # 주말은 휴장
    def testweekend(self):
        self.assertFalse(mkt(date(2026, 7, 11)))
        self.assertFalse(mkt(date(2026, 7, 12)))

    # 등록된 휴장일 — 대체공휴일(광복절 8/17, 개천절 10/5)과 연말휴장 포함
    def testholidays(self):
        for month, day in ((1, 1), (2, 17), (5, 1), (8, 17), (10, 5), (12, 31)):
            self.assertFalse(mkt(date(2026, month, day)), (month, day))

    # M-07 — 2026 지방선거(6/3)·제헌절(7/17) 휴장
    def testextra(self):
        self.assertFalse(mkt(date(2026, 6, 3)))
        self.assertFalse(mkt(date(2026, 7, 17)))

    # 평일 개장일
    def testweekday(self):
        self.assertTrue(mkt(date(2026, 7, 10)))
        self.assertTrue(mkt(date(2026, 9, 23)))

    # 등록된 휴장일은 모두 실재하는 평일 (오타 방지 — 주말·없는 날짜면 실패)
    def testregistered(self):
        for year, days in holidays_module._KRX_HOLIDAYS.items():
            for month, day in days:
                self.assertLess(date(year, month, day).weekday(), 5, (year, month, day))

    # 미등록 연도는 주말만 체크 + 최초 1회만 경고
    def testunregyear(self):
        holidays_module._warned_years.clear()
        with self.assertLogs(holidays_module.logger, level="WARNING"):
            self.assertTrue(mkt(date(2028, 7, 3)))
        with self.assertNoLogs(holidays_module.logger, level="WARNING"):
            self.assertTrue(mkt(date(2028, 7, 4)))

    # 미등록 연도의 평일은 개장 유지 (휴장 간주로 바꾸면 손절 감시가 선다), 주말은 휴장
    def testunregday(self):
        self.assertTrue(mkt(date(2099, 1, 1)))
        self.assertFalse(mkt(date(2099, 1, 3)))

    # 미등록 연도 — 올해, 12월이면 내년까지 (2027 등록 완료 → 2028부터 미등록)
    def testunregyears(self):
        unregistered = holidays_module.unregistered
        self.assertEqual(unregistered(date(2026, 11, 23)), [])
        self.assertEqual(unregistered(date(2026, 12, 1)), [])
        self.assertEqual(unregistered(date(2027, 1, 4)), [])
        self.assertEqual(unregistered(date(2027, 12, 1)), [2028])
        self.assertEqual(unregistered(date(2028, 1, 4)), [2028])

    # 2027년 주요 휴장일 (설 대체·노동절 대체·제헌절 대체·추석·연말)
    def test2027(self):
        for month, day in ((1, 1), (2, 8), (2, 9), (5, 3), (7, 19), (9, 15), (12, 27), (12, 31)):
            self.assertFalse(mkt(date(2027, month, day)), (month, day))
        self.assertTrue(mkt(date(2027, 5, 4)))

    # 날짜를 주지 않으면 한국 시각의 오늘 (토요일 01:00은 휴장, 월요일 01:00은 개장)
    def testtoday(self):
        for at, want in ((datetime(2026, 12, 5, 1, 0), False), (datetime(2026, 12, 7, 1, 0), True)):
            with self.subTest(at=at), mock.patch.object(holidays_module, "clock", lambda at=at: at):
                self.assertIs(mkt(), want)


# B — 지금 한국 시각: 실행 환경(컨테이너)의 시간대와 무관하게 KST, tz 없는(naive) 값
class ClockTest(unittest.TestCase):
    # 프로세스 시간대를 UTC로 바꿔도 UTC보다 9시간 앞 — 형식은 tz 없는 값 그대로 (기존 시각 비교·기록과 섞어 쓸 수 있게)
    def testzone(self):
        if not hasattr(time, "tzset"):
            self.skipTest("tzset 없음")
        try:
            with mock.patch.dict(os.environ, {"TZ": "UTC"}):
                time.tzset()
                got = holidays_module.clock()
                utc = datetime.now(timezone.utc).replace(tzinfo=None)
        finally:
            # 환경변수는 위 블록이 되돌림 — 프로세스 시간대도 다시 읽어 원래대로
            time.tzset()
        self.assertIsNone(got.tzinfo)
        self.assertAlmostEqual((got - utc).total_seconds(), 9 * 3600, delta=5)


# S-07 — 가장 최근 확정 거래일(개장일 15:30 이후면 오늘, 아니면 직전 개장일)과 다음 개장일
class LastdayTest(unittest.TestCase):
    # (지금, 기대 확정 거래일) — 15:30 경계는 settled()와 같음
    def testtable(self):
        cases = [
            (datetime(2026, 11, 20, 16, 0), date(2026, 11, 20)),       # 금 장 마감 후 → 오늘
            (datetime(2026, 11, 24, 10, 0), date(2026, 11, 23)),       # 화 장중 → 월
            (datetime(2026, 11, 24, 15, 30), date(2026, 11, 24)),      # 15:30 정각 → 오늘
            (datetime(2026, 11, 24, 15, 29, 59), date(2026, 11, 23)),  # 15:30 직전 → 월
            (datetime(2026, 11, 22, 12, 0), date(2026, 11, 20)),       # 일요일 → 금
            (datetime(2026, 10, 6, 10, 0), date(2026, 10, 2)),         # 화 장중, 월 10/5 휴장 → 금
            (datetime(2026, 12, 25, 16, 0), date(2026, 12, 24)),       # 휴장일은 마감 후에도 직전 개장일
        ]
        for now, want in cases:
            with self.subTest(now=now):
                self.assertEqual(holidays_module.lastday(now), want)

    # 다음 개장일 — 주말·휴장일을 건너뜀
    def testnext(self):
        cases = [
            (date(2026, 11, 20), date(2026, 11, 23)),  # 금 → 월
            (date(2026, 11, 23), date(2026, 11, 24)),  # 월 → 화
            (date(2026, 10, 2), date(2026, 10, 6)),    # 금 → 월 10/5 휴장 → 화
            (date(2026, 12, 24), date(2026, 12, 28)),  # 목 → 성탄절·주말 → 월
        ]
        for day, want in cases:
            with self.subTest(day=day):
                self.assertEqual(holidays_module.nextday(day), want)


# 틱 큐 스텁 — boot만 노출
class QueueStub:
    async def boot(self) -> None:
        return None


# Redis 없는 캐시 스텁
class CacheStub:
    redis = None


# 최소 broker 스텁 — loop 진입용 잔고 조회만
class BrokerStub:
    def __init__(self) -> None:
        self.cache = CacheStub()

    async def cash(self) -> int:
        return 0

    async def holdings(self) -> tuple[dict, dict]:
        return {}, {"scts_evlu_amt": "0", "evlu_pfls_smtl_amt": "0", "tot_evlu_amt": "0"}


# M-07 — 휴장일 미등록 경보: 기동 시·날짜가 바뀐 뒤 1회, 같은 날 중복 없음, 경보 실패가 기동을 깨지 않음
class CalendarAlertTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[str] = []
        self.fail_alert = False
        self._rows = journal_module.traderows
        journal_module.traderows = lambda: []
        self.bot = Bot(BrokerStub(), QueueStub(), {}, lambda: [])
        self.bot.msg = self.cap

        # 즉시 종료 loop — boot가 띄우는 supervisor 태스크를 바로 끝냄
        async def quickloop() -> None:
            return None

        self.quickloop = quickloop

    def tearDown(self) -> None:
        journal_module.traderows = self._rows

    # msg 캡처 — fail_alert면 경보 문구에서만 예외
    async def cap(self, text: str) -> None:
        if self.fail_alert and "[휴장일 미등록]" in text:
            raise RuntimeError("discord down")
        self.sent.append(text)

    def alerts(self) -> list[str]:
        return [m for m in self.sent if "[휴장일 미등록]" in m]

    # boot → 자연 종료 1회
    async def cycle(self) -> None:
        self.bot.loop = self.quickloop
        await self.bot.boot()
        await self.bot._task

    # 미등록이면 기동 시 1회, 같은 날 재기동에는 다시 보내지 않음
    async def testbootalert(self):
        with mock.patch.object(bot_module, "unregistered", lambda _d: [2027]):
            await self.cycle()
            await self.cycle()
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("2027년", self.alerts()[0])

    # 등록돼 있으면 경보 없음
    async def testnoalert(self):
        with mock.patch.object(bot_module, "unregistered", lambda _d: []):
            await self.cycle()
        self.assertEqual(self.alerts(), [])

    # loop도 날짜 기준으로 1회 — 기동 없이 loop만 두 번 돌아도 1건 (mkt 호출 동작은 그대로: False면 종료 문구)
    async def testloopalert(self):
        self.bot.running = True
        with mock.patch.object(bot_module, "unregistered", lambda _d: [2027]), \
                mock.patch.object(bot_module, "mkt", lambda _d: False):
            await self.bot.loop()
            await self.bot.loop()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(sum("주말/휴장일이므로" in m for m in self.sent), 2)

    # 날짜가 바뀐 뒤 첫 호출에 다시 1회
    async def testnextday(self):
        with mock.patch.object(bot_module, "unregistered", lambda d: [d.year + 1]):
            await self.bot.calendar(date(2026, 12, 1))
            await self.bot.calendar(date(2026, 12, 1))
            await self.bot.calendar(date(2026, 12, 2))
        self.assertEqual(len(self.alerts()), 2)

    # notifier 예외에도 기동 계속 (시작 문구까지 나감)
    async def testalertfault(self):
        self.fail_alert = True
        with mock.patch.object(bot_module, "unregistered", lambda _d: [2027]):
            await self.cycle()
        self.assertTrue(any("자동매매 시작" in m for m in self.sent))

    # 판정 함수 예외에도 기동 계속
    async def testprobefault(self):
        def boom(_d):
            raise RuntimeError("table broken")

        with mock.patch.object(bot_module, "unregistered", boom):
            await self.cycle()
        self.assertTrue(any("자동매매 시작" in m for m in self.sent))

    # A-6 — 기동 때 프리워밍도 같은 조건: 검증 전 공용 모델이면 예약 없음, 검증됐으면 캐시에 없는 종목 예약
    async def testbootwarm(self):
        for label, bundle, want in (("검증 전", poolstub(validated=False), []),
                                    ("검증됨", poolstub(), ["005930", "000660"])):
            with self.subTest(label):
                warmed: list[str] = []
                self.bot = Bot(BrokerStub(), QueueStub(), {}, lambda: ["005930", "000660"])
                self.bot.msg = self.cap
                with mock.patch.object(settings, "use_prediction", True), \
                        mock.patch.object(bot_module, "mkt", lambda _d: True), \
                        mock.patch.object(predict_module.predictor, "bundle", lambda: bundle), \
                        mock.patch.object(predict_module.predictor, "cached", lambda _s: None), \
                        mock.patch.object(predict_module.predictor, "warmup", warmed.append):
                    await self.cycle()
                self.assertEqual(warmed, want)


# A-6 — 예측 프리워밍: 플래그 True·개장일·검증된 공용 모델일 때만, 예약을 끝낸 날만 "했다"고 기록 (실패는 10분 뒤 다시)
class WarmupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.warmed: list[str] = []
        self.probes = 0
        self.baseline()
        self.bot = Bot(BrokerStub(), QueueStub(), {}, self.symbols)
        for p in (
            mock.patch.object(settings, "use_prediction", True),
            mock.patch.object(predict_module.predictor, "bundle", self.pool),
            mock.patch.object(predict_module.predictor, "cached", self.lookup),
            mock.patch.object(predict_module.predictor, "warmup", self.warmed.append),
        ):
            p.start()
            self.addCleanup(p.stop)

    # 고장 없는 상태 — 검증된 공용 모델, 빈 캐시, 워치리스트 2종목
    def baseline(self) -> None:
        self.bundle: object = poolstub()
        self.listing: object = ["005930", "000660"]
        self.cache: dict[str, dict] = {}
        self.faults: dict[str, Exception] = {}

    # 지금 읽힌 공용 모델 (self.bundle이 예외면 확인 실패)
    def pool(self):
        self.probes += 1
        if isinstance(self.bundle, Exception):
            raise self.bundle
        return self.bundle

    # 워치리스트 (self.listing이 예외면 조회 실패)
    def symbols(self) -> list[str]:
        if isinstance(self.listing, Exception):
            raise self.listing
        return list(self.listing)

    # 캐시 조회 (self.faults에 든 종목은 조회 실패)
    def lookup(self, sym: str):
        if sym in self.faults:
            raise self.faults[sym]
        return self.cache.get(sym)

    # 플래그 False면 아무것도 하지 않음 — 공용 모델도 읽지 않음
    def testflag(self):
        with mock.patch.object(settings, "use_prediction", False):
            self.bot.warmpred(datetime(2026, 11, 30, 8, 50))
        self.assertEqual((self.warmed, self.probes), ([], 0))

    # 개장일 하루 1회 — 캐시에 없는 종목만 예약, 같은 날 다시 불려도 그대로, 다음 개장일에 다시
    def testdaily(self):
        self.cache["000660"] = {"ok": 1}
        for now in (datetime(2026, 11, 30, 8, 50), datetime(2026, 11, 30, 8, 50, 5), datetime(2026, 11, 30, 13, 0)):
            self.bot.warmpred(now)
        self.assertEqual(self.warmed, ["005930"])
        self.bot.warmpred(datetime(2026, 12, 1, 8, 50))
        self.assertEqual(self.warmed, ["005930", "005930"])

    # 주말·휴장일에는 예약하지 않음 (일요일, 성탄절)
    def testholiday(self):
        for now in (datetime(2026, 11, 29, 10, 0), datetime(2026, 12, 25, 8, 50)):
            with self.subTest(now=now):
                self.bot.warmpred(now)
                self.assertEqual(self.warmed, [])

    # 매매에 쓸 수 없는 공용 모델(없음·검증 전·사양 다름)이면 예약하지 않음 — 못 쓰는 종목별 즉석 학습을 줄줄이 돌리지 않음
    # 닫힌 건 실패가 아님: "했다"고 기록하지도 미루지도 않아, 검증된 모델이 읽히면 같은 날에도 바로 예약
    def testpool(self):
        cases = {
            "없음": None,
            "검증 전": poolstub(validated=False),
            "검증 문자열": poolstub(validated="true"),
            "메타 없음": {"model": None, "stats": {}},
            "사양 다름": poolstub(version="v1-000000000000"),
        }
        now = datetime(2026, 11, 30, 8, 50)
        for label, bundle in cases.items():
            with self.subTest(label):
                self.bundle = bundle
                with self.assertNoLogs(bot_module.logger, level="WARNING"):
                    self.bot.warmpred(now)
                self.assertEqual(self.warmed, [])
        self.bundle = poolstub()
        self.bot.warmpred(now + timedelta(seconds=5))
        self.assertEqual(self.warmed, ["005930", "000660"])

    # 예약 도중 실패(캐시 조회·워치리스트·공용 모델 확인 예외)는 경고만 — 그날을 "했다"고 기록하지 않고 10분 뒤 다시 시도
    def testfault(self):
        t0 = datetime(2026, 11, 30, 8, 40)
        cases = (
            ("캐시 조회", "cache down", lambda: self.faults.update({"005930": RuntimeError("cache down")})),
            ("워치리스트", "watchlist broken", lambda: setattr(self, "listing", RuntimeError("watchlist broken"))),
            ("공용 모델 확인", "disk gone", lambda: setattr(self, "bundle", RuntimeError("disk gone"))),
        )
        for label, word, fault in cases:
            with self.subTest(label):
                self.warmed.clear()
                self.baseline()
                self.bot = Bot(BrokerStub(), QueueStub(), {}, self.symbols)
                fault()
                with self.assertLogs(bot_module.logger, level="WARNING") as logs:
                    self.bot.warmpred(t0)
                self.assertTrue(any(word in m for m in logs.output), logs.output)
                self.assertEqual(self.warmed, [])
                # 루프가 5초 뒤 다시 불러도 같은 경고를 쏟아내지 않음
                with self.assertNoLogs(bot_module.logger, level="WARNING"):
                    self.bot.warmpred(t0 + timedelta(seconds=5))
                # 고장이 풀려도 10분이 되기 전에는 다시 하지 않음
                self.baseline()
                self.bot.warmpred(t0 + timedelta(minutes=9, seconds=59))
                self.assertEqual(self.warmed, [])
                # 10분 뒤 다시 시도 → 예약, 그 뒤로는 그날 다시 하지 않음
                self.bot.warmpred(t0 + timedelta(minutes=10))
                self.bot.warmpred(t0 + timedelta(minutes=20))
                self.assertEqual(self.warmed, ["005930", "000660"])

    # 고장이 이어지면 10분마다 한 번씩만 다시 시도·경고 (25분 동안 5초마다 불려도 3번)
    def testcadence(self):
        t0 = datetime(2026, 11, 30, 8, 40)
        self.faults["005930"] = RuntimeError("cache down")
        with self.assertLogs(bot_module.logger, level="WARNING") as logs:
            for sec in range(0, 25 * 60, 5):
                self.bot.warmpred(t0 + timedelta(seconds=sec))
        self.assertEqual(len(logs.output), 3, logs.output)
        self.assertEqual(self.warmed, [])

    # 일부만 예약하고 실패하면 다음 시도에 처음부터 다시 (진행 중·최근 실패 종목은 warmup이 스스로 건너뜀)
    def testpartial(self):
        t0 = datetime(2026, 11, 30, 8, 40)
        self.faults["000660"] = RuntimeError("cache down")
        with self.assertLogs(bot_module.logger, level="WARNING"):
            self.bot.warmpred(t0)
        self.assertEqual(self.warmed, ["005930"])
        self.baseline()
        self.bot.warmpred(t0 + timedelta(minutes=10))
        self.assertEqual(self.warmed, ["005930", "005930", "000660"])


# B — 봇의 시각은 한국 시각(clock) 하나: 기동·장중 판정·메인 루프가 같은 시계를 봄
class BotClockTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[str] = []
        self.warmed: list[str] = []
        for p in (
            mock.patch.object(journal_module, "traderows", lambda: []),
            mock.patch.object(settings, "use_prediction", True),
            mock.patch.object(predict_module.predictor, "bundle", poolstub),
            mock.patch.object(predict_module.predictor, "cached", lambda _s: None),
            mock.patch.object(predict_module.predictor, "warmup", self.warmed.append),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def cap(self, text: str) -> None:
        self.sent.append(text)

    # 워치리스트 2종목짜리 새 봇 — 알림은 캡처
    def robot(self) -> Bot:
        bot = Bot(BrokerStub(), QueueStub(), {}, lambda: ["005930", "000660"])
        bot.msg = self.cap
        return bot

    # 메인 루프 한 바퀴 — 청산 판정(closeout)을 받은 시각을 남기고 끝내는 스텁으로 바꿔 돌림, 스캔·손절 감시 횟수도 셈
    async def lap(self, at: datetime) -> dict:
        seen: dict = {"closed": [], "sweeps": 0, "risks": 0}

        async def closeout(now: datetime) -> bool:
            seen["closed"].append(now)
            return True

        async def sweep() -> None:
            seen["sweeps"] += 1

        async def riskgate() -> None:
            seen["risks"] += 1

        bot = self.robot()
        bot.closeout, bot.sweep, bot.riskgate = closeout, sweep, riskgate
        bot.running = True
        with mock.patch.object(bot_module, "clock", lambda: at):
            await bot.loop()
        return seen

    # 장중 판정 — 한국 시각으로 개장일 09:05 이상 15:15 미만
    def testhours(self):
        cases = (
            (datetime(2026, 12, 7, 9, 4, 59), False),
            (datetime(2026, 12, 7, 9, 5), True),
            (datetime(2026, 12, 7, 12, 0), True),
            (datetime(2026, 12, 7, 15, 14, 59), True),
            (datetime(2026, 12, 7, 15, 15), False),
            (datetime(2026, 12, 5, 12, 0), False),   # 토요일
            (datetime(2026, 12, 25, 12, 0), False),  # 성탄절
        )
        bot = self.robot()
        for at, want in cases:
            with self.subTest(at=at), mock.patch.object(bot_module, "clock", lambda at=at: at):
                self.assertIs(bot.hours(), want)

    # 기동 — 휴장일 미등록 검사와 프리워밍이 한국 시각의 날짜로 돈다 (성탄절엔 예약 없음, 그 전날엔 예약)
    async def testboot(self):
        async def quickloop() -> None:
            return None

        cases = ((datetime(2026, 12, 25, 8, 50), []), (datetime(2026, 12, 24, 8, 50), ["005930", "000660"]))
        for at, want in cases:
            with self.subTest(at=at):
                self.warmed.clear()
                days: list[date] = []
                bot = self.robot()
                bot.loop = quickloop
                with mock.patch.object(bot_module, "clock", lambda at=at: at), \
                        mock.patch.object(bot_module, "unregistered", lambda d: days.append(d) or []):
                    await bot.boot()
                    await bot._task
                self.assertEqual(days, [at.date()])
                self.assertEqual(self.warmed, want)

    # 장중(10:00) — 루프가 쓰는 시각 = 한국 시각, 손절 감시·매수 스캔 1회씩, 개장일 첫 회차에 프리워밍 예약
    async def testloop(self):
        at = datetime(2026, 12, 7, 10, 0)
        seen = await self.lap(at)
        self.assertEqual(seen, {"closed": [at], "sweeps": 1, "risks": 1})
        self.assertEqual(self.warmed, ["005930", "000660"])

    # 장 시작 전(08:50) — 스캔·손절 감시 없이 프리워밍만
    async def testpreopen(self):
        at = datetime(2026, 12, 7, 8, 50)
        seen = await self.lap(at)
        self.assertEqual(seen, {"closed": [at], "sweeps": 0, "risks": 0})
        self.assertEqual(self.warmed, ["005930", "000660"])

    # 한국 시각으로 휴장일이면 종료 문구만 — 프리워밍·스캔·청산 판정 없음
    async def testholiday(self):
        seen = await self.lap(datetime(2026, 12, 25, 10, 0))
        self.assertEqual(seen, {"closed": [], "sweeps": 0, "risks": 0})
        self.assertEqual(self.warmed, [])
        self.assertEqual(sum("주말/휴장일이므로" in m for m in self.sent), 1)


if __name__ == "__main__":
    unittest.main()
