# 알림 단일 책임 — 로그 + Discord 큐 enqueue + WS 콜백 라우팅
import datetime
import logging
from collections.abc import Callable
from service.infra.discord import notice

logger = logging.getLogger(__name__)

# 경보용 예외 요약 — 종류·HTTP 상태 코드만 (KIS 잔고·예수금 조회 오류 원문엔 요청 URL의 CANO=계좌번호 전체가 들어 있음, 원문은 로그에만)
def errkind(e: BaseException) -> str:
    code = getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} {code}" if isinstance(code, int) else type(e).__name__

# 봇 메시지 라우팅 (로그 / Discord / WS onmessage)
class Notifier:
    def __init__(self) -> None:
        self.onmessage: Callable | None = None

    async def msg(self, text: str) -> None:
        logger.info(text)
        await notice(text)
        if self.onmessage:
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            await self.onmessage(f"[{now}] {text}")
