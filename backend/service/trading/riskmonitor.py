# 손절·익절 모니터링 + 연속 실패 경보 + 장마감 청산
import logging
import time
from config import settings
from service.trading.notifier import errkind
from service.trading.stoploss import stoploss
from service.trading.research import wfout

logger = logging.getLogger(__name__)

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
        self._risk_last: float = 0.0

    # 봇 시작 시 카운터 초기화
    def blank(self) -> None:
        self._sl_fails = {}
        self._risk_last = 0.0

    # 손절 평가 실패 누적 — 연속 3회 시 경보, 이후 20회마다 재경보
    async def slfail(self, code: str, info: dict, err: Exception) -> None:
        n = self._sl_fails.get(code, 0) + 1
        self._sl_fails[code] = n
        logger.warning("Stop-loss check failed (%s, consecutive=%s): %s", code, n, err)
        if n % 20 == 3:
            name = info.get("name") or self.names.get(code, code)
            await self.notifier.msg(f"[손절 모니터링 장애] {name}({code}) 시세 조회 {n}회 연속 실패")

    # 손절/익절 체크 게이트 — 최소 2초 간격 스로틀 (틱 이벤트 즉시 반응)
    async def riskgate(self) -> None:
        if not self.positions.bought:
            return
        if time.monotonic() - self._risk_last < 2.0:
            return
        self._risk_last = time.monotonic()
        await self.risk()

    # 손절/익절 모니터링 (동적 손절 지원)
    async def risk(self) -> None:
        for code, info in list(self.positions.bought.items()):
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
                    await self.alarm(
                        f"[손절] {info['name']}({code}) 수익률 {pnl:.2f}% (기준: {label})"
                    )
                    await self.liquidation(code, info, "stop", cp, pnl)
                    continue

                # 익절 체크
                if pnl >= settings.take_profit_pct:
                    await self.alarm(
                        f"[익절] {info['name']}({code}) 수익률 +{pnl:.2f}% ≥ +{settings.take_profit_pct}%"
                    )
                    await self.liquidation(code, info, "profit", cp, pnl)

            except Exception as e:
                logger.error(f"Holdings check error ({code}): {e}")

    # 손절·익절 매도 — 접수되면 기록보다 먼저 보유에서 제거 (기록·알림 실패나 봇 중지로 남으면 2초마다 같은 종목 재매도)
    async def liquidation(self, code: str, info: dict, reason: str, cp: int, pnl: float) -> None:
        result = await self.broker.sale(code, info["qty"])
        if result["success"]:
            self.positions.drop(code)
            wfout(code, reason, cp, info["qty"], pnl)
        await self.record(code, info["name"], info["qty"], cp, result["success"])

    # 매도 기록 — 거래 파일·체결 알림 실패는 따로 경보하고 예외를 올리지 않음 (매도 접수 여부는 이미 정해짐)
    async def record(self, code: str, name: str, qty: int, cp: int, ok: bool) -> None:
        try:
            await self.journal.rec(code, name, "sell", qty, cp, ok)
        except Exception as e:
            logger.error("Sell record failed (%s): %s", code, e)
            await self.alarm(f"[매도 기록 오류] {name}({code}) {qty}주 {'매도 접수' if ok else '매도 실패'} — 거래 기록·체결 알림 중 오류: {errkind(e)}")

    # 알림 — 전송 실패는 로그만 (알림 채널 오류가 매도를 막지 않게)
    async def alarm(self, text: str) -> None:
        try:
            await self.notifier.msg(text)
        except Exception as e:
            logger.error("Risk alert failed: %s", e)

    # 장 마감 전 보유 종목 일괄 매도 — 대기 매수 먼저 재대조 (마지막 스캔 뒤 체결분도 청산 대상)
    async def sellpos(self) -> None:
        await self.positions.pend()
        items, _ = await self.broker.holdings()
        for code, tracked in list(self.positions.bought.items()):
            info = items.get(code, tracked)
            qty = int(info.get("qty") or tracked.get("qty") or 0)
            if qty <= 0:
                self.positions.drop(code)
                continue
            name = info.get("name") or tracked.get("name") or self.names.get(code, code)
            result = await self.broker.sale(code, qty)
            cp = int(info.get("current_price", 0))
            # 접수되면 기록보다 먼저 보유에서 제거 — 기록 실패·취소로 남으면 60초 뒤 재시도가 같은 종목을 또 팖
            if result["success"]:
                self.positions.drop(code)
                avg = int(info.get("avg_price") or tracked.get("avg_price") or 0)
                pnl = ((cp - avg) / avg * 100) if avg > 0 else None
                wfout(code, "eod", cp, qty, pnl)
            else:
                self.positions.bought[code] = self.positions.acct(code, info)
                self.positions.snap()
            await self.record(code, name, qty, cp, result["success"])
