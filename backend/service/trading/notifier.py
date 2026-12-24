# 알림 단일 책임 — 로그 + Discord 큐 enqueue + WS 콜백 라우팅
import datetime
import logging
import re
from collections.abc import Callable
from service.infra.discord import notice

logger = logging.getLogger(__name__)

# 일반 알림 머리말 — 디스코드가 밀리면 뒤로 미룸. 여기 없는 문구는 전부 긴급 (새 경보를 등록하지 않아도 먼저 나가게)
_ROUTINE = ("[시장 국면]", "[매수 시그널]", "  → 구조적 손절가", "[매수 접수]", "[매수 성공]", "[매수 실패]", "==== 보유잔고")

# 경보용 예외 요약 — 종류·HTTP 상태 코드만 (KIS 잔고·예수금 조회 오류 원문엔 요청 URL의 CANO=계좌번호 전체가 들어 있음, 원문은 로그에만)
def errkind(e: BaseException) -> str:
    code = getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} {code}" if isinstance(code, int) else type(e).__name__

# 경보용 KIS 거부 사유 — 응답 코드·문구만, 계좌번호일 수 있는 긴 숫자는 가림
def refusal(data: dict | None) -> str:
    text = f"{(data or {}).get('msg_cd') or ''} {(data or {}).get('msg1') or ''}".strip()
    return re.sub(r"\d{8,}", "********", text)[:120] or "사유 없음"

# 봇 메시지 라우팅 (로그 / Discord / WS onmessage)
class Notifier:
    def __init__(self) -> None:
        self.onmessage: Callable | None = None

    async def msg(self, text: str) -> None:
        logger.info(text)
        await notice(text, not text.startswith(_ROUTINE))
        if self.onmessage:
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            await self.onmessage(f"[{now}] {text}")
