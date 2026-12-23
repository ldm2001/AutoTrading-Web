# 공통 보안 정책
import logging
import re

from config import settings

logger = logging.getLogger(__name__)

# 기본 허용 오리진 — 운영 화면(compose 기본 주소, 443이라 브라우저 Origin엔 포트가 안 붙음)과 개발 서버
_BASE = {
    "https://localhost",
    "https://127.0.0.1",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
}

# 오리진 하나 — scheme://주소[:포트] (경로·사용자 정보·와일드카드 불가, 끝 슬래시만 봐줌)
_ORIGIN = re.compile(r"(https?)://([a-z0-9._-]+|\[[0-9a-f:.]+\])(?::([0-9]{1,5}))?/?")
_PORTS = {"http": "80", "https": "443"}


# 쉼표로 나열한 주소 → (오리진 집합, 못 읽은 값) — 브라우저가 보내는 모양(소문자, 기본 포트 생략)으로 맞춤
def origins(raw: str) -> tuple[set[str], list[str]]:
    good: set[str] = set()
    bad: list[str] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        hit = _ORIGIN.fullmatch(item.lower())
        if hit is None:
            bad.append(item)
            continue
        scheme, host, port = hit.groups()
        good.add(f"{scheme}://{host}" if port in (None, _PORTS[scheme]) else f"{scheme}://{host}:{port}")
    return good, bad


# CORS/CSRF/WebSocket 허용 오리진 목록 — 기본 주소 + .env의 UI_ORIGINS (대체하지 않음: 오타가 나도 기본 주소 화면의 매도·정지 버튼은 살아 있어야 함)
ALLOWED_ORIGINS = _BASE | origins(settings.ui_origins)[0]

# CSRF 검증 대상 HTTP 메서드
MUTATING_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


# 허용 목록 대조 (Origin 없으면 통과) — 거부는 로그에 남김, 웹소켓은 화면에 연결 끊김으로만 보임
def originok(origin: str | None) -> bool:
    if not origin or origin in ALLOWED_ORIGINS:
        return True
    logger.warning("허용되지 않은 Origin 거부: %r — 직접 여는 화면 주소면 .env의 UI_ORIGINS에 추가", origin[:200])
    return False


# CSRF 게이트 (mutating 전용) — Origin 있으면 허용 목록 검증,
# 없으면(비브라우저) X-API-Key 헤더 존재 필수 (값 검증은 guard 담당)
def csrfok(origin: str | None, key: str | None) -> bool:
    if origin:
        return originok(origin)
    return bool(key)
