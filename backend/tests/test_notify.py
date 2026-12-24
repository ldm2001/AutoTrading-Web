import asyncio
import datetime
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.infra.discord as discord
import service.trading.journal as journal_module
import service.trading.notifier as notifier_module
from service.trading.bot import Bot
from service.trading.journal import TradeJournal
from service.trading.notifier import Notifier, errkind, refusal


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


# 정해 둔 응답을 차례로 돌려주는 웹훅 클라이언트 — 다 쓰면 성공
class ClientStub:
    def __init__(self) -> None:
        self.replies: list = []
        self.sent: list[str] = []

    async def post(self, _url: str, json: dict) -> httpx.Response:
        self.sent.append(json["content"])
        reply = self.replies.pop(0) if self.replies else httpx.Response(204)
        if isinstance(reply, Exception):
            raise reply
        return reply

    # 보낸 본문에서 앞의 시각을 뗀 것
    @property
    def bodies(self) -> list[str]:
        return [t.split("] ", 1)[1] for t in self.sent]


# 알림이 몰리거나 디스코드가 불안정할 때 — 긴급 경보가 밀리거나 조용히 사라지지 않게
class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    URL = "https://discord.invalid/webhook-token"

    def setUp(self) -> None:
        self.client = ClientStub()
        self.waits: list[float] = []
        self.now = datetime.datetime(2026, 12, 23, 10, 5)
        nap = asyncio.sleep

        async def sleep(seconds: float) -> None:
            self.waits.append(seconds)
            await nap(0)

        for target, name, value in (
            (discord.settings, "discord_webhook_url", self.URL),
            (discord, "pool", lambda: self.client),
            (discord, "datetime", SimpleNamespace(datetime=SimpleNamespace(now=lambda: self.now))),
            (discord, "_queue", None),
            (discord, "_task", None),
            (discord, "_dropped", 0),
            (discord.asyncio, "sleep", sleep),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # 밀린 일반 알림이 있어도 긴급 경보부터 — 같은 급은 들어온 순서대로
    async def testpriority(self):
        await discord.boot()
        for text, urgent in (("시그널1", False), ("시그널2", False), ("손절1", True), ("손절2", True)):
            await discord.notice(text, urgent)
        await discord.shutdown()
        self.assertEqual(self.client.bodies, ["손절1", "손절2", "시그널1", "시그널2"])

    # 일반 알림으로 다 차도 긴급 경보는 받음 — 긴급도 두 배를 넘으면 버림 (메모리 상한)
    async def testoverflow(self):
        discord._queue = asyncio.PriorityQueue()
        for i in range(discord._MAXSIZE + 1):
            await discord.notice(f"시그널{i}")
        self.assertEqual((discord._queue.qsize(), discord._dropped), (discord._MAXSIZE, 1))
        for i in range(discord._MAXSIZE + 1):
            await discord.notice(f"손절{i}", True)
        self.assertEqual((discord._queue.qsize(), discord._dropped), (discord._MAXSIZE * 2, 2))

    # 늦게 나가도 사건 시각 그대로 — 보낼 때 찍으면 10분 전 손절이 방금 일로 보임
    async def teststamp(self):
        await discord.boot()
        await discord.notice("손절")
        self.now += datetime.timedelta(minutes=10)
        await discord.shutdown()
        self.assertEqual(self.client.sent, ["[2026-12-23 10:05:00] 손절"])

    # 속도 제한·연결 오류·서버 오류 — 긴급 경보는 나갈 때까지 붙듦, 간격은 늘리되 디스코드가 더 길게 부르면 그만큼
    async def testretry(self):
        self.client.replies = [
            httpx.Response(429, json={"retry_after": 7.5}),
            httpx.ConnectError(f"down {self.URL}"),
            httpx.Response(503),
            httpx.Response(502),
            httpx.Response(500),
        ]
        await discord.boot()
        with self.assertLogs("service.infra.discord", "WARNING") as logs:
            await discord.notice("봇 재시작 포기", True)
            await discord.notice("다음", True)
            await discord.shutdown()
        self.assertEqual(self.client.bodies, ["봇 재시작 포기"] * 6 + ["다음"])
        self.assertEqual(self.waits, [7.5, 4, 8, 16, 30])
        self.assertNotIn(self.URL, "".join(logs.output))

    # 디스코드가 부른 대기가 아주 길어도 상한까지만 — 단위를 잘못 읽으면 경보가 전부 수십 분 묶임
    async def testceiling(self):
        self.client.replies = [httpx.Response(429, json={"retry_after": 1500})]
        await discord.boot()
        await discord.notice("손절", True)
        await discord.shutdown()
        self.assertEqual(self.client.bodies, ["손절"] * 2)
        self.assertEqual(self.waits, [30])

    # 일반 알림은 세 번까지만 — 붙들고 있으면 뒤가 밀림
    async def testlimit(self):
        self.client.replies = [httpx.Response(503)] * 3
        await discord.boot()
        await discord.notice("시그널")
        await discord.notice("다음")
        await discord.shutdown()
        self.assertEqual(self.client.bodies, ["시그널"] * 3 + ["다음"])
        self.assertEqual(self.waits, [2, 4])

    # 다시 보내도 같은 거절(주소·본문 오류)은 한 번만 — 붙들면 뒤의 경보가 전부 막힘, 로그엔 코드만
    async def testrejection(self):
        self.client.replies = [httpx.Response(404)]
        await discord.boot()
        with self.assertLogs("service.infra.discord", "ERROR") as logs:
            await discord.notice("손절", True)
            await discord.notice("다음", True)
            await discord.shutdown()
        self.assertEqual(self.client.bodies, ["손절", "다음"])
        self.assertIn("404", "".join(logs.output))
        self.assertNotIn(self.URL, "".join(logs.output))

    # 예상 못 한 전송 오류(주소 형식 오류 등) — 그 건만 버리고 다음 경보로, 로그엔 종류만
    async def testcrash(self):
        self.client.replies = [httpx.InvalidURL(self.URL)]
        await discord.boot()
        with self.assertLogs("service.infra.discord", "ERROR") as logs:
            await discord.notice("손절", True)
            await discord.notice("다음", True)
            await discord.shutdown()
        self.assertEqual(self.client.bodies, ["손절", "다음"])
        self.assertIn("InvalidURL", "".join(logs.output))
        self.assertNotIn(self.URL, "".join(logs.output))


# 알림 급 — 매수·요약 같은 일반 알림만 뒤로 미루고, 새로 생기는 문구까지 나머지는 전부 긴급
class UrgencyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.flags: list[bool] = []

        async def notice(_text: str, urgent: bool = False) -> None:
            self.flags.append(urgent)

        for target, name, value in (
            (notifier_module, "notice", notice),
            (journal_module, "traderec", lambda _e: None),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # 매수 기록은 일반, 매도 기록은 접수·실패 모두 긴급
    async def testjournal(self):
        journal = TradeJournal(Notifier(), lambda: None)
        for kind, ok in (("buy", True), ("buy", False), ("sell", True), ("sell", False)):
            await journal.rec("005930", "삼성전자", kind, 1, 1000, ok)
        self.assertEqual(self.flags, [False, False, True, True])

    # 기동 요약(보유잔고)은 일반
    async def testsummary(self):
        broker = BrokerStub()

        async def cash() -> int:
            return 1_000_000

        async def holdings() -> tuple[dict, dict]:
            return {}, {}

        broker.cash, broker.holdings = cash, holdings
        await Bot(broker, QueueStub(), {}, lambda: []).summary()
        self.assertEqual(self.flags, [False])

    # 손절·매도·장애 경보와 처음 보는 문구는 전부 긴급 — 일반 목록에 잘못 넣으면 여기서 걸림
    async def testunlisted(self):
        tags = (
            "[손절]", "[익절]", "[매도 접수]", "[매도 실패]", "[매도 대기]", "[매도 미체결]", "[매도 체결 미확인]", "[매도 체결 확인]",
            "[매도 대상 없음]", "[매도 기록 오류]", "[손절 모니터링 장애]", "[장마감 청산 오류]", "[처음 보는 경보]",
        )
        for tag in tags:
            await Notifier().msg(f"{tag} 삼성전자(005930)")
        self.assertEqual([t for t, urgent in zip(tags, self.flags, strict=True) if not urgent], [])


# 경보용 KIS 거부 사유 — 코드·문구만, 계좌번호일 수 있는 긴 숫자는 가리고 길이를 제한
class RefusalTest(unittest.TestCase):
    def testrefusal(self):
        cases = [
            ({"msg_cd": "APBK0919", "msg1": "장운영일자가 주문일과 상이합니다"}, "APBK0919 장운영일자가 주문일과 상이합니다"),
            ({"msg1": "계좌 12345678 오류"}, "계좌 ******** 오류"),
            ({"msg_cd": None, "msg1": ""}, "사유 없음"),
            (None, "사유 없음"),
        ]
        for i, (data, want) in enumerate(cases):
            with self.subTest(case=i):
                self.assertEqual(refusal(data), want)
        self.assertEqual(len(refusal({"msg1": "가" * 500})), 120)


# 경보용 예외 요약 — 종류·HTTP 상태 코드만 (KIS 조회 오류 원문엔 요청 URL과 계좌번호 전체가 들어 있음)
class KindTest(unittest.TestCase):
    def testkind(self):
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
