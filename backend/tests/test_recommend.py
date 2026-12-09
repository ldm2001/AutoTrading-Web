import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.stock as stock_api
import service.trading.strategy as strat
from config import settings
from service.trading.strategy import W_PREDICT, Scorer
from tests.test_backtest import QuoteStub, market
from tests.test_gate import gateway, pooled, poolstub

CODES = ["005930", "000660", "035420"]

# 캐시에 들어 있던 예측 — 5일 모두 100,000원 (2단계 형식 — 예측 {date, close, change_pct}, 지표 {mae, mae_zero, skill, n_val})
PRED = {
    "predictions": [
        {"date": f"2026-11-{d}", "close": 100_000, "change_pct": 0.0}
        for d in (23, 24, 25, 26, 27)
    ],
    "metrics": {"mae": 0.05, "mae_zero": 0.05, "skill": 0.0, "n_val": 20},
    "base_close": 100_000,
    "base_date": "2026-11-20",
}


# 추천 모듈 전역 초기화 — 테스트 사이 캐시·세대·작업 누수 방지
def blank() -> None:
    stock_api._stage1_cache = None
    stock_api._stage2_cache = None
    stock_api._generation = 0
    stock_api._stage1_job = None
    stock_api._stage2_job = None
    stock_api._stage2_gen = 0


# 추천 공통 스텁 — verdict·예측·학습 호출 기록 (네트워크 없음)
class RecommendBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        blank()
        self._flag = settings.use_prediction
        settings.use_prediction = False
        self.evals: list[tuple[str, dict | None, bool]] = []
        self.preds: list[str] = []
        self.fits: list[str] = []
        self.cache: dict[str, dict] = {}
        self._patches = [
            mock.patch.object(stock_api, "_SCAN_CODES", CODES),
            mock.patch.object(stock_api, "verdict", self.verdict),
            mock.patch.object(stock_api, "forecast", self.forecast),
            mock.patch.object(stock_api.predictor, "cached", self.cached),
            mock.patch.object(stock_api.predictor, "forecast", self.forecast),
            mock.patch.object(stock_api.predictor, "training", self.training),
        ]
        for p in self._patches:
            p.start()

    # 남은 1·2단계 작업 정리
    async def asyncTearDown(self) -> None:
        for job in (stock_api._stage1_job, stock_api._stage2_job):
            if job is not None and not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        settings.use_prediction = self._flag
        blank()

    # 가짜 verdict — 0이 아닌 점수 (1단계 필터 통과)
    async def verdict(self, code: str, prediction: dict | None = None, fast: bool = False) -> dict:
        self.evals.append((code, prediction, fast))
        return {
            "signal": "hold",
            "score": 10.0 + CODES.index(code),
            "price": 105_000,
            "summary": "관망",
            "factors": [],
        }

    async def forecast(self, code: str) -> dict:
        self.preds.append(code)
        return PRED

    def training(self, symbol: str, *_args, **_kw) -> dict:
        self.fits.append(symbol)
        return PRED

    def cached(self, symbol: str) -> dict | None:
        return self.cache.get(symbol.zfill(6))

    # 1단계 응답 후 2단계 작업 완료까지 대기
    async def settle(self) -> dict:
        body = await stock_api.recommend()
        job = stock_api._stage2_job
        if job is not None:
            await asyncio.wait_for(job, 3)
        return body

    def stage(self, fast: bool) -> list[tuple[str, dict | None, bool]]:
        return [e for e in self.evals if e[2] is fast]


