import json
import sys
import time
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

    def get(self, key: str) -> str | None:
        return self.saved.get(key)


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
        pb.order("005930", 2)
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


# 매도 접수 ≠ 체결 — 잔고에서 사라질 때까지 체결 대기로 추적
class SellingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.broker = BrokerStub({})
        self.broker.cache = CacheStub()
        self.broker.cache.redis = RedisStub()
        self.pb = PositionBook(self.broker, {})
        self.pb.bought = {"005930": {"avg_price": 1000, "qty": 10, "name": "삼성전자", "stop_price": 950.0}}

    # 경보용 종목 표기 — 접수만 된 매수·매도는 확인이 필요하다고 표시
    def testlabel(self):
        self.pb.names = {"035720": "카카오"}
        self.pb.handoff("005930", 7)
        self.pb.bought["000660"] = {"avg_price": 1000, "qty": 1, "name": "하이닉스"}
        self.pb.pending_buys = {"035720"}
        self.assertEqual(
            [self.pb.label(c) for c in ("000660", "005930", "035720")],
            ["하이닉스(000660)", "삼성전자(005930) 매도 체결 미확인", "카카오(035720) 매수 결과 미확인"],
        )

    # 접수되면 보유 → 체결 대기. 손절가·종목명은 남겨야 되돌릴 수 있음
    def testhandoff(self):
        self.pb.handoff("005930", 7)
        self.assertEqual(self.pb.bought, {})
        order = self.pb.selling["005930"]
        self.assertEqual((order["qty"], order["avg_price"], order["name"], order["stop_price"]), (7, 1000, "삼성전자", 950.0))
        self.assertAlmostEqual(order["sent"], time.time(), delta=5)

    # 재기동해도 체결 대기는 체결 대기로 복원 — 보유로 돌아오면 같은 주식을 또 팔고, 사라지면 미체결을 놓침
    def testrestore(self):
        self.pb.bought["000660"] = {"avg_price": 500, "qty": 3, "name": "SK하이닉스"}
        self.pb.handoff("005930", 10)
        fresh = PositionBook(self.broker, {})
        fresh.redo()
        self.assertEqual(set(fresh.bought), {"000660"})
        self.assertEqual(fresh.selling, self.pb.selling)

    # 매도가 걸린 채 나머지 매수가 들어온 종목 — 둘 다 저장해야 재기동 뒤에도 매도 대기를 알아봄 (전엔 매도 대기가 덮여 사라짐)
    def testduplex(self):
        self.pb.handoff("005930", 4)
        self.pb.bought["005930"] = {"avg_price": 1000, "qty": 6, "name": "삼성전자", "stop_price": 950.0}
        self.pb.snap()
        fresh = PositionBook(self.broker, {})
        fresh.redo()
        self.assertEqual((fresh.bought, fresh.selling), (self.pb.bought, self.pb.selling))

    # 팔 수 있는 만큼으로 줄인 보유 — 손절가는 그대로, 재시작해도 줄인 수량
    def testtrim(self):
        self.pb.trim("005930", 4)
        fresh = PositionBook(self.broker, {})
        fresh.redo()
        self.assertEqual(fresh.bought, {"005930": {"avg_price": 1000, "qty": 4, "name": "삼성전자", "stop_price": 950.0}})

    # 이 구분이 없던 버전이 남긴 상태는 전부 보유로 복원
    def testlegacy(self):
        self.broker.cache.redis.saved["bot:state"] = json.dumps(self.pb.bought)
        fresh = PositionBook(self.broker, {})
        fresh.redo()
        self.assertEqual(set(fresh.bought), {"005930"})
        self.assertEqual(fresh.selling, {})

    # 덜 팔린 나머지는 남은 수량·원래 손절가로 보유에 복귀 — 접수 표식이 남으면 재기동 때 체결 대기로 잘못 복원됨
    def testremnant(self):
        self.pb.handoff("005930", 10)
        self.pb.selling["005930"]["late"] = 10
        self.pb.remnant("005930", 4)
        self.assertEqual(self.pb.selling, {})
        self.assertEqual(self.pb.bought["005930"], {"avg_price": 1000, "qty": 4, "name": "삼성전자", "stop_price": 950.0})
        fresh = PositionBook(self.broker, {})
        fresh.redo()
        self.assertEqual(fresh.bought, self.pb.bought)

    # 체결이 확인되면 제거하고 저장까지
    def testfill(self):
        self.pb.handoff("005930", 10)
        self.pb.drop("005930")
        self.assertEqual(self.pb.selling, {})
        self.assertEqual(json.loads(self.broker.cache.redis.saved["bot:state"]), {})

    # 봇이 맡은 종목 = 보유 + 매수 대기 + 매도 체결 대기 (사본이라 바꿔도 원본 불변)
    def testslots(self):
        self.pb.bought["000660"] = {"qty": 3}
        self.pb.pending_buys = {"035420"}
        self.pb.handoff("005930", 10)
        slots = self.pb.slots()
        self.assertEqual(slots, {"005930", "000660", "035420"})
        slots.clear()
        self.assertEqual(self.pb.pending_buys, {"035420"})

    # 체결 대기 종목은 잔고에 아직 있어도 봇이 아는 종목 — '미추적 보유' 경보 대상이 아님
    async def testorphan(self):
        self.broker._h = {"005930": {"qty": 10}, "000660": {"qty": 3}}
        self.pb.handoff("005930", 10)
        self.assertEqual(set(await self.pb.untracked()), {"000660"})

    # 봇 시작 초기화에 체결 대기도 포함 — 상태는 이어지는 redo가 저장소에서 복원
    def testblank(self):
        self.pb.handoff("005930", 10)
        self.pb.blank()
        self.assertEqual(self.pb.slots(), set())


