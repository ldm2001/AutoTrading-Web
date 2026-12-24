# 멀티팩터 자동매매 봇 — 매수/손절/익절/장마감 청산 루프
import asyncio
import datetime
import logging
from collections.abc import Callable
from config import settings
from service.trading.notifier import Notifier, errkind
from service.kis import KIS, NAMES, kis
from service.trading.entryengine import EntryEngine
from service.trading.journal import TradeJournal
from service.trading.positionbook import PositionBook
from service.trading.riskmonitor import RiskMonitor
from service.trading.strategy import poolgate
from service.market.holidays import clock, mkt, unregistered
from service.market.tick_queue import TickQueue, tick_q
from service.trading.watchlist import symbols as watchsyms
from service.infra.event_bus import bus

logger = logging.getLogger(__name__)

# 예외 재시작 백오프 (초) — 길이 = 최대 재시도 횟수
_BACKOFF = (30, 120, 600)
# 장마감 청산 잔여 재시도 간격 (초) — 15:15~15:20 창에서 최대 5회
_EOD_RETRY = 60
# 매수가 덜 들어온 종목이 있을 때의 장마감 재확인 간격 (초) — 잔고 캐시(10초)보다 길어야 새 잔고를 봄
_EOD_POLL = 12
# 15:20 뒤 접수된 매도의 체결 확인을 기다리는 최대 시간(초)
_CONFIRM = 60
# 예측 프리워밍 실패 후 재시도 간격 (초) — 루프가 5초마다 돌아도 같은 경고를 쏟아내지 않음
_WARM_RETRY = 600
# 정상 운전 기준 (초) — 루프가 이만큼 돈 뒤의 예외는 새 장애로 보고 재시작 횟수를 처음부터 (하루 누적 4번째 예외에 그날 매매가 멈추지 않게)
_STEADY = 1800

