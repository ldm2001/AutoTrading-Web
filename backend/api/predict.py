# AI 예측 API 라우터
from fastapi import APIRouter, HTTPException, Path, Request
from service.kis import NAMES
from service.ai.predict import forecast
from service.trading.strategy import predgate
from api.limiter import limiter

router = APIRouter(prefix="/api/predict")


# Transformer 기반 5일 주가 예측 반환 — 공용 모델이 없으면 종목별 즉석 학습이라 rate-limit 적용
@router.get("/{code}")
@limiter.limit("6/minute")
async def outlook(request: Request, code: str = Path(pattern=r"^\d{1,6}$")):
    code = code.zfill(6)
    name = NAMES.get(code, code)
    try:
        result = await forecast(code)
        gate = predgate(result)
        return {
            "code":        code,
            "name":        name,
            "predictions": result["predictions"],
            "metrics":     result["metrics"],
            # 예측 기준 — 학습에 쓴 확정 일봉의 마지막 종가와 날짜
            "base_close":  result.get("base_close"),
            "base_date":   result.get("base_date"),
            # 예측 출처 — pooled(공용 모델 추론) / per_symbol(종목별 즉석 학습, 화면 표시용), validated는 메타 값이 true일 때만 true
            "source":      result.get("source", "per_symbol"),
            "validated":   result.get("validated") is True,
            # 매매 점수의 문 — ""면 열림(Direction 팩터에 반영), 아니면 닫힌 사유. 응답할 때마다 계산하고 캐시되는 예측 본문에는 넣지 않음 (플래그·모델 상태가 굳지 않게)
            "gate":        gate,
            # 같은 판정의 불리언 — 사유 문자열을 비교하지 않고 읽는 쪽용 (화면 배지는 gate를 읽음)
            "trading_enabled": gate == "",
            "status":      "success",
        }
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception:
        raise HTTPException(502, "예측 처리 실패")