# M-04·S-10 — 검증 전까지 추천 경로의 Direction 끄기
class RecommendDirectionTest(RecommendBase):
    # 플래그 False: 2단계 완료까지 예측·학습 호출 0회, 2단계는 prediction=None 전체 평가로만 보강
    async def testflagoff(self):
        await self.settle()
        body = await stock_api.recommend()
        self.assertEqual(body["stage"], "enhanced")
        self.assertEqual(self.preds, [])
        self.assertEqual(self.fits, [])
        full = self.stage(False)
        self.assertEqual(sorted(c for c, _, _ in full), sorted(CODES))
        self.assertTrue(all(p is None for _, p, _ in full), full)

    # 캐시에 예측이 있어도 1단계 점수는 prediction=None — 배지는 캐시로 표시 (표시 전용)
    async def teststage1(self):
        self.cache = {"005930": PRED}
        body = await self.settle()
        fast = self.stage(True)
        self.assertEqual(len(fast), len(CODES))
        self.assertTrue(all(p is None for _, p, _ in fast), fast)
        badge = next(i for i in body["items"] if i["code"] == "005930")
        self.assertIsNotNone(badge["prediction"])
        enhanced = await stock_api.recommend()
        self.assertEqual(enhanced["stage"], "enhanced")
        badge = next(i for i in enhanced["items"] if i["code"] == "005930")
        self.assertIsNotNone(badge["prediction"])
        self.assertTrue(all(p is None for _, p, _ in self.stage(False)))

    # 플래그 True + 매매에 쓸 수 있는 공용 모델(poolgate 열림): 1단계는 여전히 None, 2단계는 지금처럼 예측을 받아 평가
    async def testflagon(self):
        settings.use_prediction = True
        self.cache = {"005930": PRED}
        with gateway(bundle=poolstub()):
            await self.settle()
        self.assertTrue(all(p is None for _, p, _ in self.stage(True)))
        self.assertEqual(sorted(self.preds), sorted(CODES))
        self.assertTrue(all(p is PRED for _, p, _ in self.stage(False)))

    # 플래그 True여도 공용 모델 문이 닫혀 있으면(없음·검증 전·사양 불일치) 2단계는 플래그 꺼짐과 같은 길
    # — 예측·학습 호출 0회, prediction=None 평가, 캐시 예측은 배지 표시 전용 (공용 모델 없이 만드는 종목별 예측은 문에서 늘 닫혀 점수에 못 씀)
    async def testpool(self):
        bundles = (("공용 모델 없음", None),
                   ("공용 모델 검증 전", poolstub(validated=False)),
                   ("공용 모델 사양 불일치", poolstub(version="v1-000000000000")))
        for label, bundle in bundles:
            with self.subTest(label):
                blank()
                self.evals, self.preds, self.fits = [], [], []
                settings.use_prediction = True
                self.cache = {"005930": PRED}
                with gateway(bundle=bundle):
                    await self.settle()
                    body = await stock_api.recommend()
                self.assertEqual(body["stage"], "enhanced")
                self.assertEqual((self.preds, self.fits), ([], []))
                full = self.stage(False)
                self.assertEqual(sorted(c for c, _, _ in full), sorted(CODES))
                self.assertTrue(all(p is None for _, p, _ in full), full)
                badge = next(i for i in body["items"] if i["code"] == "005930")["prediction"]
                self.assertIsNotNone(badge)
                self.assertIs(badge["applied"], False)

    # 공용 모델 확인이 예외면 닫힘과 같은 길(fail-closed) + 경고 — 2단계가 통째로 실패하지 않고 예측 없이 보강
    async def testfault(self):
        settings.use_prediction = True
        self.cache = {"005930": PRED}
        with gateway(fault=RuntimeError("disk gone")), self.assertLogs(stock_api.logger, level="WARNING") as logs:
            await self.settle()
            body = await stock_api.recommend()
        self.assertEqual(body["stage"], "enhanced")
        self.assertEqual((self.preds, self.fits), ([], []))
        self.assertTrue(all(p is None for _, p, _ in self.stage(False)))
        self.assertEqual(len(self.stage(False)), len(CODES))
        self.assertTrue(any("disk gone" in m for m in logs.output), logs.output)


# 시세 조회가 실패하는 대역 — 진짜 Scorer.verdict가 '평가 실패'(팩터 빈 목록)를 돌려주게 함
class DeadQuote:
    async def daily(self, code, count=60):
        raise RuntimeError("quote down")

    async def price(self, code):
        raise RuntimeError("quote down")

    async def c15(self, code):
        raise RuntimeError("quote down")


