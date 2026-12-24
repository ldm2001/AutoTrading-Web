# 손절·익절 모니터링 + 연속 실패 경보 + 장마감 청산
import asyncio
import logging
import time
from config import settings
from service.trading.notifier import errkind, refusal
from service.trading.positionbook import lots
from service.trading.stoploss import stoploss
from service.trading.research import wfout

logger = logging.getLogger(__name__)

# 매도가 실패한 뒤 다시 주문하기까지의 간격(초) — 이어질수록 뒤 값, 마지막 값 유지 (마지막 30초는 KIS가 거부했을 때만)
_RETRY = (2.0, 5.0, 10.0, 30.0)
# 마지막 실패 뒤 이만큼(초) 조용했으면 새 건으로 보고 처음부터 셈
_EPISODE = 600.0
# 매도 접수 뒤 잔고에 반영되기를 기다리는 시간(초) — 이보다 오래 남아 있으면 미체결, 이만큼 이어서 안 보이면 체결로 봄
_GRACE = 30.0
# 매도가 거부되는 종목이 잔고에 이만큼(초) 이어서 안 보이면 이미 팔린 것으로 봄 — 체결 판정보다 길게 (잘못 놓으면 손절 감시가 끊김)
_GONE = 90.0
# 안 보인다고 인정하는 데 필요한 조회 횟수 — 조회가 뜸할 때(장마감 60초 간격, 매수 스캔 뒤)는 빈 응답 두 번만으로도 위 시간을 넘김
_BLANKS = 3
# 체결 확인용 잔고 조회 간격(초) — 실패한 조회는 오래 걸릴 수 있어 더 늦춤 (손절 감시가 밀리지 않게)
_POLL = 10.0
_POLL_FAULT = 30.0
# 체결 확인용 조회 1건의 상한(초)
_LOOKUP = 5.0
# 매수가 덜 들어온 종목을 판 뒤 첫 확인까지의 간격(초) — 판 주식이 빠진 걸 먼저 봐 두면 뒤에 들어온 주식과 헷갈리지 않음
_GLANCE = 2.0
# 덜 들어온 매수가 있어 청산을 자주 다시 시도할 때, 잔고 조회 실패 알림의 최소 간격(초) — 같은 알림은 1분에 한 번
_MUTE = 50.0


# 되풀이되는 매도 실패를 알릴 차례 — 1·3회째와 10회마다
def cadence(n: int) -> bool:
    return n in (1, 3) or n % 10 == 0


# KIS의 확정 거부인지 — 관문(EGW) 오류는 주문이 계좌까지 닿지 못한 것이고, 사유 코드 없는 응답은 결과를 모르는 것이라 뺌
def denial(data: dict | None) -> bool:
    code = str((data or {}).get("msg_cd") or "")
    return bool(code) and not code.startswith("EGW")


