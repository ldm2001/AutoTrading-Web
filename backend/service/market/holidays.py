# 한국 증시(KRX) 휴장일 — 매년 말 다음 해 목록 수동 갱신 (음력·대체공휴일 변동)
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# 한국 표준시 (컨테이너 UTC 환경에서도 KRX 시각 경계 일관 유지)
KST = ZoneInfo("Asia/Seoul")
# 정규장 마감 — 이 시각부터 당일 일봉을 확정으로 봄 (predict.settled()와 같은 경계)
CLOSE = time(15, 30)

# 연도별 KRX 휴장일 (월, 일) — 주말 제외 실제 휴장일 기준 (KRX 공고 대조 2026-07-11, 6/3·7/17 보도 대조 추가 2026-11-23)
# 2026: 신정 1/1 · 설연휴 2/16-18 · 삼일절 대체 3/2 · 근로자의날 5/1 · 어린이날 5/5
#       석탄일 대체 5/25 · 지방선거 6/3 · 제헌절 7/17 · 광복절 대체 8/17 · 추석 9/24-25
#       개천절 대체 10/5 · 한글날 10/9 · 성탄절 12/25 · 연말휴장 12/31
# 2027: 신정 1/1 · 설연휴·대체 2/8-9 · 삼일절 3/1 · 노동절 대체 5/3 · 어린이날 5/5
#       석탄일 5/13 · 제헌절 대체 7/19 · 광복절 대체 8/16 · 추석 9/14-16
#       개천절 대체 10/4 · 한글날 대체 10/11 · 성탄절 대체 12/27 · 연말휴장 12/31 (KRX 연말 공고 최종 대조 필요)
_KRX_HOLIDAYS: dict[int, set[tuple[int, int]]] = {
    2026: {
        (1, 1),
        (2, 16), (2, 17), (2, 18),
        (3, 2),
        (5, 1), (5, 5), (5, 25),
        (6, 3),      # 전국동시지방선거
        (7, 17),     # 제헌절 (2026년 공휴일 재지정)
        (8, 17),
        (9, 24), (9, 25),
        (10, 5), (10, 9),
        (12, 25), (12, 31),
    },
    2027: {
        (1, 1),
        (2, 8), (2, 9),
        (3, 1),
        (5, 3), (5, 5), (5, 13),
        (7, 19),
        (8, 16),
        (9, 14), (9, 15), (9, 16),
        (10, 4), (10, 11),
        (12, 27), (12, 31),
    },
}

_warned_years: set[int] = set()

# 지금 한국 시각 — 컨테이너 시간대가 UTC여도 KST. tz 없는(naive) 값: 기존 코드가 naive 시각끼리 비교·기록하므로 형식은 그대로
def clock() -> datetime:
    return datetime.now(KST).replace(tzinfo=None)


# 개장일 여부 (주말/휴장일 제외) — 미등록 연도는 주말만 체크하고 1회 경고
def mkt(d: date | None = None) -> bool:
    d = d or clock().date()
    if d.weekday() >= 5:
        return False
    holidays = _KRX_HOLIDAYS.get(d.year)
    if holidays is None:
        if d.year not in _warned_years:
            _warned_years.add(d.year)
            logger.warning(f"KRX holidays unregistered for {d.year}: weekend-only check")
        return True
    return (d.month, d.day) not in holidays


# 휴장일 테이블 미등록 연도 — 올해, 12월이면 내년까지 (봇 기동·날짜 변경 시 경보용)
def unregistered(today: date) -> list[int]:
    years = [today.year] + ([today.year + 1] if today.month == 12 else [])
    return [y for y in years if y not in _KRX_HOLIDAYS]


# 가장 최근 확정 거래일 — 오늘이 개장일이고 15:30 이후면 오늘, 아니면 직전 개장일 (시계는 호출자가 넘김)
def lastday(now: datetime) -> date:
    d = now.date()
    if mkt(d) and now.time() >= CLOSE:
        return d
    for _ in range(366):
        d -= timedelta(days=1)
        if mkt(d):
            break
    return d


# 다음 개장일 — 주말·휴장일을 건너뜀
def nextday(d: date) -> date:
    for _ in range(366):
        d += timedelta(days=1)
        if mkt(d):
            break
    return d
