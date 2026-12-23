import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.ws as ws_module


class WSStub:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.closed_code: int | None = None
        self.accepted = False

    async def close(self, code: int) -> None:
        self.closed_code = code

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        raise RuntimeError("stop test loop")


# 방송받는 브라우저 스텁 — 첫 전송 중에 hooks 하나를 실행 (send 대기 중 다른 브라우저의 접속·끊김이 끼어드는 상황)
class PeerStub:
    def __init__(self, hooks: list, broken: bool = False) -> None:
        self.got: list[dict] = []
        self.hooks = hooks
        self.broken = broken

    async def send_json(self, data: dict) -> None:
        if self.hooks:
            self.hooks.pop()(self)
        if self.broken:
            raise RuntimeError("socket closed")
        self.got.append(data)


# 방송 — 전송 대기 중 접속 목록이 바뀌어도 예외 없이 남은 브라우저에 전달 (예외가 새면 봇 알림이 터져 장마감 청산 전에 루프가 죽음)
class BroadcastTest(unittest.IsolatedAsyncioTestCase):
    # 방송 도중 새 브라우저 접속
    async def testjoin(self):
        hooks: list = []
        room = ws_module.WS()
        a, b, c = PeerStub(hooks), PeerStub(hooks), PeerStub(hooks)
        room.trade_clients.update({a, b})
        hooks.append(lambda _me: room.trade_clients.add(c))

        await room.message("[장마감] 보유 종목 일괄 매도")

        self.assertEqual(len(a.got), 1)
        self.assertEqual(len(b.got), 1)
        self.assertIn(c, room.trade_clients)

    # 방송 도중 다른 브라우저 끊김
    async def testleave(self):
        hooks: list = []
        room = ws_module.WS()
        peers = [PeerStub(hooks) for _ in range(3)]
        room.trade_clients.update(peers)
        hooks.append(lambda me: room.trade_clients.discard(next(p for p in peers if p is not me)))

        await room.message("[장마감] 보유 종목 일괄 매도")

        self.assertEqual(len(room.trade_clients), 2)
        for peer in room.trade_clients:
            self.assertEqual(len(peer.got), 1)

    # 전송이 실패한 브라우저만 목록에서 빠지고 나머지는 받음
    async def testdead(self):
        room = ws_module.WS()
        live, dead = PeerStub([]), PeerStub([], broken=True)
        room.trade_clients.update({live, dead})

        await room.message("[손절] 삼성(005930)")

        self.assertEqual(room.trade_clients, {live})
        self.assertEqual(len(live.got), 1)


class WebSocketSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._api_key = ws_module.settings.api_key
        ws_module.settings.api_key = "server-secret"

    def tearDown(self) -> None:
        ws_module.settings.api_key = self._api_key

    def testtradews(self):
        self.assertTrue(ws_module.wsok({
            "origin": "http://127.0.0.1:5173",
            "x-api-key": "server-secret",
        }))
        self.assertFalse(ws_module.wsok({
            "origin": "http://evil.example",
            "x-api-key": "server-secret",
        }))
        self.assertFalse(ws_module.wsok({
            "origin": "http://127.0.0.1:5173",
            "x-api-key": "wrong-secret",
        }))

    def testpricews(self):
        ws = WSStub({
            "origin": "http://evil.example",
            "x-api-key": "server-secret",
        })

        import asyncio
        asyncio.run(ws_module.prices(ws))

        self.assertEqual(ws.closed_code, 1008)
        self.assertFalse(ws.accepted)


if __name__ == "__main__":
    unittest.main()
