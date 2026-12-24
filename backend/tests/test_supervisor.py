import asyncio
import datetime
import sys
import unittest
from pathlib import Path
from unittest import mock
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.trading.bot as bot_module
import service.trading.journal as journal_module
from service.trading.bot import Bot
from config import settings
from service.infra.event_bus import bus


# msg 모킹용 no-op
async def noop(_text: str = "") -> None:
    return None


# Redis 없는 캐시 스텁
class CacheStub:
    redis = None


# 틱 큐 스텁 — start만 노출
class QueueStub:
    async def boot(self) -> None:
        return None


# 최소 broker 스텁 (cache만 필요)
class BrokerStub:
    def __init__(self) -> None:
        self.cache = CacheStub()


# 테스트용 Bot 인스턴스 생성
def botrig() -> Bot:
    return Bot(BrokerStub(), QueueStub(), {}, lambda: [])


# FR-07/08 — 봇 슈퍼바이저 (바운드 재시작 + tick 구독 누수 방지)
class BotSupervisorTest(unittest.IsolatedAsyncioTestCase):
    # 재시작 플래그/백오프/notify/trade_log 보존 후 안전값으로 교체
    def setUp(self) -> None:
        self._restart = settings.bot_restart_on_crash
        self._backoff = bot_module._BACKOFF
        self._rows = journal_module.traderows
        journal_module.traderows = lambda: []

    # 교체했던 전역 복원
    def tearDown(self) -> None:
        settings.bot_restart_on_crash = self._restart
        bot_module._BACKOFF = self._backoff
        journal_module.traderows = self._rows

    # T9 — restart off: 보유 종목 포함 경보 + crashed=True + 재시작 없음
    async def testt9(self):
        settings.bot_restart_on_crash = False
        bot = botrig()
        bot.bought = {"005930": {"name": "삼성전자", "qty": 1, "avg_price": 70000}}
        captured: list[str] = []

        # msg 캡처
        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap

        loops = {"n": 0}

        # 호출 시 항상 예외를 내는 loop mock
        async def boom() -> None:
            loops["n"] += 1
            raise RuntimeError("disconnect")

        bot.loop = boom

        await bot.supervisor()

        self.assertEqual(loops["n"], 1)
        self.assertTrue(bot.crashed)
        self.assertFalse(bot.running)
        alert = next(m for m in captured if "[봇 비정상 정지]" in m)
        self.assertIn("삼성전자", alert)
        self.assertIn("005930", alert)
        self.assertFalse(any("재시작" in m for m in captured))

    # 비정상 정지 경보에 체결 대기 종목도 포함 — 빠지면 손절 주문이 걸린 채 멈춘 종목을 알 수 없음
    async def testselling(self):
        settings.bot_restart_on_crash = False
        bot = botrig()
        bot.positions.selling = {"000660": {"name": "하이닉스", "qty": 1, "avg_price": 70000, "sent": 0}}
        captured: list[str] = []

        async def cap(text: str) -> None:
            captured.append(text)

        async def boom() -> None:
            raise RuntimeError("disconnect")

        bot.msg = cap
        bot.loop = boom
        await bot.supervisor()

        alert = next(m for m in captured if "[봇 비정상 정지]" in m)
        self.assertIn("하이닉스(000660) 매도 체결 미확인", alert)

    # T10 — restart on + 장중: 백오프 재시작 3회 후 4회째 포기 (재대조 동반)
    async def testt10(self):
        settings.bot_restart_on_crash = True
        bot_module._BACKOFF = (0, 0, 0)
        bot = botrig()
        bot.hours = lambda: True
        captured: list[str] = []

        # msg 캡처
        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap

        loops = {"n": 0}

        # 호출 시 항상 예외를 내는 loop mock
        async def boom() -> None:
            loops["n"] += 1
            raise RuntimeError("kaboom")

        bot.loop = boom

        # 재시작 시 재대조(redo/pend) 호출 집계
        redos = {"n": 0}
        bot.redo = lambda: redos.__setitem__("n", redos["n"] + 1)
        pends = {"n": 0}

        async def pendstub() -> None:
            pends["n"] += 1

        bot.pend = pendstub

        await bot.supervisor()

        self.assertEqual(loops["n"], 4)
        self.assertEqual(redos["n"], 3)
        self.assertEqual(pends["n"], 3)
        self.assertTrue(bot.crashed)
        self.assertTrue(any("재시작 포기" in m for m in captured))
        restarts = [m for m in captured if "[봇 재시작" in m and "포기" not in m]
        self.assertEqual(len(restarts), 3)

    # T12 — 재시작 직후 재대조(pend) 예외에도 재시작 계속 — 전파되면 crashed=False인 채 슈퍼바이저 소멸
    async def testt12(self):
        settings.bot_restart_on_crash = True
        bot_module._BACKOFF = (0, 0, 0)
        bot = botrig()
        bot.hours = lambda: True
        bot.msg = noop
        bot.redo = lambda: None

        loops = {"n": 0}

        # 첫 호출만 예외, 재시작 후 정상 종료하는 loop mock
        async def once() -> None:
            loops["n"] += 1
            if loops["n"] == 1:
                raise RuntimeError("kis down")

        bot.loop = once

        # 재시작 경로 재대조도 같은 장애로 실패
        async def badpend() -> None:
            raise RuntimeError("holdings down")

        bot.pend = badpend

        await bot.supervisor()

        self.assertEqual(loops["n"], 2)
        self.assertFalse(bot.crashed)

    # T13 — 오래 정상으로 돈 뒤의 예외는 새 장애로 보고 재시작 횟수를 처음부터 — 하루 동안 누적되면 4번째 예외에 그날 매매 정지
    async def testt13(self):
        settings.bot_restart_on_crash = True
        bot_module._BACKOFF = (0, 0, 0)
        bot = botrig()
        bot.hours = lambda: True
        bot.redo = lambda: None
        captured: list[str] = []

        # msg 캡처
        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap
        now = {"at": datetime.datetime(2026, 10, 22, 9, 10)}
        loops = {"n": 0}

        # 1~3회차는 곧바로 예외, 4회차는 31분 정상으로 돈 뒤 예외, 5회차는 정상 종료
        async def flaky() -> None:
            loops["n"] += 1
            if loops["n"] == 4:
                now["at"] += datetime.timedelta(minutes=31)
            if loops["n"] <= 4:
                raise RuntimeError("ws send failed")

        bot.loop = flaky
        with mock.patch.object(bot_module, "clock", lambda: now["at"]):
            await bot.supervisor()

        self.assertEqual(loops["n"], 5)
        self.assertFalse(bot.crashed)
        self.assertFalse(any("재시작 포기" in m for m in captured))
        restarts = [m.split("]")[0] for m in captured if m.startswith("[봇 재시작")]
        self.assertEqual(restarts, ["[봇 재시작 1/3", "[봇 재시작 2/3", "[봇 재시작 3/3", "[봇 재시작 1/3"])

    # T14 — 초기화 기준은 예외가 난 그 회차의 정상 운전 시간 — 오래 돈 뒤 곧바로 거듭 죽으면 3회 재시작 뒤 포기 (기동 이후 시간으로 재면 무한 재시작)
    async def testt14(self):
        settings.bot_restart_on_crash = True
        bot_module._BACKOFF = (0, 0, 0)
        bot = botrig()
        bot.hours = lambda: True
        bot.redo = lambda: None
        captured: list[str] = []

        # msg 캡처
        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap
        now = {"at": datetime.datetime(2026, 10, 22, 9, 10)}
        loops = {"n": 0}

        # 1회차만 31분 정상으로 돈 뒤 예외, 2회차부터 곧바로 예외 (6회차는 정상 종료 — 포기하지 않으면 여기까지 옴)
        async def flaky() -> None:
            loops["n"] += 1
            if loops["n"] == 1:
                now["at"] += datetime.timedelta(minutes=31)
            if loops["n"] <= 5:
                raise RuntimeError("kis down")

        bot.loop = flaky
        with mock.patch.object(bot_module, "clock", lambda: now["at"]):
            await bot.supervisor()

        self.assertEqual(loops["n"], 4)
        self.assertTrue(bot.crashed)
        self.assertTrue(any("재시작 포기" in m for m in captured))

    # T15 — 감독 경보(비정상 정지·재시작·포기) 전송이 실패해도 재시작·crashed 판정은 그대로 — 예외가 새면 장중에도 재시작 없이 crashed=False로 끝나 정상 정지처럼 보임
    async def testt15(self):
        async def down(_text: str) -> None:
            raise RuntimeError("Set changed size during iteration")

        for point in ("restart", "off", "giveup"):
            with self.subTest(point=point):
                settings.bot_restart_on_crash = point != "off"
                bot_module._BACKOFF = (0, 0, 0)
                bot = botrig()
                bot.hours = lambda: True
                bot.redo = lambda: None
                bot.pend = noop
                bot.msg = down
                loops = {"n": 0}

                # 포기 시험은 매번, 나머지는 첫 회차만 예외
                async def flaky() -> None:
                    loops["n"] += 1
                    if point == "giveup" or loops["n"] == 1:
                        raise RuntimeError("kis down")

                bot.loop = flaky
                with self.assertLogs("service.trading.bot", level="WARNING"):
                    await bot.supervisor()

                self.assertEqual(loops["n"], {"restart": 2, "off": 1, "giveup": 4}[point])
                self.assertEqual(bot.crashed, point != "restart")
                self.assertFalse(bot.running)

    # T16 — 비정상 정지 경보엔 예외 종류·상태 코드만 — httpx 상태 오류 문자열의 요청 URL(CANO=계좌번호 전체)이 디스코드로 새지 않게
    async def testt16(self):
        settings.bot_restart_on_crash = False
        bot = botrig()
        bot.bought = {"005930": {"name": "삼성전자", "qty": 1, "avg_price": 70000}}
        captured: list[str] = []

        # msg 캡처
        async def cap(text: str) -> None:
            captured.append(text)

        bot.msg = cap
        req = httpx.Request("GET", "https://kis.invalid/uapi/domestic-stock/v1/trading/inquire-balance", params={"CANO": "12345678"})

        # 잔고 조회 HTTP 500이 루프 밖으로 번진 상황
        async def leak() -> None:
            httpx.Response(500, request=req).raise_for_status()

        bot.loop = leak
        with self.assertLogs("service.trading.bot", level="ERROR"):
            await bot.supervisor()

        alert = next(m for m in captured if m.startswith("[봇 비정상 정지]"))
        self.assertNotIn("12345678", alert)
        self.assertIn("HTTPStatusError 500", alert)
        self.assertIn("삼성전자(005930)", alert)

    # T11 — FR-08: start→자연종료→start 반복 시 tick 핸들러 누적 없음
    async def testt11(self):
        base = len(bus._handlers.get("tick", []))
        bot = botrig()

        # msg 캡처(무시)
        async def cap(_text: str) -> None:
            return None

        bot.msg = cap

        for _ in range(2):
            release = asyncio.Event()

            # release 전까지 유지되는 loop mock (자연 종료 트리거용)
            async def waitloop() -> None:
                await release.wait()

            bot.loop = waitloop

            await bot.boot()
            self.assertEqual(len(bus._handlers.get("tick", [])), base + 1)

            release.set()
            await bot._task
            self.assertEqual(len(bus._handlers.get("tick", [])), base)


if __name__ == "__main__":
    unittest.main()