# 보유 종목의 손절/익절을 감시하고 청산
class RiskMonitor:
    # broker(Quotes/Orders/Account) + 포지션/기록/알림 협력자 주입
    def __init__(self, broker, positions, journal, notifier, names: dict[str, str]) -> None:
        self.broker = broker
        self.positions = positions
        self.journal = journal
        self.notifier = notifier
        self.names = names
        self._sl_fails: dict[str, int] = {}
        # 종목별 (이어지는 매도 실패 횟수, 마지막 실패 시각, 그 실패가 KIS의 확정 거부인지)
        self._sell_fails: dict[str, tuple[int, float, bool]] = {}
        # 마지막 알림이 매도 실패였던 종목 — 다음 접수를 반드시 알림
        self._told: set[str] = set()
        # 직전 조회까지 잔고에 이어서 없던 종목의 (처음 조회 시각, 마지막 조회 시각, 조회 횟수)
        self._absent: dict[str, tuple[float, float, int]] = {}
        self._spare: dict[str, tuple[float, int]] = {}
        self._risk_last: float = 0.0
        self._settle_next: float = 0.0
        self._warn_next: float = 0.0

    # 봇 시작 시 카운터 초기화
    def blank(self) -> None:
        self._sl_fails = {}
        self._sell_fails = {}
        self._told = set()
        self._absent = {}
        self._spare = {}
        self._risk_last = 0.0
        self._settle_next = 0.0
        self._warn_next = 0.0

    # 손절 평가 실패 누적 — 연속 3회 시 경보, 이후 20회마다 재경보
    async def slfail(self, code: str, info: dict, err: Exception) -> None:
        n = self._sl_fails.get(code, 0) + 1
        self._sl_fails[code] = n
        logger.warning("Stop-loss check failed (%s, consecutive=%s): %s", code, n, err)
        if n % 20 == 3:
            name = info.get("name") or self.names.get(code, code)
            await self.alarm(f"[손절 모니터링 장애] {name}({code}) 시세 조회 {n}회 연속 실패")

    # 손절/익절 체크 게이트 — 최소 2초 간격 스로틀 (틱 이벤트 즉시 반응)
    async def riskgate(self) -> None:
        if not self.positions.slots():
            return
        if time.monotonic() - self._risk_last < 2.0:
            return
        self._risk_last = time.monotonic()
        await self.risk()
        await self.settlement()

    # 손절/익절 모니터링 (동적 손절 지원)
    async def risk(self) -> None:
        for code, info in list(self.positions.bought.items()):
            if self.cooldown(code):
                continue
            try:
                sp = info.get("stop_price")
                try:
                    should_stop, pnl, cp = await stoploss(
                        self.broker, code, info["avg_price"],
                        structural_price=sp,
                        fallback_pct=settings.stop_loss_pct,
                    )
                except Exception as err:
                    await self.slfail(code, info, err)
                    continue
                self._sl_fails.pop(code, None)

                if should_stop:
                    label = f"구조적 {sp:,.0f}" if sp else f"{settings.stop_loss_pct}%"
                    title = f"[손절] {info['name']}({code}) 수익률 {pnl:.2f}% (기준: {label})"
                    await self.liquidation(code, info["name"], info["qty"], "stop", cp, pnl, title)
                    continue

                # 익절 체크
                if pnl >= settings.take_profit_pct:
                    title = f"[익절] {info['name']}({code}) 수익률 +{pnl:.2f}% ≥ +{settings.take_profit_pct}%"
                    await self.liquidation(code, info["name"], info["qty"], "profit", cp, pnl, title)

            except Exception as e:
                logger.error(f"Holdings check error ({code}): {e}")
                await self.setback(code, info.get("name", code), info.get("qty", 0), 0, f"처리 오류({errkind(e)})")

    # 이어지는 매도 실패 횟수 — 접수돼도 지우지 않고 체결·제거 때 지움 (접수 뒤 소멸이 되풀이돼도 알림이 넘치지 않게)
    def streak(self, code: str) -> int:
        n, last, _ = self._sell_fails.get(code, (0, 0.0, False))
        return n if time.monotonic() - last < _EPISODE else 0

    # 매도 실패 뒤 재시도 대기 중인지
    def cooldown(self, code: str) -> bool:
        n = self.streak(code)
        if n == 0:
            return False
        _, last, firm = self._sell_fails[code]
        steps = _RETRY if firm else _RETRY[:-1]
        return time.monotonic() - last < steps[min(n, len(steps)) - 1]

    # 매도 실패(거부·결과 불명·주문 소멸) 누적 — 포기하지 않고 간격만 늘림, 알림·기록은 차례이거나 loud일 때만 (주문 감사 로그엔 전부 남음)
    async def setback(self, code: str, name: str, qty: int, cp: int, why: str, loud: bool = False, firm: bool = False) -> None:
        n = self.streak(code) + 1
        self._sell_fails[code] = (n, time.monotonic(), firm)
        logger.warning("Sell failed (%s, consecutive=%s): %s", code, n, why)
        if loud or cadence(n):
            self._told.add(code)
            await self.record(code, name, qty, cp, False, f" — {why} · 연속 {n}회째, 계속 재시도")

    # 매도 1건 — 접수되면 기록보다 먼저 체결 대기로 옮김 (기록·알림 실패나 봇 중지로 보유에 남으면 같은 종목 재매도)
    # 사유 알림(title)은 주문 뒤에, 실패가 이어지는 중엔 생략 (알림 전송이 느려도 매도가 밀리지 않게)
    async def liquidation(self, code: str, name: str, qty: int, reason: str, cp: int, pnl: float | None, title: str = "") -> None:
        n = self.streak(code)
        why, firm = "", False
        try:
            result = await self.broker.sale(code, qty)
            if not result["success"]:
                why, firm = f"거부({refusal(result.get('data'))})", denial(result.get("data"))
        except Exception as e:
            logger.error("Sell order error (%s): %s", code, e)
            why = f"주문 결과 불명({errkind(e)})"
        if not why:
            self.positions.handoff(code, qty)
            # 매도 전부터 잔고에 안 보였다면 그 시간은 체결의 근거가 아님
            self._absent.pop(code, None)
            if code in self.positions.buying:
                self._settle_next = time.monotonic() + _GLANCE
            wfout(code, reason, cp, qty, pnl)
        if title and n == 0:
            await self.alarm(title)
        if why:
            await self.setback(code, name, qty, cp, why, firm=firm)
        else:
            # 실패가 이어지던 중의 접수는 실패를 알린 뒤 한 번만 알림
            quiet = n > 0 and code not in self._told
            self._told.discard(code)
            await self.record(code, name, qty, cp, True, quiet=quiet)

    # 체결 확인 — 매수·매도 체결 대기나 매도 실패가 이어지는 종목이 있을 때만 잔고를 한 번 조회해 함께 대조
    async def settlement(self) -> None:
        # 늦었다고 알린 매수가 다 들어옴 — 스캔·점검·체결 확인 중 어디서 봤든 여기서 한 번 알림
        while self.positions.belated:
            await self.alarm(f"[매수 체결 확인] {self.positions.belated.pop(0)} — 주문한 수량이 모두 잔고에서 확인됨")
        if not (self.positions.buying or self.positions.selling or any(self.streak(c) for c in self.positions.bought)):
            self._absent = {}
            return
        if time.monotonic() < self._settle_next:
            return
        try:
            items, _ = await asyncio.wait_for(self.broker.holdings(), _LOOKUP)
            await self.tally(items)
            await self.dismissal()
            self._settle_next = time.monotonic() + _POLL
        except Exception as e:
            # 확인 실패를 체결로 보지 않음 — 대기를 유지하고 오래되면 경보 (예외를 올리면 손절 감시 루프가 멈춤)
            logger.warning("Settlement check failed: %s", e)
            self._absent = {}
            self._settle_next = time.monotonic() + _POLL_FAULT
            for tag, orders in (("[매도 체결 미확인]", self.positions.selling), ("[매수 체결 미확인]", self.positions.buying)):
                for code, info in list(orders.items()):
                    if time.time() - info["sent"] >= _GRACE:
                        await self.overdue(code, info, tag, f"잔고 확인 실패({errkind(e)}), 계속 확인")

    # 조회 한 번 더 반영한 기록 — 직전 조회와 너무 가까우면 캐시에 남은 같은 응답일 수 있어 세지 않음
    def miss(self, code: str, now: float) -> tuple[float, float, int]:
        first, last, count = self._absent.get(code, (now, now, 0))
        return (first, last, count) if count and now - last < _POLL else (first, now, count + 1)

    # 잔고에 이어서 없던 시간(초) — 실제로 조회한 시각끼리의 차이, 조회 횟수가 모자라면 0
    def absence(self, code: str) -> float:
        first, last, count = self._absent.get(code, (0.0, 0.0, 0))
        return last - first if count >= _BLANKS else 0.0

    # 매도에 넘겼는데 걸려 있지도 않은 주식 — 처음 본 시각과 그 뒤로 가장 적었던 수량 (방금 판 주식은 곧 빠지므로 섞이지 않음)
    def residue(self, code: str, n: int, now: float) -> tuple[float, int]:
        since, low = self._spare.get(code, (now, n))
        return since, min(low, n)

    # 잔고 대조 — 이어서 안 보이면 체결, 남았으면 주문가능수량으로 걸린 주문과 사라진 주문을 구분
    async def tally(self, items: dict[str, dict]) -> None:
        # 응답을 못 받은 매도가 걸려 있으면 그만큼 먼저 체결 대기로 옮김 — 그래야 뒤이어 들어온 매수를 가려냄
        for code in list(self.positions.buying):
            held, free = lots(items.get(code))
            stake = self.positions.stake(code)
            stuck = min(held - free - self.positions.selling.get(code, {}).get("open", 0), stake)
            if self.streak(code) and stuck > 0:
                await self.standoff(code, stuck, min(stake - stuck, free))
        known = set(self.positions.buying)
        self.positions.intake(items)
        now = time.monotonic()
        codes = [*self.positions.selling, *(c for c in self.positions.bought if self.streak(c))]
        self._absent = {c: self.miss(c, now) for c in codes if lots(items.get(c))[0] <= 0}
        spare = {c: lots(items.get(c))[1] - self.positions.stake(c) for c in self.positions.selling}
        self._spare = {c: self.residue(c, n, now) for c, n in spare.items() if n > 0}
        for code, info in list(self.positions.selling.items()):
            name = info.get("name") or self.names.get(code, code)
            held, free = lots(items.get(code))
            if held <= 0:
                # 한두 번 비어 보인 건 잘못 온 응답일 수 있음 — 체결로 넘기면 남은 주식의 손절 감시가 끊김
                if self.absence(code) < _GRACE:
                    continue
            # 판 주식이 다 빠졌고 남은 건 새로 들어온 매수라고 이번 조회에서 확인했으면(open 0) 더 기다릴 것 없이 매도 종료
            elif info.get("open") != 0 or code not in known:
                left, rest = held - self.positions.stake(code), 0
                age = time.time() - info["sent"]
                if age < _GRACE or (left > 0 and free < held):
                    # 매도가 이어진 종목은 걸려 있지 않은 채 30초가 지난 몫만 먼저 되돌림 — 안 그러면 다음 매도나 걸린 주문에 가려 계속 손절 밖
                    # 매도가 하나뿐이면 기다림 (걸린 주문 옆의 수동 보유분을 건드리지 않음)
                    since, idle = self._spare.get(code, (now, 0))
                    chained = info.get("least", 0) < info.get("open", 0) or now - since > age
                    if now - since < _GRACE or not chained:
                        # 취소·재주문하지 않음 — 하한가 잔량은 먼저 낸 주문부터 체결되고, 겹쳐 내면 수동 보유분까지 팔림
                        if age >= _GRACE:
                            await self.overdue(code, info, "[매도 미체결]", f"잔고 {left}주 남음, 주문이 걸려 있어 체결 대기")
                        continue
                    left, rest = idle, left - idle
                if left > 0:
                    qty = min(left, info["qty"])
                    self.positions.remnant(code, qty, rest)
                    self._spare.pop(code, None)
                    cp = int(items[code].get("current_price") or 0)
                    doubt = " (덜 들어온 매수가 있어 새로 들어온 주식일 수도 있음)" if code in self.positions.buying else ""
                    await self.setback(code, name, qty, cp, f"접수 뒤 {left}주 남음, 걸린 주문 없음{doubt}", loud=bool(info.get("late")))
                    continue
            self.positions.remnant(code, 0)
            self.closure(code)
            logger.info("Sell filled (%s)", code)
            if info.get("late"):
                await self.alarm(f"[매도 체결 확인] {name}({code}) {info['qty']}주")

        for code, info in list(self.positions.bought.items()):
            held, free = lots(items.get(code))
            if not self.streak(code) or held <= 0:
                continue
            if free <= 0:
                await self.standoff(code, min(held, info["qty"]))
            elif free < info["qty"]:
                self.positions.trim(code, free)

        for code, order in list(self.positions.buying.items()):
            if time.time() - order["sent"] >= _GRACE:
                await self.overdue(code, order, "[매수 미체결]", "아직 잔고에 안 보임, 들어오는 대로 손절·장마감 청산 대상에 넣음")

    # 이미 팔린 종목의 추적 종료 — 잔고에 이어서 없고, 그동안 KIS가 매도를 거부했을 때만 (응답 없음·관문 오류는 근거가 아님)
    async def dismissal(self) -> None:
        for code, info in list(self.positions.bought.items()):
            _, last, firm = self._sell_fails.get(code, (0, 0.0, False))
            if self.absence(code) >= _GONE and firm and last > self._absent[code][0]:
                self.positions.drop(code)
                self.closure(code)
                name = info.get("name") or self.names.get(code, code)
                await self.alarm(f"[매도 대상 없음] {name}({code}) — 매도가 거부되고 잔고에도 없어 추적 종료 (이미 매도된 것으로 보임)")

    # 응답을 못 받은 앞 주문이나 수동 주문이 이미 걸려 있음 — 재주문 대신 그 주문을 기다림 (안 걸린 몫 kept는 계속 추적)
    async def standoff(self, code: str, qty: int, kept: int = 0) -> None:
        self.positions.handoff(code, qty, kept)
        await self.overdue(code, self.positions.selling[code], "[매도 대기]", "이미 걸린 매도 주문이 있어 재주문을 멈추고 체결 대기")

    # 체결 대기가 길어짐 — 알린 수량보다 늘지 않으면 되풀이하지 않음 (알린 수량도 저장해 재기동 때 되풀이하지 않음)
    async def overdue(self, code: str, info: dict, tag: str, why: str) -> None:
        if info.get("late", 0) >= info["qty"]:
            return
        info["late"] = info["qty"]
        self.positions.snap()
        await self.alarm(f"{tag} {self.positions.title(code)} {info['qty']}주 — {why}")

    # 매도가 끝난 종목의 실패 횟수를 지움
    def closure(self, code: str) -> None:
        self._sell_fails.pop(code, None)
        self._told.discard(code)

    # 매도 기록 — 거래 파일·체결 알림 실패는 따로 경보하고 예외를 올리지 않음 (매도 접수 여부는 이미 정해짐)
    async def record(self, code: str, name: str, qty: int, cp: int, ok: bool, note: str = "", quiet: bool = False) -> None:
        try:
            await self.journal.rec(code, name, "sell", qty, cp, ok, note, quiet)
        except Exception as e:
            logger.error("Sell record failed (%s): %s", code, e)
            await self.alarm(f"[매도 기록 오류] {name}({code}) {qty}주 {'매도 접수' if ok else '매도 실패'} — 거래 기록·체결 알림 중 오류: {errkind(e)}")

    # 알림 — 전송 실패는 로그만 (알림 채널 오류가 매도를 막지 않게)
    async def alarm(self, text: str) -> None:
        try:
            await self.notifier.msg(text)
        except Exception as e:
            logger.error("Risk alert failed: %s", e)

    # 장 마감 전 보유 종목 일괄 매도 — 대기 매수도 잔고와 대조해 넣음 (마지막 스캔 뒤 체결분도 청산 대상), 재시도 간격은 보지 않음
    async def sellpos(self) -> None:
        items: dict[str, dict] = {}
        try:
            items, _ = await self.broker.holdings()
            await self.tally(items)
            self.positions.recon(items)
        except Exception as e:
            # 잔고를 몰라도 추적 수량으로 매도 — 확인을 기다리다 청산 시간을 넘기면 오버나이트
            logger.error("EOD holdings check failed: %s", e)
            self._absent = {}
            if not self.positions.buying or time.monotonic() >= self._warn_next:
                self._warn_next = time.monotonic() + _MUTE
                await self.alarm(f"[장마감 청산 오류] 잔고 확인 실패({errkind(e)}) — 추적 수량으로 매도")
        for code, info in list(self.positions.bought.items()):
            row = items.get(code, {})
            qty = lots(row)[1] or int(info.get("qty") or 0)
            if qty <= 0:
                self.positions.drop(code)
                continue
            name = info.get("name") or self.names.get(code, code)
            cp, avg = int(row.get("current_price") or 0), int(info.get("avg_price") or 0)
            pnl = (cp - avg) / avg * 100 if cp > 0 and avg > 0 else None
            await self.liquidation(code, name, qty, "eod", cp, pnl)
        # 추적 종료는 주문을 낸 뒤에 — 먼저 놓으면 잘못 온 빈 잔고 때문에 팔지 않고 넘어감
        await self.dismissal()