# B — 추천 2단계의 applied(배지 '점수 반영'): 문이 열렸고(predgate "") 평가에 Direction 팩터가 실제로 들어갔을 때만 True
# 2단계 평가는 진짜 Scorer.verdict (합성 시세만 대역) — 팩터 이름·문 판정이 실제 코드와 어긋나면 여기서 드러남
class AppliedTest(RecommendBase):
    def setUp(self) -> None:
        super().setUp()
        daily, seq = market()
        i = 90
        day = seq[i]["time"].date().isoformat()
        self.broker = QuoteStub([d for d in daily if d["date"] < day], seq[i]["close"], seq[:i])
        self.row = pooled(4.0)
        strat._cache.eviction("fast:", "full:")

    def tearDown(self) -> None:
        strat._cache.eviction("fast:", "full:")
        super().tearDown()

    # 1단계(fast)는 공통 스텁(0이 아닌 점수로 후보 통과), 2단계는 진짜 채점기
    async def verdict(self, code: str, prediction: dict | None = None, fast: bool = False) -> dict:
        if fast:
            return await super().verdict(code, prediction, fast)
        self.evals.append((code, prediction, fast))
        return await Scorer(self.broker).verdict(code, prediction=prediction)

    async def forecast(self, code: str) -> dict:
        self.preds.append(code)
        return self.row

    # 2단계가 끝난 추천 목록 — 종목별 (applied, Direction 팩터 점수 또는 None)
    async def marks(self) -> dict[str, tuple[bool, float | None]]:
        await self.settle()
        body = await stock_api.recommend()
        self.assertEqual(body["stage"], "enhanced")
        out = {}
        for item in body["items"]:
            score = next((f["score"] for f in item["factors"] if f["name"] == "Direction"), None)
            out[item["code"]] = (item["prediction"]["applied"], score)
        self.assertEqual(sorted(out), sorted(CODES))
        return out

    # 문 열림 + 평가 성공 → True, Direction은 규칙 점수(+4% 상승 = 만점)
    async def testopen(self):
        settings.use_prediction = True
        with gateway(bundle=poolstub()):
            marks = await self.marks()
        self.assertEqual(set(marks.values()), {(True, W_PREDICT)})

    # 문은 열렸는데 답이 중립(0점) → 그래도 True — '문이 닫힘'과 '열렸지만 중립'을 같은 표시로 뭉개지 않음 (점수는 팩터 목록에 그대로)
    async def testneutral(self):
        settings.use_prediction = True
        self.row = pooled(0.0)
        with gateway(bundle=poolstub()):
            marks = await self.marks()
        self.assertEqual(set(marks.values()), {(True, 0)})

    # 문 닫힘 → False (Direction 0점) — 예측이 검증 전·종목별 학습·사양 불일치이거나 읽힌 공용 모델이 없음·검증 전
    # 공용 모델 쪽이 닫히면 2단계가 예측을 새로 받지 않음(forecast 0회) — 캐시 예측이 배지로만 나감 (fresh = forecast를 부르는지)
    async def testclosed(self):
        cases = (
            ("검증 전 예측", pooled(4.0, validated=False), poolstub(), True),
            ("종목별 예측", pooled(4.0, source="per_symbol", validated=False), poolstub(), True),
            ("예측 사양 불일치", pooled(4.0, spec="v1-000000000000"), poolstub(), True),
            ("공용 모델 없음", pooled(4.0), None, False),
            ("공용 모델 검증 전", pooled(4.0), poolstub(validated=False), False),
        )
        for label, row, bundle, fresh in cases:
            with self.subTest(label):
                blank()
                self.preds = []
                settings.use_prediction = True
                self.row = row
                self.cache = {code: row for code in CODES}
                with gateway(bundle=bundle):
                    marks = await self.marks()
                self.assertEqual(set(marks.values()), {(False, 0)})
                self.assertEqual(sorted(self.preds), sorted(CODES) if fresh else [])

    # 평가 실패(팩터 빈 목록) → 문이 열려 있어도 False — 점수에 들어간 것이 없는데 '반영됨'으로 나가지 않음
    async def testfailure(self):
        settings.use_prediction = True
        self.broker = DeadQuote()
        with gateway(bundle=poolstub()), self.assertLogs(strat.logger, level="ERROR"):
            marks = await self.marks()
        self.assertEqual(set(marks.values()), {(False, None)})

    # 플래그 꺼짐 → 캐시에 검증된 공용 모델 예측이 있어도 False (배지는 표시 전용)
    async def testflagoff(self):
        self.cache = {code: pooled(4.0) for code in CODES}
        with gateway(flag=False, bundle=poolstub()):
            marks = await self.marks()
        self.assertEqual({applied for applied, _ in marks.values()}, {False})
        self.assertEqual(self.preds, [])


