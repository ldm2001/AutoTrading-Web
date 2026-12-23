import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.infra.discord as discord
from service.trading.bot import Bot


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


# FR-03 — Discord 알림 큐 격리 (주문 경로 비차단 + 백프레셔)
class NoticeIsolationTest(unittest.IsolatedAsyncioTestCase):
    # webhook URL/webhook 보존 후 더미 URL 주입 (큐 동작 활성화)
    def setUp(self) -> None:
        self._url = discord.settings.discord_webhook_url
        self._post = discord.webhook
        discord.settings.discord_webhook_url = "https://discord.test/webhook"

    # 전역 상태 복원 + 큐/태스크/카운터 초기화
    def tearDown(self) -> None:
        discord.settings.discord_webhook_url = self._url
        discord.webhook = self._post
        discord._queue = None
        discord._task = None
        discord._dropped = 0

    # T4 — 소비자(POST)에 무한 지연을 줘도 bot.msg는 즉시 반환 (큐 격리)
    async def testt4(self):
        release = asyncio.Event()

        # release 전까지 끝나지 않는 소비자 POST mock
        async def blocked(_msg: str) -> None:
            await release.wait()

        discord.webhook = blocked
        await discord.boot()

        bot = Bot(BrokerStub(), QueueStub(), {}, lambda: [])

        start = time.monotonic()
        await bot.msg("손절 발생")
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.1)

        release.set()
        await discord.shutdown()

    # T5 — 큐 maxsize 초과 시 예외 없이 드롭 카운트만 증가
    async def testt5(self):
        # 소비자 미기동 → 큐가 비워지지 않음
        discord._queue = asyncio.Queue(maxsize=discord._MAXSIZE)
        discord._dropped = 0

        for i in range(discord._MAXSIZE + 50):
            await discord.notice(f"msg-{i}")

        self.assertEqual(discord._dropped, 50)
        self.assertEqual(discord._queue.qsize(), discord._MAXSIZE)


# 경보용 예외 요약 — 종류·HTTP 상태 코드만 (KIS 조회 오류 원문엔 요청 URL과 계좌번호 전체가 들어 있음)
class KindTest(unittest.TestCase):
    def testkind(self):
        import httpx
        from service.trading.notifier import errkind
        req = httpx.Request(
            "GET", "https://kis.invalid/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            params={"CANO": "12345678"},
        )
        # 상태 코드 자리에 정수가 아닌 값이 든 예외 — 종류만 (경보엔 이름과 정수 코드 말고는 싣지 않음)
        odd = RuntimeError("CANO=12345678")
        odd.response = SimpleNamespace(status_code="CANO=12345678")
        cases = [
            (httpx.HTTPStatusError("boom CANO=12345678", request=req, response=httpx.Response(503, request=req)), "HTTPStatusError 503"),
            (httpx.ReadTimeout("timed out", request=req), "ReadTimeout"),
            (RuntimeError("CANO=12345678"), "RuntimeError"),
            (odd, "RuntimeError"),
        ]
        for i, (err, want) in enumerate(cases):
            with self.subTest(case=i, want=want):
                self.assertEqual(errkind(err), want)


if __name__ == "__main__":
    unittest.main()
