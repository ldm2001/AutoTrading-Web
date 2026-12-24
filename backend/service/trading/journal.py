# 거래 기록 — 메모리 로그 + 파일 저장 + on_trade 이벤트
import datetime
from collections.abc import Callable
from service.trading.records import trade_log

# records.trade_log 별칭 — 내부 호출과 테스트 몽키패치가 이 이름을 참조
traderec = trade_log.record
traderows = trade_log.rows


# 거래 내역을 기록·보관하고 체결 이벤트를 발행
class TradeJournal:
    # 알림(notifier) + 포지션 영속 콜백(snap) 주입
    def __init__(self, notifier, snap: Callable[[], None]) -> None:
        self.notifier = notifier
        self.snap = snap
        self.logs: list[dict] = []
        self.ontrade: Callable | None = None

    # 오늘 거래 내역 복원
    def recovery(self) -> None:
        self.logs = traderows()

    # 거래 1건 기록 — 로그/파일/영속/알림/이벤트 (note=알림에 붙일 사유, quiet=알림만 생략)
    async def rec(self, code: str, name: str, kind: str, qty: int, price: int, ok: bool, note: str = "", quiet: bool = False) -> None:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "time": now,
            "code": code,
            "name": name,
            "type": kind,
            "qty": qty,
            "price": price,
            "success": ok,
            "message": "성공" if ok else "실패",
        }
        self.logs.append(entry)
        traderec(entry)
        self.snap()
        # 매도의 ok는 접수까지만 뜻함 — 체결은 RiskMonitor가 잔고로 확인
        action = "매수" if kind == "buy" else "매도"
        done = "성공" if kind == "buy" else "접수"
        if not quiet:
            cost = f"@{price:,}" if price else "(현재가 모름)"
            await self.notifier.msg(f"[{action} {done if ok else '실패'}] {name or code} {qty}주 {cost}{note}")
        if self.ontrade:
            await self.ontrade(entry)
