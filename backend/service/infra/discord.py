# Discord 웹훅 알림 — 비동기 큐 + 단일 소비 태스크 (주문 경로 비차단)
import asyncio
import datetime
import itertools
import logging
import httpx
from config import settings

logger = logging.getLogger(__name__)

# 큐 용량 — 일반 알림은 여기서 드롭, 긴급 경보는 두 배까지 받음 (백프레셔)
_MAXSIZE = 200
# 일반 알림의 전송 시도 상한 — 긴급 경보는 나갈 때까지 붙듦
_TRIES = 3
# 전송 재시도 간격 상한(초) — 디스코드가 더 긴 대기를 불러도 이만큼만
_HOLD = 30.0

# 모듈 수준 AsyncClient — 커넥션 풀 재사용 (매 호출마다 생성/파괴 방지)
_client: httpx.AsyncClient | None = None
# (0 긴급 | 1 일반, 들어온 순번, 본문) — 긴급부터, 같은 급은 순서대로
_queue: asyncio.PriorityQueue[tuple[int, int, str]] | None = None
_order = itertools.count()
_task: asyncio.Task | None = None
_dropped: int = 0


def pool() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=5.0)
    return _client


# 429 응답의 대기 시간 (바디 retry_after 우선, 없으면 헤더, 기본 1초)
def backoff(resp: httpx.Response) -> float:
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return float(body["retry_after"])
    except Exception:
        pass
    header = resp.headers.get("retry-after")
    try:
        return float(header) if header else 1.0
    except (TypeError, ValueError):
        return 1.0


# 웹훅 POST 1회 — 다시 보내면 될 실패(429·5xx·연결 오류)면 최소 대기 초, 끝났으면 None
# 로그엔 상태 코드·오류 종류만 — 예외 원문엔 웹훅 주소가 들어 있을 수 있음
async def webhook(msg: str) -> float | None:
    try:
        resp = await pool().post(settings.discord_webhook_url, json={"content": msg})
    except httpx.HTTPError as e:
        logger.warning("Discord send failed: %s", type(e).__name__)
        return 1.0
    if resp.status_code == 429 or resp.status_code >= 500:
        logger.warning("Discord send failed: %s", resp.status_code)
        return backoff(resp)
    if not resp.is_success:
        logger.error("Discord rejected message: %s", resp.status_code)
    return None


# 소비 태스크 — 긴급 경보부터 하나씩 전송, 실패하면 간격을 늘려 다시 (단일 소비자)
async def consumer() -> None:
    while True:
        rank, _, msg = await _queue.get()
        try:
            tries = 1
            while (wait := await webhook(msg)) is not None:
                if rank and tries >= _TRIES:
                    logger.error("Discord message dropped after %s tries", tries)
                    break
                await asyncio.sleep(min(max(wait, 2 ** tries), _HOLD))
                tries += 1
        except Exception as e:
            logger.error("Discord send failed: %s", type(e).__name__)
        finally:
            _queue.task_done()


# 큐 + 소비 태스크 기동 (멱등) — webhook 미설정 시 no-op
async def boot() -> None:
    global _queue, _task, _dropped
    if not settings.discord_webhook_url:
        return
    if _task is not None and not _task.done():
        return
    _queue = asyncio.PriorityQueue()
    _dropped = 0
    _task = asyncio.create_task(consumer())


# 메시지 enqueue — 즉시 반환 (큐 가득 시 드롭+카운트), 시각은 여기서 찍음 (밀려서 늦게 나가도 사건 시각이 보이게)
async def notice(msg: str, urgent: bool = False) -> None:
    global _dropped
    if not settings.discord_webhook_url or _queue is None:
        return
    if _queue.qsize() >= (_MAXSIZE * 2 if urgent else _MAXSIZE):
        _dropped += 1
        logger.warning("Discord queue full — message dropped (total=%s)", _dropped)
        return
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _queue.put_nowait((0 if urgent else 1, next(_order), f"[{now}] {msg}"))


# 종료 — 5초 한도 drain → 소비 태스크 취소 → 클라이언트 정리
async def shutdown() -> None:
    global _client, _queue, _task
    if _queue is not None:
        try:
            await asyncio.wait_for(_queue.join(), timeout=5.0)
        except TimeoutError:
            logger.warning("Discord drain timeout — %s pending", _queue.qsize())
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
    _queue = None
    if _client is not None and not _client.is_closed:
        await _client.aclose()
        _client = None