# Bot 클래스 — 매수/손절/익절/장마감 자동매매 루프
class Bot:
    # 봇 상태 초기화 — running/bought/logs/콜백 세팅
    def __init__(
        self,
        broker: KIS,
        queue: TickQueue,
        names: dict[str, str],
        scan: Callable[[], list[str]],
    ) -> None:
        self.broker = broker
        self.queue = queue
        self.names = names
        self.scan = scan
        self.running: bool = False
        self._task: asyncio.Task | None = None
        self.notifier = Notifier()
        self.positions = PositionBook(self.broker, self.names)
        self.journal = TradeJournal(self.notifier, self.positions.snap)
        self.risks = RiskMonitor(self.broker, self.positions, self.journal, self.notifier, self.names)
        self.entries = EntryEngine(self.broker, self.positions, self.journal, self.notifier, self.names)
        self._tick_event = asyncio.Event()
        self._last_tick_code: str = ""
        self._unsub_tick: Callable | None = None
        self.crashed: bool = False
        self._soldout: bool = False
        self._sell_next: datetime.datetime | None = None
        # 휴장일 미등록 경보를 마지막으로 검사한 날 — 재기동해도 같은 날 중복 경보 없음
        self._cal_day: datetime.date | None = None
        # 예측 프리워밍 예약을 끝낸 날 — 개장일 하루 1회 (실패한 날은 기록하지 않음)
        self._warm_day: datetime.date | None = None
        # 예측 프리워밍 실패 뒤 다시 시도할 시각 (None이거나 지났으면 바로)
        self._warm_next: datetime.datetime | None = None
        # 이미 알린 미추적 보유 — 기동 복원 대조·장중 잔고 점검이 같은 종목을 거듭 알리지 않음
        self._strays: set[str] = set()

    # 보유 포지션 상태 (PositionBook 위임 — 공개/테스트 호환)
    @property
    def bought(self) -> dict[str, dict]:
        return self.positions.bought

    @bought.setter
    def bought(self, v: dict[str, dict]) -> None:
        self.positions.bought = v

    @property
    def pendbuys(self) -> set[str]:
        return self.positions.pending_buys

    @pendbuys.setter
    def pendbuys(self, v: set[str]) -> None:
        self.positions.pending_buys = v

    # Redis 영속 위임 (재시작 복원 — supervisor/테스트 시임)
    def redo(self) -> None:
        self.positions.redo()

    # 봇 시작 — 오늘 거래 내역 복원 후 루프 실행
    async def boot(self) -> None:
        if self.running:
            return
        self.running = True
        self.crashed = False
        self.positions.blank()
        self.risks.blank()
        self.redo()
        self.journal.recovery()

        # 복원 대조 — 봇 미추적 보유 경보 (bot:state 유실·수동 보유 가시화), 실패해도 기동 계속
        self._strays = set()
        try:
            stray = await self.positions.untracked()
            if stray:
                names = ", ".join(f"{i.get('name') or self.names.get(c, c)}({c})" for c, i in stray.items())
                await self.msg(f"[복원 대조] 봇 미추적 보유 {len(stray)}종목 — {names} (손절/익절/장마감 청산 제외)")
                self._strays.update(stray)
        except Exception as e:
            logger.warning("Untracked holdings check failed: %s", e)

        now = clock()
        await self.calendar(now.date())
        self.warmpred(now)

        await self.queue.boot()

        # 이벤트 버스 구독 — tick 이벤트로 보유종목 실시간 체크
        def tickcb(_event: str, data: dict) -> None:
            if data and data.get("code") in self.bought:
                self._last_tick_code = data["code"]
                self._tick_event.set()
        self._unsub_tick = bus.on("tick", tickcb)

        self._task = asyncio.create_task(self.supervisor())
        await self.msg(f"=== 자동매매 시작 ({'모의투자' if settings.mock else '실전투자'}) ===")

    # 봇 중지 — tick 핸들러 해제 후 봇 루프 종료
    async def shutdown(self) -> None:
        self.running = False
        if self._unsub_tick:
            self._unsub_tick()
            self._unsub_tick = None
        if self._task:
            self._task.cancel()
            self._task = None
        await self.msg("=== 자동매매 종료 ===")

    # 기동 점검 — 서버가 봇 꺼진 채 뜨면(재배포·OOM·크래시 재시작) 보유 종목 경보, 이 상태에선 손절·익절·장마감 청산이 돌지 않음
    async def standby(self, ready: bool = True) -> None:
        if self.running:
            return
        if not ready:
            await self.alarm("[기동 점검 실패] KIS 인증 실패 — 보유 확인 못 함, 봇 꺼짐 (손절/익절/장마감 청산 없음)")
            return
        try:
            items, _ = await self.broker.holdings()
        except Exception as e:
            logger.warning("Standby holdings check failed: %s", e)
            # 조회 중 봇이 켜졌으면 '봇 꺼짐'은 오보 — 켜진 봇은 boot()의 복원 대조가 맡음
            if not self.running:
                # httpx 상태 오류 문자열엔 요청 URL(CANO=계좌번호 전체)이 들어 있어 디스코드엔 종류·상태 코드만
                await self.alarm(f"[기동 점검 실패] 잔고 조회 실패({errkind(e)}) — 보유 확인 못 함, 봇 꺼짐 (손절/익절/장마감 청산 없음)")
            return
        if not items or self.running:
            return
        names = ", ".join(f"{i.get('name') or self.names.get(c, c)}({c})" for c, i in items.items())
        await self.alarm(f"[봇 꺼진 채 기동] 보유 {len(items)}종목 — {names} (손절/익절/장마감 청산 없음 — 봇 시작 또는 직접 확인)")

    # 현재 봇 상태 반환 (실행 여부, 보유 종목, 오늘 거래 내역)
    def status(self) -> dict:
        return {
            "is_running": self.running,
            "crashed": self.crashed,
            "bought_list": list(self.bought.keys()),
            "today_trades": self.journal.logs,
            "watch_count": len(self.scan()),
            "plan": {
                "target_buy_count": settings.target_buy_count,
                "buy_percent": settings.buy_percent,
                "stop_loss_pct": settings.stop_loss_pct,
                "take_profit_pct": settings.take_profit_pct,
                "buy_score_threshold": settings.buy_score_threshold,
                "market_filter": "risk_off·지수 미확인 시 신규매수 차단",
            },
        }

    # 알림 위임 — Notifier가 로그/Discord/WS 라우팅
    async def msg(self, text: str) -> None:
        await self.notifier.msg(text)

    # 경보 — 알림 실패는 로그만 (경보 경로 예외가 손절 감시 루프를 멈추지 않게)
    async def alarm(self, text: str) -> None:
        try:
            await self.msg(text)
        except Exception as e:
            logger.warning("Alert failed: %s", e)

    # 공개 호환 — main이 bot.onmessage로 주입 → Notifier로 라우팅
    @property
    def onmessage(self) -> Callable | None:
        return self.notifier.onmessage

    @onmessage.setter
    def onmessage(self, cb: Callable | None) -> None:
        self.notifier.onmessage = cb

    # 공개 호환 — main이 bot.ontrade로 주입 → TradeJournal로 라우팅
    @property
    def ontrade(self) -> Callable | None:
        return self.journal.ontrade

    @ontrade.setter
    def ontrade(self, cb: Callable | None) -> None:
        self.journal.ontrade = cb

    # 대기 매수 재대조 위임 (supervisor 재시작 경로 + 테스트 시임)
    async def pend(self) -> None:
        await self.positions.pend()

    # 장마감 청산 위임 (RiskMonitor)
    async def sellpos(self) -> None:
        await self.risks.sellpos()

    # 손절 카운터 상태 (RiskMonitor 위임 — 테스트 호환)
    @property
    def slfails(self) -> dict[str, int]:
        return self.risks._sl_fails

    @slfails.setter
    def slfails(self, v: dict[str, int]) -> None:
        self.risks._sl_fails = v

    @property
    def risklast(self) -> float:
        return self.risks._risk_last

    @risklast.setter
    def risklast(self, v: float) -> None:
        self.risks._risk_last = v

    # 손절/익절 감시 위임 (RiskMonitor)
    async def riskgate(self) -> None:
        await self.risks.riskgate()

    # 휴장일 테이블 미등록 경보 — 기동 시·날짜가 바뀐 뒤 첫 호출에 1회, 실패는 로그만 (기동·루프 비차단)
    async def calendar(self, today: datetime.date) -> None:
        if today == self._cal_day:
            return
        self._cal_day = today
        try:
            years = unregistered(today)
            if years:
                listed = ", ".join(f"{y}년" for y in years)
                await self.msg(f"[휴장일 미등록] {listed} KRX 휴장일 테이블이 없습니다. 주말만 휴장으로 판정합니다")
        except Exception as e:
            logger.warning("Holiday table alert failed: %s", e)

    # 장 시작 전 워치리스트 예측 프리워밍 — use_prediction=True·개장일에 하루 1회 비동기 예약 (첫 스캔 캐시 미스 방지)
    # 매매에 쓸 수 있는 공용 모델(poolgate 열림)이 읽혀 있을 때만 — 없거나 검증 전이면 점수에 못 쓰는 종목별 즉석 학습을 줄줄이 돌리지 않음
    # 예약을 끝낸 날만 기록: 문이 닫힌 날은 기록하지 않고, 실패하면 _WARM_RETRY초 뒤 처음부터 다시 (진행 중·최근 실패 종목은 warmup이 건너뜀)
    def warmpred(self, now: datetime.datetime) -> None:
        today = now.date()
        if not settings.use_prediction or today == self._warm_day or not mkt(today):
            return
        if self._warm_next is not None and now < self._warm_next:
            return
        try:
            if poolgate():
                return
            from service.ai.predict import predictor
            for sym in self.scan():
                if predictor.cached(sym) is None:
                    predictor.warmup(sym)
            self._warm_day = today
        except Exception as e:
            self._warm_next = now + datetime.timedelta(seconds=_WARM_RETRY)
            logger.warning("Prediction pre-warm failed: %s", e)

    # 장중 잔고 점검 — 추적 수량·평단을 잔고에 맞추고(분할·지연 체결), 새로 생긴 미추적 보유는 1회 경보, 실패는 로그만 (루프 계속, False)
    async def checkup(self) -> bool:
        try:
            items, _ = await self.broker.holdings()
            self.positions.recon(items)
            known = self.positions.slots() | set(self._strays)
            fresh = {c: i for c, i in items.items() if c not in known}
            if fresh:
                names = ", ".join(f"{i.get('name') or self.names.get(c, c)}({c}) {i.get('qty', 0)}주" for c, i in fresh.items())
                await self.msg(f"[잔고 대조] 봇 미추적 보유 {len(fresh)}종목 — {names} (손절/익절/장마감 청산 제외, 수동 확인 필요)")
                self._strays.update(fresh)
            return True
        except Exception as e:
            logger.warning("Holdings checkup failed: %s", e)
            return False

    # 장중 여부 (개장일 09:05~15:15, 한국 시각)
    def hours(self) -> bool:
        now = clock()
        if not mkt(now.date()):
            return False
        t_start = now.replace(hour=9, minute=5, second=0, microsecond=0)
        t_sell = now.replace(hour=15, minute=15, second=0, microsecond=0)
        return t_start <= now < t_sell

    # 손절/익절 모니터링 위임 (RiskMonitor)
    async def risk(self) -> None:
        await self.risks.risk()

    # 매수 진입 위임 (EntryEngine)
    async def ent(self, sym: str, buy_amount: float) -> None:
        await self.entries.ent(sym, buy_amount)

    # 매수 스캔 1회 — 대기 매수 재대조(게이트와 무관하게 손절 감시 편입) → 국면 게이트 → 진입
    # 조회 실패(잔고·예수금 등)는 경보 후 이번 회차만 건너뜀 — 루프로 번지면 재시작 대기(30·120·600초) 동안 손절 감시가 멈춤
    async def sweep(self) -> None:
        try:
            await self.pend()
            if not await self.entries.gate():
                return
            total_cash = await self.broker.cash()
            buy_amount = total_cash * settings.buy_percent
            for sym in self.scan():
                # 대기 매수(결과 불명 포함)도 한도에 셈 — 체결됐을 수 있어 bought만 세면 한도를 넘겨 삼
                if len(self.positions.slots()) >= settings.target_buy_count:
                    break
                if sym in self.positions.slots():
                    continue
                await self.ent(sym, buy_amount)
                await asyncio.sleep(1)
        except Exception as e:
            logger.warning("Buy scan failed: %s", e)
            await self.alarm(f"[매수 스캔 건너뜀] {errkind(e)} — 손절 감시는 계속, 다음 5분 스캔에서 다시 시도")

    # 다음 장마감 청산까지의 간격(초) — 매수가 덜 들어왔으면 짧게 (60초를 기다리면 15:19대 마지막 회차 뒤에 들어온 몫을 못 팖)
    def pace(self) -> int:
        return _EOD_POLL if self.positions.buying else _EOD_RETRY

    # 장마감 청산 1회 시도 — 예외는 경보 후 False (루프로 전파되면 15:15 이후라 재시작 없이 종료), 체결까지 확인돼 남은 종목이 없으면 True
    async def eod(self) -> bool:
        try:
            await self.sellpos()
        except Exception as e:
            logger.exception("EOD liquidation failed")
            await self.alarm(f"[장마감 청산 오류] {errkind(e)} — {self.pace()}초 후 재시도")
            return False
        return not self.positions.slots()

    # 장마감 청산 + 종료 판정 — 15:15~15:20 잔여 있으면 재시도, 15:20 이후 체결을 확인하고 잔여 경보 후 True (루프 종료)
    # 알림은 전부 alarm — 전송 예외가 루프로 번지면 15:15 이후라 재시작 없이 청산 전에 끝나 보유째 오버나이트
    async def closeout(self, now: datetime.datetime) -> bool:
        t_sell = now.replace(hour=15, minute=15, second=0, microsecond=0)
        t_exit = now.replace(hour=15, minute=20, second=0, microsecond=0)
        if t_sell < now < t_exit and not self._soldout:
            if self._sell_next is None or now >= self._sell_next:
                if self._sell_next is None:
                    await self.alarm("[장마감] 보유 종목 일괄 매도")
                self._soldout = await self.eod()
                self._sell_next = now + datetime.timedelta(seconds=self.pace())
        if now > t_exit:
            await self.risks.settlement()
            slots = self.positions.slots()
            # 접수된 매도만 남았으면 체결 확인을 잠시 더 기다림 — 바로 끝내면 팔린 종목도 미완료로 알림 (못 판 보유가 있으면 바로 경보)
            if slots and slots == set(self.positions.selling) and now < t_exit + datetime.timedelta(seconds=_CONFIRM):
                return False
            held = set(self.positions.bought) | set(self.positions.selling)
            if held:
                left = ", ".join(self.positions.label(c) for c in sorted(held))
                await self.alarm(f"[장마감 청산 미완료] {left} — 오버나이트 보유, 수동 확인 필요")
            # 매수만 덜 확인된 종목 — 이미 다 팔았는데 수량을 가려내지 못했을 수도 있어 보유라고 하지 않음
            if slots - held:
                left = ", ".join(self.positions.title(c) for c in sorted(slots - held))
                await self.alarm(f"[장마감 매수 미확인] {left} — 마지막으로 본 잔고엔 없음, 남은 매수 주문이 장 마감(15:30) 때 체결될 수 있어 수동 확인 필요")
            # 장부와 상관없이 잔고를 마지막으로 한 번 더 대조 — 놓친 체결이 조용히 다음 날로 넘어가지 않게
            if not await self.checkup():
                await self.alarm("[장마감 잔고 확인 실패] 남은 보유가 있는지 확인하지 못함 — 수동 확인 필요")
            await self.alarm("프로그램을 종료합니다.")
            return True
        return False

    # 슈퍼바이저 — loop 예외 시 경보 + 바운드 재시작 (장중 한정), 종료 시 구독 정리
    # 재시작 횟수는 연속 장애 기준 — 그 회차가 _STEADY초 이상 정상으로 돈 뒤의 예외면 처음부터 다시 셈
    async def supervisor(self) -> None:
        attempts = 0
        try:
            while True:
                began = clock()
                try:
                    await self.loop()
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # 오래 정상으로 돈 회차의 예외는 직전 장애와 별개 — 기동 이후가 아니라 이번 회차 시간으로 잼 (곧바로 거듭 죽으면 그대로 포기)
                    if clock() - began >= datetime.timedelta(seconds=_STEADY):
                        attempts = 0
                    held = ", ".join(self.positions.label(c) for c in sorted(self.positions.slots())) or "없음"
                    logger.exception("Bot crashed")
                    # 경보 전송 예외가 새면 재시작도 crashed 표시도 없이 끝나 정상 정지처럼 보임 — 전부 alarm
                    await self.alarm(f"[봇 비정상 정지] {errkind(e)} — 보유: {held}")
                    giveup = attempts >= len(_BACKOFF)
                    if not settings.bot_restart_on_crash or giveup or not self.hours():
                        self.crashed = True
                        if giveup:
                            await self.alarm(f"[봇 재시작 포기] {len(_BACKOFF)}회 초과 — 수동 확인 필요")
                        break
                    attempts += 1
                    await self.alarm(f"[봇 재시작 {attempts}/{len(_BACKOFF)}] {_BACKOFF[attempts - 1]}초 후 재시도")
                    await asyncio.sleep(_BACKOFF[attempts - 1])
                    self.redo()
                    # 재대조 실패가 재시작을 막지 않게 — 다음 스캔 sweep()이 다시 재대조
                    try:
                        await self.pend()
                    except Exception as pe:
                        logger.warning("Pending reconcile on restart failed: %s", pe)
        finally:
            self.running = False
            if self._unsub_tick:
                self._unsub_tick()
                self._unsub_tick = None

    # 기동 요약 — 잔고·예수금 안내, 실패는 경보만 (요약 때문에 손절 감시 루프가 못 뜨지 않게)
    async def summary(self) -> None:
        try:
            total_cash = await self.broker.cash()
            items, evaluation = await self.broker.holdings()

            buy_amount = total_cash * settings.buy_percent

            lines = ["==== 보유잔고 ===="]
            if items:
                for code, info in items.items():
                    name = info["name"]
                    qty = info["qty"]
                    avg = info.get("avg_price", 0)
                    cur = info.get("current_price", 0)
                    eval_amt = info.get("eval_amount", cur * qty)
                    pnl = info.get("profit_loss_percent", 0)
                    lines.append(
                        f"  {name}({code}) {qty}주 | "
                        f"매입 {avg:,}원 → 현재 {cur:,}원 | "
                        f"평가 {eval_amt:,}원 ({pnl:+.2f}%)"
                    )
            else:
                lines.append("  보유 종목 없음")
            lines.append(f"주식 평가: {int(evaluation.get('scts_evlu_amt', '0')):,}원")
            lines.append(f"평가 손익: {int(evaluation.get('evlu_pfls_smtl_amt', '0')):,}원")
            lines.append(f"총 평가: {int(evaluation.get('tot_evlu_amt', '0')):,}원")
            lines.append(f"매수 가능: {total_cash:,}원 (종목당 {buy_amount:,.0f}원)")
            lines.append(f"전략: 멀티팩터 (매수>{settings.buy_score_threshold}점, 손절=FVG동적(폴백{settings.stop_loss_pct}%), 익절+{settings.take_profit_pct}%)")
            lines.append("==================")
            await self.msg("\n".join(lines))
        except Exception as e:
            logger.warning("Start summary failed: %s", e)
            await self.alarm(f"[시작 요약 실패] {errkind(e)} — 손절 감시는 계속")

    # 메인 루프
    async def loop(self) -> None:
        try:
            await self.summary()

            last_eval_min = -1
            last_check = None
            self._soldout = False
            self._sell_next = None

            # 메인 매매 루프 — 시각은 한국 시각(clock) 하나로 (hours()·기동과 같은 시계)
            while self.running:
                now = clock()
                t_start = now.replace(hour=9, minute=5, second=0, microsecond=0)
                t_sell = now.replace(hour=15, minute=15, second=0, microsecond=0)

                # 날짜가 바뀐 뒤 첫 회차에 휴장일 미등록 경보 (같은 날이면 즉시 반환)
                await self.calendar(now.date())

                if not mkt(now.date()):
                    await self.msg("주말/휴장일이므로 프로그램을 종료합니다.")
                    break

                # 개장일 첫 루프에서 워치리스트 예측 프리워밍 (09:05 전 기동 시 첫 스캔 캐시 적중)
                self.warmpred(now)

                # 09:05 ~ 15:15
                if t_start < now < t_sell:

                    # 30분 구간마다 잔고 점검 — 손절 판단 전에 추적 수량을 잔고에 맞춤 (스캔이 길어 정각 10초를 넘겨도 거르지 않음)
                    slot = (now.hour, now.minute // 30)
                    if slot != last_check:
                        last_check = slot
                        await self.checkup()

                    # 손절/익절 체크 — riskgate가 2초 스로틀 적용
                    await self.riskgate()

                    # 매수 스캔 (5분마다, 동적 워치리스트)
                    if now.minute != last_eval_min and now.minute % 5 == 0:
                        last_eval_min = now.minute
                        await self.sweep()

                # 장 마감 일괄 매도 (잔여 재시도) → 15:20 이후 종료
                if await self.closeout(now):
                    break

                # 이벤트 드리븐: tick 이벤트 또는 5초 타임아웃
                try:
                    await asyncio.wait_for(self._tick_event.wait(), timeout=5.0)
                    self._tick_event.clear()
                except TimeoutError:
                    pass

        except asyncio.CancelledError:
            logger.info("Bot cancelled")
            raise

# 모듈 레벨 Bot 싱글턴 인스턴스
bot = Bot(kis, tick_q, NAMES, watchsyms)
