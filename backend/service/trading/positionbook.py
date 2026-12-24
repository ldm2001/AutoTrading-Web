# 보유 포지션 상태 — Redis 영속 + 실제 잔고 대조
import json
import logging
import time

logger = logging.getLogger(__name__)

_REDIS_BOT_KEY = "bot:state"

# 잔고 항목의 (보유 수량, 지금 주문할 수 있는 수량) — 주문가능수량을 모르면 전량으로 봄 (걸린 주문이 있으면 KIS가 재주문을 거부)
def lots(info: dict | None) -> tuple[int, int]:
    held = int((info or {}).get("qty") or 0)
    free = (info or {}).get("sellable")
    return held, held if free is None else min(int(free), held)


# 보유/대기 포지션 상태를 소유하고 영속·대조
class PositionBook:
    # broker(Account: holdings, cache) + 종목명 맵 주입
    def __init__(self, broker, names: dict[str, str]) -> None:
        self.broker = broker
        self.names = names
        self.bought: dict[str, dict] = {} # {"avg_price": int, "qty": int, "name": str}
        self.pending_buys: set[str] = set()
        self.pending_stops: dict[str, float] = {}
        # 주문했지만 잔고에 다 보이지 않은 매수 — 덜 보인 수량(qty)·주문 시각(sent)·경보로 알린 수량(late)
        self.buying: dict[str, dict] = {}
        # 늦었다고 알린 뒤 다 들어온 매수 — 확인 알림을 보낼 종목 표기
        self.belated: list[str] = []
        # 매도가 접수됐지만 체결은 확인 전인 종목 — 보유 항목 + 주문 수량(qty)·접수 시각(sent)·경보로 알린 수량(late)
        self.selling: dict[str, dict] = {}

    # 봇 시작 시 상태 초기화
    def blank(self) -> None:
        self.bought = {}
        self.pending_buys = set()
        self.pending_stops = {}
        self.buying = {}
        self.belated = []
        self.selling = {}

    # Redis에 보유 상태 저장
    def snap(self) -> None:
        r = self.broker.cache.redis
        if r is None:
            return
        # 팔면서 새로 사들이는 종목은 보유 안에 매도 대기를 넣어 저장 — 나란히 두면 한쪽이 덮임
        both = {c: {**self.bought[c], "selling": i} for c, i in self.selling.items() if c in self.bought}
        try:
            r.set(_REDIS_BOT_KEY, json.dumps({**self.selling, **self.bought, **both}, default=str))
        except Exception as e:
            logger.warning("Bot state save failed: %s", e)

    # Redis에서 보유 상태 복원
    def redo(self) -> None:
        r = self.broker.cache.redis
        if r is None:
            return
        try:
            raw = r.get(_REDIS_BOT_KEY)
            if raw:
                rows = json.loads(raw)
                both = {c: i.pop("selling") for c, i in rows.items() if "selling" in i}
                # 접수 시각이 있으면 매도 체결 대기, 없으면 보유 (구분이 없던 버전의 상태는 전부 보유)
                self.bought = {c: i for c, i in rows.items() if "sent" not in i}
                self.selling = {c: i for c, i in rows.items() if "sent" in i} | both
                logger.info("Bot state restored from Redis: %s positions, %s selling", len(self.bought), len(self.selling))
        except Exception as e:
            logger.warning("Bot state restore failed: %s", e)

    # 보유 항목 dict 구성 (손절가 승계 포함)
    def acct(self, code: str, info: dict, stop_price: float | None = None) -> dict:
        pos = {
            # 평단이 아직 0으로 온 체결은 현재가로 — 0이면 손절 계산이 나눗셈 오류로 멈춤 (다음 대조에서 실제 평단으로 바뀜)
            "avg_price": int(info.get("avg_price") or info.get("current_price") or 0),
            "qty": int(info.get("qty", 0)),
            "name": info.get("name") or self.names.get(code, code),
        }
        if stop_price is not None:
            pos["stop_price"] = stop_price
        elif code in self.bought and self.bought[code].get("stop_price") is not None:
            pos["stop_price"] = self.bought[code]["stop_price"]
        return pos

    # 봇이 맡은 종목 전부 — 보유·매수 대기·매도 체결 대기
    def slots(self) -> set[str]:
        return set(self.bought) | self.pending_buys | set(self.selling)

    # 종목명(코드) 표기
    def title(self, code: str) -> str:
        info = self.bought.get(code) or self.selling.get(code) or {}
        return f"{info.get('name') or self.names.get(code, code)}({code})"

    # 경보용 종목 표기 — 접수만 되고 결과를 모르는 매수·매도는 그렇다고 적음
    def label(self, code: str) -> str:
        text = self.title(code)
        if code in self.selling:
            return f"{text} 매도 체결 미확인"
        if code in self.pending_buys:
            return f"{text} 매수 결과 미확인"
        return text

    # 매수 주문 등록 — 보내기 전에 부름 (응답을 못 받아도 체결을 찾아 손절 감시에 넣게)
    def order(self, code: str, qty: int, stop_price: float | None = None) -> None:
        self.pending_buys.add(code)
        self.buying[code] = {"qty": qty, "sent": time.time()}
        if stop_price is not None:
            self.pending_stops[code] = stop_price

    # 매수 대기 해제 — 다 들어왔거나, 거부가 확정됐거나, 주문을 내지 않음
    def clearance(self, code: str) -> None:
        self.pending_buys.discard(code)
        self.pending_stops.pop(code, None)
        self.buying.pop(code, None)

    # 손절 감시 중인 수량 — 매도 주문에 넘긴 몫은 뺌
    def stake(self, code: str) -> int:
        return int(self.bought.get(code, {}).get("qty") or 0)

    # 매수 체결 n주를 새로 봄 — 바로 추적에 더하고, 주문한 만큼 다 보였으면 대기 해제
    def gain(self, code: str, info: dict, n: int) -> None:
        self.bought[code] = self.acct(code, {**info, "qty": self.stake(code) + n}, self.pending_stops.get(code))
        order = self.buying[code]
        order["qty"] -= n
        if order["qty"] <= 0:
            if order.get("late"):
                self.belated.append(self.title(code))
            self.clearance(code)
        self.snap()

    # 새로 체결된 매수 수량 — 잔고에서 추적 중인 수량과 매도에 넘긴 몫을 뺌, 팔린 만큼 그 몫(open)도 줄여 둠
    # 안 잠긴 주식은 새 체결일 수도, 판 주식이 아직 안 빠졌거나 매도 주문이 사라져 남은 것일 수도 있음
    # 모르면 매도 몫으로 둠 — 새 체결로 잘못 세면 매수 대기가 먼저 끝나 나머지를 놓침 (기다리던 수량과 딱 맞아도 우연일 수 있음)
    def influx(self, code: str, held: int, free: int) -> int:
        seen, sale = held - self.stake(code), self.selling.get(code)
        # 추적 중인 것보다도 적게 보이면 잘못 온 응답일 수 있음 — 매도 몫을 그걸로 고치지 않음
        if not sale or seen < 0:
            return seen
        rest, unseen, locked = sale.get("open", sale["qty"]), self.buying[code]["qty"], held - free
        least, spare = sale.get("least", rest), seen - locked
        # 확실한 경우 — 하나뿐인 매도가 걸려 있음, 어떤 매도보다도 적음(그 매도는 팔렸음)
        sure = (locked > 0 and least == rest) or spare < least
        left = locked if sure and spare <= unseen else max(locked, min(rest, seen))
        sale["open"], sale["least"] = left, min(least, left)
        return seen - left

    # 주문한 매수를 잔고와 대조 — 새 체결이 있으면 추적에 넣음 (주문 전 평가 중인 종목은 제외)
    def intake(self, items: dict[str, dict]) -> None:
        for code in list(self.buying):
            n = self.influx(code, *lots(items.get(code)))
            if n > 0:
                self.gain(code, items[code], n)

    # 추적 수량을 줄임 — 거부가 이어지는 종목을 지금 팔 수 있는 만큼으로
    def trim(self, code: str, qty: int) -> None:
        self.bought[code] = {**self.bought[code], "qty": qty}
        self.snap()

    # 매도 접수 — 보유에서 빼고 체결이 확인될 때까지 체결 대기로 추적 (앞 매도가 아직 걸려 있으면 수량을 합치고, 알린 수량은 이어받음)
    # open은 아직 잔고에 남아 있을 수 있는 몫, least는 그중 가장 작은 주문 — 새로 들어온 매수를 가려낼 때 씀. kept는 이 주문에 안 넣은 보유
    def handoff(self, code: str, qty: int, kept: int = 0) -> None:
        info, prior = self.bought.pop(code, {}), self.selling.get(code, {})
        rest = prior.get("open", prior.get("qty", 0))
        least = min(prior.get("least", rest), qty) if rest else qty
        self.selling[code] = {**info, "qty": qty + prior.get("qty", 0), "open": qty + rest, "least": least, "sent": time.time()}
        if prior.get("late"):
            self.selling[code]["late"] = prior["late"]
        if kept > 0:
            self.bought[code] = {**info, "qty": kept}
        self.snap()

    # 매도 주문이 끝남 — 덜 팔린 나머지는 손절가를 유지한 채 보유로 복귀 (그사이 새로 추적한 수량이 있으면 더함)
    # 이어진 매도 가운데 일부만 되돌릴 땐 나머지(rest)는 계속 체결 대기 — 넘긴 수량 안에서만 (수동 보유분까지 되돌려 팔지 않게)
    def remnant(self, code: str, qty: int, rest: int = 0) -> None:
        info = self.selling.pop(code, {})
        total = info.get("qty", 0) - qty
        rest = min(rest, total)
        if rest > 0:
            self.selling[code] = info | {"qty": total, "open": rest, "least": min(info.get("least", rest), rest)}
        if qty > 0:
            kept = self.bought.get(code) or {k: v for k, v in info.items() if k not in ("open", "least", "sent", "late")}
            self.bought[code] = kept | {"qty": qty + self.stake(code)}
        self.snap()

    # 추적 종료(체결 확인·잔고에 없음) + 영속
    def drop(self, code: str) -> None:
        if code in self.bought or code in self.selling:
            self.bought.pop(code, None)
            self.selling.pop(code, None)
            self.snap()

    # 매수 직후 실제 잔고로 반영 — 아직 안 보이면 None
    async def pos(self, code: str) -> dict | None:
        items, _ = await self.broker.holdings()
        self.intake(items)
        return self.bought.get(code)

    # 대기 매수를 실제 잔고와 재대조
    async def pend(self) -> None:
        if not self.pending_buys:
            return
        items, _ = await self.broker.holdings()
        self.intake(items)

    # 잔고로 추적 수량·평단 갱신 (분할·지연 체결 반영, 손절가 유지) — 잔고에 없는 종목은 빼지 않음 (조회 오류가 빈 잔고로 보일 수 있음)
    def recon(self, items: dict[str, dict]) -> None:
        # 대기 매수 먼저 — 수량을 먼저 맞추면 새 체결을 못 알아봐 대기가 안 끝남
        self.intake(items)
        changed = False
        for code, tracked in list(self.bought.items()):
            info = items.get(code)
            if not info or int(info.get("qty") or 0) <= 0 or int(info.get("avg_price") or 0) <= 0:
                continue
            if code in self.selling:
                # 잔고에 매도 주문에 넘긴 몫이 섞여 있음 — 팔 수 있는 만큼으로 줄이기만 함
                free = info.get("sellable") or self.stake(code)
                info = {**info, "qty": min(int(free), self.stake(code))}
            fresh = self.acct(code, info)
            if fresh != tracked:
                self.bought[code] = fresh
                changed = True
        if changed:
            self.snap()

    # 계좌 보유 중 봇 미추적 종목 (상태 복원 유실·수동 보유 감지)
    async def untracked(self) -> dict[str, dict]:
        items, _ = await self.broker.holdings()
        known = self.slots()
        return {c: i for c, i in items.items() if c not in known}