# M-01 — 추천 배지 등락률은 예측이 출발한 기준 종가 대비, 기준가·기준일 필드 추가 (기존 필드 유지)
class BriefTest(unittest.TestCase):
    # 평평한 예측 + 현재가 105,000 → 0% 보합 + 출처·검증·점수 반영 여부 포함
    def testflat(self):
        self.assertEqual(stock_api.brief(105_000, PRED), {
            "current_price": 105_000,
            "predicted_5d": 100_000,
            "change_pct": 0.0,
            "trend": "보합",
            "base_close": 100_000,
            "base_date": "2026-11-20",
            "source": "per_symbol",
            "validated": False,
            "applied": False,
        })
        applied = stock_api.brief(105_000, {**PRED, "source": "pooled", "validated": True}, applied=True)
        self.assertEqual((applied["source"], applied["validated"], applied["applied"]), ("pooled", True, True))

    # validated는 예측 값이 정확히 True일 때만 True (1·"true"·"yes"·없음은 False) — 검증 배지를 잘못 켜지 않게
    def testflag(self):
        for value, want in ((True, True), (1, False), ("true", False), ("yes", False), (None, False)):
            with self.subTest(value=value):
                self.assertIs(stock_api.brief(105_000, {**PRED, "validated": value})["validated"], want)

    # 기준가 대비 +4% 예측은 현재가와 무관하게 +4% 상승
    def testrise(self):
        pred = dict(PRED, predictions=[dict(c, close=104_000, change_pct=4.0) for c in PRED["predictions"]])
        for price in (100_000, 104_000, 110_000):
            with self.subTest(price=price):
                out = stock_api.brief(price, pred)
                self.assertEqual((out["change_pct"], out["trend"]), (4.0, "상승"))

    # 기준가 없는 옛 형식 예측은 배지 없음
    def testnobase(self):
        old = {k: v for k, v in PRED.items() if k not in ("base_close", "base_date")}
        self.assertIsNone(stock_api.brief(105_000, old))


# S-02 — 추천 응답의 갱신 필드(loading·refreshing), 2단계가 통째로 실패한 세대는 다시 시작하지 않음
class RefreshTest(RecommendBase):
    # 2단계 평가 점수 None → 정렬 TypeError로 2단계가 통째로 실패 (2단계 캐시 미기록)
    async def glitch(self, code: str, prediction: dict | None = None, fast: bool = False) -> dict:
        out = await self.verdict(code, prediction, fast)
        if not fast and code == CODES[0]:
            out["score"] = None
        return out

    # 실패한 세대: 이후 호출(5초 재조회 포함)이 2단계를 재시작하지 않고 enhancing·refreshing False
    async def testfailure(self):
        with mock.patch.object(stock_api, "verdict", self.glitch):
            with self.assertLogs(stock_api.logger, "ERROR"):
                await self.settle()
            for _ in range(3):
                body = await self.settle()
        self.assertEqual(len(self.stage(False)), len(CODES))
        self.assertIsNone(stock_api._stage2_job)
        self.assertEqual(body["stage"], "screened")
        self.assertFalse(body["enhancing"])
        self.assertFalse(body["refreshing"])
        self.assertFalse(body["loading"])

    # 새 세대(1단계 만료 뒤 재스크리닝)는 2단계를 다시 시작 — 막는 건 실패한 그 세대뿐
    async def testgeneration(self):
        with mock.patch.object(stock_api, "verdict", self.glitch):
            with self.assertLogs(stock_api.logger, "ERROR"):
                await self.settle()
            stock_api._stage1_cache = (0, stock_api._stage1_cache[1])
            with self.assertLogs(stock_api.logger, "ERROR"):
                body = await self.settle()
        self.assertEqual(stock_api._generation, 2)
        self.assertEqual(len(self.stage(False)), 2 * len(CODES))
        self.assertTrue(body["enhancing"])

    # 2단계 진행 중 refreshing True(= enhancing), 완료 뒤 enhanced에서 False — loading은 항상 False
    async def testfields(self):
        body = await stock_api.recommend()
        self.assertEqual((body["stage"], body["loading"], body["refreshing"]), ("screened", False, True))
        self.assertEqual(body["refreshing"], body["enhancing"])
        await asyncio.wait_for(stock_api._stage2_job, 3)
        body = await stock_api.recommend()
        self.assertEqual(
            (body["stage"], body["loading"], body["refreshing"], body["enhancing"]),
            ("enhanced", False, False, False),
        )
        self.assertEqual(len(body["items"]), len(CODES))


if __name__ == "__main__":
    unittest.main()