# 매수 대기 — 잔고에 보이는 만큼 바로 추적하고, 덜 보인 나머지는 계속 기다림
class BuyingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.broker = BrokerStub({})
        self.book = PositionBook(self.broker, {"005930": "삼성전자"})
        self.book.order("005930", 100, 9500.0)

    def hold(self, qty: int, sellable: int | None = None) -> None:
        self.broker._h["005930"] = {"code": "005930", "name": "삼성전자", "qty": qty, "avg_price": 10000, "current_price": 9900, "sellable": qty if sellable is None else sellable}

    # (추적 수량, 매도 중 수량, 덜 보인 매수 수량)
    def tallies(self) -> tuple[int, int, int]:
        return tuple(b.get("005930", {}).get("qty", 0) for b in (self.book.bought, self.book.selling, self.book.buying))

    def vacancy(self) -> None:
        self.assertEqual((self.book.pending_buys, self.book.pending_stops, self.book.buying), (set(), {}, {}))

    # 주문을 보내기 전에 등록 — 수량·시각·손절가를 알아야 응답을 못 받아도 체결을 찾음
    def testorder(self):
        self.assertEqual(self.book.slots(), {"005930"})
        self.assertEqual(self.book.pending_stops, {"005930": 9500.0})
        self.assertEqual(self.book.buying["005930"]["qty"], 100)
        self.assertAlmostEqual(self.book.buying["005930"]["sent"], time.time(), delta=5)

    # 손절가가 없는 매수 — 고정 비율 손절을 쓰게 비워 둠
    async def testplain(self):
        book = PositionBook(self.broker, {})
        book.order("005930", 100)
        self.hold(100)
        self.assertNotIn("stop_price", await book.pos("005930"))

    # 거부가 확정된 주문은 흔적 없이 해제
    def testclearance(self):
        self.book.clearance("005930")
        self.vacancy()
        self.assertEqual(self.book.slots(), set())

    # 주문 전 평가 중인 종목(대기 표시만 있음)은 대조하지 않음 — 직접 산 보유분을 봇 체결로 잘못 넣지 않게
    async def testreservation(self):
        self.book.clearance("005930")
        self.book.pending_buys.add("005930")
        self.hold(100)
        await self.book.pend()
        self.book.recon(self.broker._h)
        self.assertEqual((self.book.bought, self.book.pending_buys), ({}, {"005930"}))

    # 평균단가가 아직 0으로 온 체결 — 현재가를 기준으로 감시 시작 (0이면 손절 계산이 나눗셈 오류로 멈춤), 다음 대조에서 실제 평단으로
    async def testzero(self):
        self.hold(100)
        self.broker._h["005930"]["avg_price"] = 0
        self.assertEqual((await self.book.pos("005930"))["avg_price"], 9900)
        self.hold(100)
        self.book.recon(self.broker._h)
        self.assertEqual(self.book.bought["005930"]["avg_price"], 10000)

    # 잔고에 아직 없으면 그대로 대기
    async def testunseen(self):
        self.assertIsNone(await self.book.pos("005930"))
        await self.book.pend()
        self.assertEqual(self.tallies(), (0, 0, 100))

    # 일부만 보이면 그만큼 추적하고 나머지는 대기 — 전엔 일부만 보여도 대기를 끝내 나머지가 최대 30분 손절 밖
    async def testpart(self):
        self.hold(10)
        pos = await self.book.pos("005930")
        self.assertEqual((pos["qty"], pos["stop_price"]), (10, 9500.0))
        self.assertEqual(self.tallies(), (10, 0, 90))
        self.assertEqual(self.book.pending_buys, {"005930"})
        self.hold(100)
        await self.book.pend()
        self.assertEqual(self.book.bought["005930"], {"avg_price": 10000, "qty": 100, "name": "삼성전자", "stop_price": 9500.0})
        self.vacancy()

    # 먼저 보인 주식을 다 판 뒤에 들어온 나머지도 같은 손절가로 추적 — 전엔 미추적 보유
    async def testtail(self):
        self.hold(10)
        await self.book.pos("005930")
        self.book.drop("005930")
        self.hold(90)
        await self.book.pend()
        self.assertEqual((self.book.bought["005930"]["qty"], self.book.bought["005930"]["stop_price"]), (90, 9500.0))
        self.vacancy()

    # 매도 주문이 걸린 채 나머지가 들어옴 — 매도 몫은 두고 새 주식만 추적
    async def testoverlap(self):
        self.hold(10)
        await self.book.pos("005930")
        self.book.handoff("005930", 10)
        await self.book.pend()
        self.assertEqual(self.tallies(), (0, 10, 90))
        self.hold(100, sellable=90)
        await self.book.pend()
        self.assertEqual(self.tallies(), (90, 10, 0))
        self.assertEqual(self.book.bought["005930"]["stop_price"], 9500.0)
        self.vacancy()

    # 매도와 겹쳐 들어온 매수 — 확실한 만큼만 새 체결로 세고, 애매하면 매도에 넘긴 몫으로 남김
    # (넘긴 몫을 새 체결로 잘못 세면 매수 대기가 먼저 끝나, 진짜 나머지가 들어와도 손절 밖)
    # 추적, 넘긴 몫, 가장 작은 매도, 덜 보인 매수, 잔고, 주문 가능 → 새 체결, 아직 남은 넘긴 몫
    def testinflux(self):
        for stake, rest, least, unseen, held, free, fresh, left in (
            # 걸려 있음 — 잠긴 만큼이 매도 몫
            (0, 10, 10, 90, 10, 0, 0, 10),
            (0, 10, 10, 90, 100, 90, 90, 10),
            (0, 50, 50, 50, 30, 10, 10, 20),
            (0, 50, 50, 60, 90, 60, 60, 30),
            (0, 60, 20, 40, 50, 10, 10, 40),
            (0, 100, 10, 50, 120, 20, 20, 100),
            # 봇이 모르는 매도까지 걸려 있음
            (0, 10, 5, 90, 40, 15, 15, 25),
            (80, 10, 10, 10, 90, 80, 0, 10),
            # 다 팔렸다가 잔고가 다시 보임
            (0, 0, 0, 90, 10, 0, 0, 10),
            (0, 10, 10, 90, 0, 0, 0, 0),
            (80, 10, 10, 10, 80, 80, 0, 0),
            # 어떤 매도보다도 적게 보임 — 그 매도는 팔렸고 새로 들어온 것
            (0, 10, 10, 90, 4, 4, 4, 0),
            (0, 40, 10, 60, 5, 5, 5, 0),
            (80, 10, 10, 10, 85, 85, 5, 0),
            # 매도 주문이 사라졌는지 새로 들어왔는지 모름 — 넘긴 몫을 넘는 만큼만 새 체결
            (0, 10, 10, 90, 10, 10, 0, 10),
            (0, 10, 10, 90, 30, 30, 20, 10),
            # 기다리던 수량과 딱 맞아도 모름 — 판 주식이 아직 안 빠진 잔고일 수 있음
            (0, 10, 10, 90, 90, 90, 80, 10),
            (0, 50, 50, 50, 50, 50, 0, 50),
            (0, 90, 90, 10, 50, 50, 0, 50),
            (0, 40, 10, 60, 30, 30, 0, 30),
            (0, 100, 10, 50, 100, 10, 0, 100),
            (0, 60, 10, 80, 80, 30, 20, 60),
            (80, 10, 10, 10, 90, 90, 0, 10),
        ):
            with self.subTest(stake=stake, rest=rest, least=least, unseen=unseen, held=held, free=free):
                self.book.bought = {"005930": {"qty": stake}} if stake else {}
                sale = {"qty": 100, "open": rest, "least": least}
                self.book.selling, self.book.buying = {"005930": sale}, {"005930": {"qty": unseen}}
                self.assertEqual((self.book.influx("005930", held, free), sale["open"]), (fresh, left))
                # 같은 잔고를 다시 봐도 또 세지 않음
                self.book.bought = {"005930": {"qty": stake + fresh}}
                self.book.buying["005930"]["qty"] -= fresh
                self.assertEqual((self.book.influx("005930", held, free), sale["open"]), (0, left))

    # 사라진 매도 주문의 주식을 새 체결로 세지 않음 — 일부 팔린 뒤 사라짐, 잔고가 잠깐 비었다 돌아온 뒤(매도가 몇 건이었는지 모름) 하나만 사라짐
    def testresurface(self):
        for least, looks in ((50, ((20, 0), (20, 20))), (10, ((0, 0), (50, 0), (50, 40)))):
            with self.subTest(least=least):
                sale = {"qty": 50, "open": 50, "least": least}
                self.book.selling, self.book.buying = {"005930": sale}, {"005930": {"qty": 50}}
                self.assertEqual([self.book.influx("005930", held, free) for held, free in looks], [0] * len(looks))
                self.assertEqual(sale["open"], looks[-1][0])

    # 추적하던 것보다 적게 보이는 잔고 — 매수 대조는 늘어난 몫만 봄 (대기 수량을 되돌려 늘리지 않음)
    async def testdip(self):
        for held in (50, 30):
            self.hold(held)
            await self.book.pend()
            self.assertEqual(self.tallies(), (50, 0, 50))

    # 매도를 이어서 접수 — 아직 안 팔린 몫(open)만 더하고, 가장 작은 매도(least)는 살아 있는 것 중에서
    def teststack(self):
        for prior, expected in (
            ({}, (20, 20, 20)),
            ({"qty": 10}, (30, 30, 10)),
            ({"qty": 50, "open": 10, "least": 10}, (70, 30, 10)),
            ({"qty": 50, "open": 50, "least": 50}, (70, 70, 20)),
            ({"qty": 10, "open": 0, "least": 0}, (30, 20, 20)),
        ):
            with self.subTest(prior=prior):
                self.book.bought["005930"] = {"avg_price": 10000, "qty": 20, "name": "삼성전자"}
                self.book.selling = {"005930": prior} if prior else {}
                self.book.handoff("005930", 20)
                self.assertEqual(tuple(self.book.selling["005930"][k] for k in ("qty", "open", "least")), expected)

    # 걸린 매도가 있는데 또 팔면 수량을 합침 — 덮어쓰면 앞 주문 몫이 새 체결로 잘못 잡힘, 이미 알린 수량은 이어받음
    def testmerge(self):
        self.book.bought["005930"] = {"avg_price": 10000, "qty": 90, "name": "삼성전자", "stop_price": 9500.0}
        self.book.selling["005930"] = {"avg_price": 10000, "qty": 10, "name": "삼성전자", "sent": 1.0, "late": 10}
        self.book.handoff("005930", 90)
        self.assertEqual(self.tallies(), (0, 100, 100))
        self.assertEqual(self.book.selling["005930"]["late"], 10)

    # 이어진 매도 가운데 일부만 되돌림 — 되돌린 몫은 손절가를 유지한 채 보유로, 나머지는 접수 시각·알린 수량 그대로 체결 대기
    # (판 수량보다 많이 기다리지 않음 — 수동 보유분까지 되돌려 팔지 않게)
    # 판 수량, 아직 남은 몫, 가장 작은 매도, 되돌림, 나머지 → 그 뒤의 판 수량, 남은 몫, 가장 작은 매도
    def testportion(self):
        for sold, open_, least, qty, rest, expected in (
            (60, 40, 10, 10, 20, (50, 20, 10)),
            (60, 40, 30, 10, 20, (50, 20, 20)),
            (40, 40, 10, 10, 40, (30, 30, 10)),
            (10, 10, 10, 10, 5, None),
        ):
            with self.subTest(sold=sold, open=open_, least=least, qty=qty, rest=rest):
                self.book.bought = {}
                sale = {"code": "005930", "stop_price": 67000.0, "sent": 5.0, "late": 40}
                self.book.selling = {"005930": sale | {"qty": sold, "open": open_, "least": least}}
                self.book.remnant("005930", qty, rest)
                self.assertEqual(self.book.bought, {"005930": {"code": "005930", "stop_price": 67000.0, "qty": qty}})
                left = sale | dict(zip(("qty", "open", "least"), expected)) if expected else None
                self.assertEqual(self.book.selling.get("005930"), left)

    # 덜 팔린 나머지는 그동안 새로 추적한 수량에 더함, 남은 게 없으면 매도 대기만 지움
    def testresidue(self):
        for left, total in ((10, 100), (0, 90)):
            with self.subTest(left=left):
                self.book.bought["005930"] = {"avg_price": 10000, "qty": 90, "name": "삼성전자", "stop_price": 9500.0}
                self.book.selling["005930"] = {"avg_price": 10000, "qty": 10, "name": "삼성전자", "sent": 1.0}
                self.book.remnant("005930", left)
                self.assertEqual(self.book.bought["005930"], {"avg_price": 10000, "qty": total, "name": "삼성전자", "stop_price": 9500.0})
                self.assertEqual(self.book.selling, {})
        self.book.bought.clear()
        self.book.selling["005930"] = {"avg_price": 10000, "qty": 10, "name": "삼성전자", "sent": 1.0}
        self.book.remnant("005930", 0)
        self.assertEqual(self.book.bought, {})

    # 잔고 점검이 먼저 나머지를 봐도 대기 수량이 맞게 줄어듦 — 안 맞추면 다 들어왔는데 계속 대기
    async def testcheckup(self):
        self.hold(10)
        await self.book.pos("005930")
        self.hold(100)
        self.book.recon(self.broker._h)
        self.assertEqual(self.tallies(), (100, 0, 0))
        self.vacancy()

    # 매도가 걸린 종목은 잔고에 매도 몫이 섞여 있음 — 점검은 팔 수 있는 만큼으로 줄이기만 함
    def testmixture(self):
        self.book.clearance("005930")
        for sellable, qty in ((90, 90), (100, 90), (40, 40), (0, 90)):
            with self.subTest(sellable=sellable):
                self.book.bought["005930"] = {"avg_price": 10000, "qty": 90, "name": "삼성전자"}
                self.book.selling["005930"] = {"avg_price": 10000, "qty": 10, "name": "삼성전자", "sent": 1.0}
                self.hold(100, sellable=sellable)
                self.book.recon(self.broker._h)
                self.assertEqual(self.tallies(), (qty, 10, 0))

    # 늦었다고 알린 매수가 다 들어오면 확인 알림 대상 — 어느 경로가 먼저 봤든
    async def testbelated(self):
        self.hold(100)
        await self.book.pend()
        self.assertEqual(self.book.belated, [])
        self.book.drop("005930")
        self.book.order("005930", 100)
        self.book.buying["005930"]["late"] = 100
        self.hold(60)
        await self.book.pend()
        self.assertEqual(self.book.belated, [])
        self.hold(100)
        await self.book.pend()
        self.assertEqual(self.book.belated, ["삼성전자(005930)"])

    # 재기동 복원용 저장 — 일부 체결도 바로 저장
    async def testsave(self):
        self.broker.cache = CacheStub()
        self.broker.cache.redis = RedisStub()
        self.hold(10)
        await self.book.pos("005930")
        self.assertEqual(json.loads(self.broker.cache.redis.saved["bot:state"])["005930"]["qty"], 10)

    # 봇 시작 초기화는 매수 대기도 비움
    def testreset(self):
        self.book.belated.append("005930")
        self.book.blank()
        self.vacancy()
        self.assertEqual(self.book.belated, [])


if __name__ == "__main__":
    unittest.main()
