import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

import api.ai as ai_module
import api.predict as predict_module
import service.trading.strategy as strat
from api.limiter import limiter
from tests.test_gate import gateway, pooled, poolstub


# 라우터만 얹은 테스트 앱
def apprig() -> TestClient:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(ai_module.router)
    app.include_router(predict_module.router)
    return TestClient(app)


class CodeValidationTest(unittest.TestCase):
    # 종목코드 형식이 아니면 핸들러 진입 전 422
    def testinvalid(self):
        client = apprig()
        for path in (
            "/api/ai/signal/AAPL",
            "/api/ai/news/0059301",
            "/api/ai/indicators/00593",
            "/api/predict/AAPL",
        ):
            self.assertEqual(client.get(path).status_code, 422, path)

    # 유효 코드는 통과하고 predict는 zfill 유지
    def testvalid(self):
        client = apprig()

        async def stub(code):
            return {"predictions": [], "metrics": {"mae": 0}}

        with mock.patch.object(predict_module, "forecast", stub):
            resp = client.get("/api/predict/5930")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["code"], "005930")

    # M-01 — 응답에 예측 기준가·기준일 추가 (기존 필드 유지)
    def testbase(self):
        client = apprig()

        async def stub(code):
            return {
                "predictions": [], "metrics": {"mae": 0},
                "base_close": 100_000, "base_date": "2026-11-20",
            }

        with mock.patch.object(predict_module, "forecast", stub):
            body = client.get("/api/predict/005930").json()
        self.assertEqual((body["base_close"], body["base_date"]), (100_000, "2026-11-20"))
        self.assertEqual(body["status"], "success")

    # 3-5 — 응답에 예측 출처(source)와 검증 여부(validated) 추가, 없으면 per_symbol·false (validated는 정확히 true일 때만 true)
    def testsource(self):
        client = apprig()
        cases = (({"source": "pooled", "validated": True}, ("pooled", True)),
                 ({"source": "pooled", "validated": False}, ("pooled", False)),
                 ({"source": "pooled", "validated": "true"}, ("pooled", False)),
                 ({"source": "per_symbol", "validated": False}, ("per_symbol", False)),
                 ({}, ("per_symbol", False)))
        for extra, want in cases:
            with self.subTest(extra=extra):
                # 같은 limiter 인스턴스(6/minute)를 다른 테스트와 같이 씀 — 경우마다 비워 429를 피함
                limiter.reset()

                async def stub(code, extra=extra):
                    return {"predictions": [], "metrics": {"mae": 0}, "base_close": 1, "base_date": "2026-11-20", **extra}

                with mock.patch.object(predict_module, "forecast", stub):
                    body = client.get("/api/predict/005930").json()
                self.assertEqual((body["source"], body["validated"]), want)
                self.assertIs(type(body["validated"]), bool)


# B — 예측 응답에 매매 점수의 문(gate) 추가: ""면 열림(Direction에 반영), 아니면 닫힌 사유 (strategy.predgate 그대로)
# 화면이 '공용 검증 모델'을 매매 반영으로 잘못 읽지 않게 함 — 플래그 하나가 아니라 문 전체 판정을 내려줌
# trading_enabled = 같은 판정의 불리언(gate == "") — 사유 문자열을 비교하지 않고 읽는 쪽용 (결정 3, 2026-12-08)
class GateRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        # 같은 limiter 인스턴스(6/minute)를 다른 테스트와 같이 씀 — 테스트마다 비워 429를 피함
        limiter.reset()
        self.client = apprig()

    # 예측 본문 하나를 돌려주는 forecast 대역으로 받은 응답
    def body(self, row: dict) -> dict:
        async def stub(code):
            return row

        limiter.reset()
        with mock.patch.object(predict_module, "forecast", stub):
            resp = self.client.get("/api/predict/005930")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    # 플래그 켜짐 + 검증된 공용 모델 예측 + 읽힌 공용 모델도 검증됨 → 열림("")
    def testopen(self):
        with gateway(bundle=poolstub()):
            body = self.body(pooled(4.0, metrics={"mae": 0}))
        self.assertEqual((body["source"], body["validated"], body["gate"]), ("pooled", True, ""))
        self.assertIs(type(body["gate"]), str)
        self.assertIs(body["trading_enabled"], True)

    # 플래그가 꺼져 있으면 검증된 공용 모델 예측도 닫힘 — 배지가 '공용 검증 모델'만 보여 주던 경우
    def testflag(self):
        with gateway(flag=False, bundle=poolstub()):
            body = self.body(pooled(4.0, metrics={"mae": 0}))
        self.assertEqual((body["source"], body["validated"], body["gate"]), ("pooled", True, "예측 연동 꺼짐"))
        self.assertIs(body["trading_enabled"], False)

    # 플래그가 켜져 있어도 다른 조건에서 닫히면 그 사유 (플래그만 보고 열림으로 내려주지 않음)
    def testreasons(self):
        cases = (
            (pooled(4.0, source="per_symbol", validated=False), poolstub(), "공용 모델 예측 아님"),
            (pooled(4.0, validated=False), poolstub(), "검증 전 예측"),
            (pooled(4.0, spec="v1-000000000000"), poolstub(), "예측 사양 불일치"),
            (pooled(4.0), None, "공용 모델 없음"),
            (pooled(4.0), poolstub(validated=False), "공용 모델 검증 전"),
            (pooled(4.0), poolstub(version="v1-000000000000"), "공용 모델 사양 불일치"),
        )
        for row, bundle, want in cases:
            with self.subTest(want=want), gateway(bundle=bundle):
                body = self.body({**row, "metrics": {"mae": 0}})
                self.assertEqual(body["gate"], want)
                self.assertIs(body["trading_enabled"], False)

    # 공용 모델 확인이 예외여도 응답은 200 — 닫힘 사유 + 경고 로그
    def testfault(self):
        with gateway(fault=RuntimeError("disk gone")), self.assertLogs(strat.logger, level="WARNING") as logs:
            body = self.body(pooled(4.0, metrics={"mae": 0}))
        self.assertEqual(body["gate"], "공용 모델 확인 실패")
        self.assertIs(body["trading_enabled"], False)
        self.assertTrue(any("disk gone" in m for m in logs.output), logs.output)

    # 응답 시점 계산 — 같은(캐시된) 예측 본문이라도 문 상태가 바뀌면 응답이 따라 바뀌고, 본문에는 써넣지 않음
    def testfresh(self):
        row = pooled(4.0, metrics={"mae": 0})
        before = dict(row)
        with gateway(flag=False, bundle=poolstub()):
            closed = self.body(row)
        with gateway(bundle=poolstub()):
            opened = self.body(row)
        self.assertEqual((closed["gate"], opened["gate"]), ("예측 연동 꺼짐", ""))
        self.assertEqual((closed["trading_enabled"], opened["trading_enabled"]), (False, True))
        self.assertEqual(row, before)


if __name__ == "__main__":
    unittest.main()
