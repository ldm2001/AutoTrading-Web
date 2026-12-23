import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI

import main


class BotStub:
    def __init__(self, stall: bool = False) -> None:
        self.running = False
        self.onmessage = None
        self.ontrade = None
        self.calls: list[bool] = []
        self.seen: tuple[bool, bool] | None = None
        self.stall = stall
        self.cancelled = False

    async def standby(self, ready: bool = True) -> None:
        self.calls.append(ready)
        self.seen = (main.discord.up, self.onmessage is not None)
        if not self.stall:
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class KisStub:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.cache = types.SimpleNamespace(redis=None)

    async def boot(self) -> None:
        if self.fail:
            raise RuntimeError("auth down")

    async def wshutdown(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


class ServiceStub:
    def __init__(self) -> None:
        self.up = False

    def binding(self, _redis) -> None:
        return None

    # 한 번 양보해 기동 중 끼어드는 태스크가 있으면 드러나게
    async def boot(self) -> None:
        await asyncio.sleep(0)
        self.up = True

    async def shutdown(self) -> None:
        return None

    async def eod(self) -> None:
        return None


async def idle() -> None:
    return None


# 기동 경로의 외부 의존(KIS·Redis·Discord·종목 목록)을 전부 가짜로 — 시험은 배선만 봄
def rig(bot: BotStub, fail: bool):
    return mock.patch.multiple(
        main,
        bot=bot,
        kis=KisStub(fail),
        listing=lambda: None,
        sectors=lambda: None,
        tick_q=ServiceStub(),
        bus=ServiceStub(),
        discord=ServiceStub(),
        price_sync=ServiceStub(),
        priceloop=idle,
        manager=types.SimpleNamespace(message=idle, trade=idle),
    )


class StartupTest(unittest.IsolatedAsyncioTestCase):
    # 서버 기동은 봇을 켜지 않음 — 보유 경보 점검을 띄우고 KIS 인증 결과를 넘겨야 실패 때 '확인 못 함' 경보가 나감
    # 디스코드 큐가 뜨기 전 경보는 조용히 버려짐 — 점검은 큐 기동·알림 배선 뒤에
    async def testprobe(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                bot = BotStub()
                with rig(bot, fail), self.assertLogs("main", level="INFO"):
                    async with main.lifespan(FastAPI()):
                        await asyncio.sleep(0)

                self.assertEqual(bot.calls, [not fail])
                self.assertEqual(bot.seen, (True, True))

    # 잔고 조회가 늘어져도 기동은 바로 끝나고(헬스체크 지연 없음) 종료 때 점검을 거둬 감
    async def testlag(self):
        bot = BotStub(stall=True)
        with rig(bot, False), self.assertLogs("main", level="INFO"):
            ctx = main.lifespan(FastAPI())
            await asyncio.wait_for(ctx.__aenter__(), 2)
            await asyncio.sleep(0)
            await asyncio.wait_for(ctx.__aexit__(None, None, None), 2)

        self.assertEqual(bot.calls, [True])
        self.assertTrue(bot.cancelled)


if __name__ == "__main__":
    unittest.main()
