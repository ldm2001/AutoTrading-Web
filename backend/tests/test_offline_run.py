import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import offline.pool as pool_module
import service.ai.predict as predict_module
from offline import rules
from offline.metrics import ruling
from offline.pool import deposit
from offline.rules import HOLDOUT_START
from offline.run import digest, main
from service.ai.predict import network
from service.ai.spec import FEATURES, PROFILE, SPEC, VERSION


# 합성 일봉 (영업일, 종가 1씩 증가)
def bars(first: str = "2024-01-01", last: str = "2026-01-30") -> pd.DataFrame:
    idx = pd.bdate_range(first, last, name="Date")
    close = [1000.0 + k for k in range(len(idx))]
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close,
                         "Volume": [1000] * len(idx)}, index=idx)


# 가짜 일봉 공급자 — 부를 때 표식 파일이 있었는지 기록 (최종 구간은 표식 → 읽기 순서)
class Source:
    def __init__(self, marker: Path | None = None) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.marked: list[bool] = []
        self.marker = marker

    def __call__(self, code: str, start: str, end: str) -> pd.DataFrame:
        self.calls.append((code, start, end))
        self.marked.append(bool(self.marker and self.marker.exists()))
        return bars()


# 가짜 core — 기준가 대비 매일 +1% 예측
def core(window: pd.DataFrame, seed: int, label: str) -> dict:
    base = float(window["Close"].iloc[-1])
    return {"predictions": [{"close": base * (1 + 0.01 * k)} for k in range(1, 6)],
            "metrics": {"mae": 0.1}, "base_close": int(base), "base_date": str(window.index[-1].date())}


# 부르면 안 되는 자리
def tripwire(*args, **kwargs):
    raise AssertionError("호출되면 안 됨")


# CLI — 결과 파일 3개, 요약 첫 줄, 최종 구간 표식
class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.out, self.cache, self.marker = root / "out", root / "cache", root / "holdout_used.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def argv(self, *extra: str, end: str = "2025-12-31") -> list[str]:
        return ["--codes", "1,000660", "--start", "2025-05-01", "--end", end, "--out", str(self.out),
                "--cache", str(self.cache), "--marker", str(self.marker), *extra]

    def outcome(self, argv: list[str], **kw) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, **kw)
        return code, out.getvalue(), err.getvalue()

    # 개발 구간 — end가 HOLDOUT을 넘어도 그 앞 행만, 표식 없음, 3종목 미만이라 IC 판정 불가 → 실패
    def testdev(self):
        src = Source(self.marker)
        code, out, err = self.outcome(self.argv(), reader=src, core=core)
        self.assertEqual(code, 0)
        self.assertIn("--final 없음", err)
        self.assertFalse(self.marker.exists())
        self.assertTrue(all(c[2] < HOLDOUT_START for c in src.calls))
        table = pd.read_csv(self.out / "rows.csv", dtype={"code": str})
        self.assertEqual(sorted(table["code"].unique()), ["000001", "000660"])
        for col in ("base_date", "base_close", "pred1", "pred5", "pred_ret", "actual_ret", "direction", "halted"):
            self.assertIn(col, table.columns)
        self.assertTrue((table["target_date"] < HOLDOUT_START).all())
        self.assertFalse(table["halted"].any())
        report = json.loads((self.out / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(report["scope"], "dev")
        self.assertEqual(report["rules"]["HOLDOUT_START"], HOLDOUT_START)
        for key in ("REGISTERED", "REVISED", "HIT_MIN_N", "IC_HAC_LAG"):
            self.assertEqual(report["rules"][key], getattr(rules, key))
        self.assertFalse(report["verdict"]["pass"])
        self.assertIn("판정 불가", report["verdict"]["notes"]["ic"])
        # 개정 ③ — 기준일 정지 제외 표 (합성 일봉엔 정지가 없어 전체 표와 같은 행 수), 판정 항목에 tradable
        self.assertEqual((report["tradable"]["rows"], report["tradable"]["excluded"]), (len(table), 0))
        self.assertEqual(report["tradable"]["stats"]["rows"], len(table))
        self.assertIs(report["verdict"]["checks"]["tradable"], False)
        summary = (self.out / "summary.md").read_text(encoding="utf-8")
        self.assertTrue(summary.splitlines()[0].startswith("개발 구간"))
        self.assertIn(f"min(t, t_HAC) ≥ {rules.IC_T_MIN}", summary)
        self.assertIn(f"개정 {rules.REVISED}", summary)
        self.assertIn("Direction 효과 0 고정", summary)
        self.assertIn("기준일 거래정지 제외 표", summary)
        self.assertIn("둘 다 통과해야 PASS", summary)
        self.assertIn("Direction 효과 0 고정", out)

    # 개정 ③ — 기준일이 거래정지인 컷은 전체 표에 그대로 남고(채점), 제외 표에서만 빠짐
    def testhalt(self):
        def reader(code: str, start: str, end: str) -> pd.DataFrame:
            df = bars()
            if code == "000660":
                df.loc[pd.Timestamp("2025-05-08"), ["Open", "High", "Low", "Volume"]] = 0
            return df

        code, _, _ = self.outcome(self.argv(end="2025-07-31"), reader=reader, core=core)
        self.assertEqual(code, 0)
        table = pd.read_csv(self.out / "rows.csv", dtype={"code": str, "base_date": str})
        flagged = table[table["halted"]]
        self.assertEqual(list(zip(flagged["code"], flagged["base_date"])), [("000660", "2025-05-08")])
        report = json.loads((self.out / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(report["stats"]["rows"], len(table))
        self.assertEqual((report["tradable"]["rows"], report["tradable"]["excluded"]), (len(table) - 1, 1))
        self.assertEqual(report["tradable"]["stats"]["rows"], len(table) - 1)
        # 제외 표의 판정·지표 칸은 제외 표로 계산 — 가짜 core는 늘 +5% 예측이라 적중률 표본 = 행 수
        self.assertIn(f"(n={len(table)})", report["verdict"]["notes"]["hit"])
        self.assertIn(f"(n={len(table) - 1})", report["verdict"]["tradable"]["notes"]["hit"])
        summary = (self.out / "summary.md").read_text(encoding="utf-8")
        self.assertIn("기준일 거래정지 컷 1행 제외", summary)
        spare = summary.split("## 기준일 거래정지 제외 표")[1].split("## 판정")[0]
        self.assertIn(f"(n={len(table) - 1})", spare)
        self.assertNotIn(f"(n={len(table)})", spare)

    # 표식이 이미 있으면 --final 거부 — 데이터를 읽지 않고, 결과 폴더도 만들지 않음
    def testrefusal(self):
        self.marker.write_text("{}", encoding="utf-8")
        code, _, err = self.outcome(self.argv("--final"), reader=tripwire, core=tripwire)
        self.assertEqual(code, 2)
        self.assertIn("이미 사용됨", err)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "{}")

    # --final (임시 표식·가짜 데이터) — 표식을 먼저 남긴 뒤 읽고, 요약 첫 줄은 최종 구간
    def testfinal(self):
        src = Source(self.marker)
        code, _, _ = self.outcome(self.argv("--final", end="2026-01-15"), reader=src, core=core)
        self.assertEqual(code, 0)
        self.assertEqual(src.marked, [True, True])
        self.assertEqual(json.loads(self.marker.read_text(encoding="utf-8"))["config"]["end"], "2026-01-15")
        summary = (self.out / "summary.md").read_text(encoding="utf-8")
        self.assertTrue(summary.splitlines()[0].startswith("최종 구간"))
        table = pd.read_csv(self.out / "rows.csv")
        self.assertTrue((table["base_date"] >= HOLDOUT_START).any())

    # 컷 간격 < 5 — 블록이 겹쳐 판정 무효 (경계: 4는 무효, 5는 보통 판정)
    def testoverlap(self):
        for step, overlap in (("1", True), ("4", True), ("5", False)):
            with self.subTest(step=step):
                code, _, _ = self.outcome(self.argv("--step", step, end="2025-07-31"), reader=Source(), core=core)
                self.assertEqual(code, 0)
                report = json.loads((self.out / "metrics.json").read_text(encoding="utf-8"))
                self.assertEqual("overlap" in report["verdict"]["notes"], overlap)
                self.assertFalse(report["verdict"]["pass"])

    # 입력 오류(날짜 형식·순서, 종목 코드)는 표식·데이터보다 먼저 거부 — 한 번뿐인 최종 구간을 결과 없이 쓰지 않게
    def testinput(self):
        cases = [("--start", "2025-13-45"), ("--end", "someday"), ("--end", ""),
                 ("--start", "2026-03-01", "--end", "2026-02-01"),
                 ("--codes", "abc"), ("--codes", "0059301"), ("--codes", " , "), ("--codes", "１２３")]
        for extra in cases:
            for final in ((), ("--final",)):
                with self.subTest(extra=extra, final=bool(final)):
                    code, out, err = self.outcome(self.argv(*extra, *final), reader=tripwire, core=tripwire)
                    self.assertEqual(code, 2)
                    self.assertTrue(err.strip())
                    self.assertEqual(out, "")
                    self.assertFalse(self.marker.exists())
                    self.assertFalse(self.out.exists())
        # --final인데 끝이 최종 구간 시작 전이면 표식만 쓰고 최종 구간은 못 읽음 → 거부
        code, _, err = self.outcome(self.argv("--final", end="2025-11-21"), reader=tripwire, core=tripwire)
        self.assertEqual(code, 2)
        self.assertIn(HOLDOUT_START, err)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.out.exists())

    # 컷 간격이 1 미만이면 표식·데이터보다 먼저 거부 — 한 번뿐인 최종 구간을 결과 없이 쓰지 않게
    def teststep(self):
        for step in ("0", "-5"):
            for final in ((), ("--final",)):
                with self.subTest(step=step, final=bool(final)):
                    code, _, err = self.outcome(self.argv("--step", step, *final), reader=tripwire, core=tripwire)
                    self.assertEqual(code, 2)
                    self.assertIn("--step", err)
                    self.assertFalse(self.marker.exists())
                    self.assertFalse(self.out.exists())


# 네 기준을 통과하는 지표 묶음 (요약 표가 읽는 필드까지, 손으로 만든 값) — skill을 0으로 주면 그 표만 실패
def sheet(rows: int, skill: float = 0.05) -> dict:
    return {
        "rows": rows, "usable": rows,
        "ic": {"mean": 0.04, "std": 0.1, "t": 2.5, "t_hac": 2.3, "dates": 40, "excluded": 0},
        "mae": {"n": rows, "mae_model": 2.0, "mae_zero": 2.1, "skill": skill},
        "hits": {"threshold_pct": 1.0, "n": rows,
                 "model": {"rate": 0.58, "lo": 0.51, "hi": 0.65},
                 "up": {"rate": 0.52, "lo": 0.45, "hi": 0.59},
                 "momentum": {"rate": 0.50, "lo": 0.43, "hi": 0.57}},
        "buckets": [{"score": -10, "n": 40, "mean_ret": -1.0}, {"score": -5, "n": 10, "mean_ret": 5.0},
                    {"score": 0, "n": 50, "mean_ret": 0.1}, {"score": 5, "n": 35, "mean_ret": 0.4},
                    {"score": 10, "n": 31, "mean_ret": 0.9}],
    }


# 개정 ③ 요약의 판정 줄 — 두 표의 통과 여부를 각자 적음 (한쪽 판정을 다른 쪽 칸에 옮겨 적지 않음)
class DigestTest(unittest.TestCase):
    conf = {"codes": ["000001", "000660"], "start": "2025-05-01", "end": "2025-07-31", "step": 5, "final": False}

    def text(self, full: dict, spare: dict) -> str:
        return digest(self.conf, full, spare, ruling(full, spare), [], 1.0)

    # 둘 다 통과 → PASS
    def testpass(self):
        text = self.text(sheet(200), sheet(190))
        self.assertIn("**PASS**", text)
        self.assertIn("전체 표 통과 · 기준일 정지 제외 표 통과", text)
        self.assertIn("기준일 거래정지 컷 10행 제외 · 남은 표 190행", text)

    # 전체 표 통과 · 제외 표 실패 → 실패
    def testspare(self):
        text = self.text(sheet(200), sheet(190, skill=0.0))
        self.assertIn("**Direction 효과 0 고정**", text)
        self.assertIn("전체 표 통과 · 기준일 정지 제외 표 실패", text)

    # 전체 표 실패 · 제외 표 통과 → 실패 (제외 표로 바꿔 끼우지 않음)
    def testhead(self):
        text = self.text(sheet(200, skill=0.0), sheet(190))
        self.assertIn("**Direction 효과 0 고정**", text)
        self.assertIn("전체 표 실패 · 기준일 정지 제외 표 통과", text)



# 저장 모델 — deposit()으로 쓴 무작위 가중치·단위 통계, 일봉 끝 last
def stored(folder: Path, last: str) -> None:
    model = network(0, len(FEATURES), SPEC["horizon"], SPEC["seq"])
    deposit(folder, model, {"version": VERSION, "spec": PROFILE, "train_end": "2024-11-22", "count": 2,
                            "data": {"since": "2024-01-01", "last": last},
                            "stats": {"mu": [0.0] * len(FEATURES), "sd": [1.0] * len(FEATURES),
                                      "ysd": [0.02] * SPEC["horizon"]},
                            "metrics": {"mae": 1.0, "mae_zero": 1.1, "skill": 0.0909, "n_val": 50}})


# 3-4 공용 모델 평가 CLI — 종목별과 같은 결과 파일·열·지표·판정, 모델 정보는 metrics.json의 model과 요약 한 줄
class PooledTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.out, self.cache, self.marker = root / "out", root / "cache", root / "holdout_used.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def argv(self, *extra: str, out: Path | None = None, end: str = "2025-07-31") -> list[str]:
        return ["--codes", "1,000660", "--start", "2025-05-01", "--end", end, "--out", str(out or self.out),
                "--cache", str(self.cache), "--marker", str(self.marker), *extra]

    def outcome(self, argv: list[str], **kw) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, **kw)
        return code, out.getvalue(), err.getvalue()

    # --retrain 0 — --since부터 요청(학습 창 365일 없음), 첫 컷에서 한 번 학습, 종목별 실행과 같은 열·같은 지표 키
    def testretrain(self):
        src = Source()
        code, out, _ = self.outcome(self.argv("--retrain", "0", "--since", "2024-01-01"), reader=src, epochs=1)
        self.assertEqual(code, 0)
        self.assertEqual(sorted({c[1] for c in src.calls}), ["2024-01-01"])
        base = self.root / "base"
        self.assertEqual(self.outcome(self.argv(out=base), reader=Source(), core=core)[0], 0)
        table = pd.read_csv(self.out / "rows.csv", dtype={"code": str})
        other = pd.read_csv(base / "rows.csv", dtype={"code": str})
        self.assertEqual(list(table.columns), list(other.columns))
        self.assertEqual(sorted(table["base_date"].unique()), sorted(other["base_date"].unique()))
        report = json.loads((self.out / "metrics.json").read_text(encoding="utf-8"))
        plain = json.loads((base / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(set(report), set(plain))
        self.assertEqual(set(report["stats"]), set(plain["stats"]))
        self.assertEqual(set(report["verdict"]), set(plain["verdict"]))
        self.assertEqual(plain["model"]["kind"], "per_symbol")
        model = report["model"]
        self.assertEqual((model["kind"], model["mode"], model["retrain"], model["since"]),
                         ("pooled", "retrain", 0, "2024-01-01"))
        self.assertEqual([t["cut"] for t in model["trained"]], ["2025-05-01"])
        self.assertEqual(report["config"]["model"]["kind"], "pooled")
        summary = (self.out / "summary.md").read_text(encoding="utf-8")
        self.assertTrue(summary.splitlines()[0].startswith("개발 구간"))
        self.assertIn("공용", summary)
        self.assertIn("학습 1회", summary)

    # --pooled 폴더 — 학습 함수 없이 저장 모델로 추론, 메타 정보가 metrics.json·요약에
    def testcheckpoint(self):
        folder = self.root / "model"
        stored(folder, "2025-04-30")
        with mock.patch.object(predict_module, "trial", tripwire), \
             mock.patch.object(predict_module, "fullmodel", tripwire), \
             mock.patch.object(pool_module, "session", tripwire):
            code, _, _ = self.outcome(self.argv("--pooled", str(folder)), reader=Source())
        self.assertEqual(code, 0)
        table = pd.read_csv(self.out / "rows.csv", dtype={"code": str})
        self.assertEqual(sorted(table["code"].unique()), ["000001", "000660"])
        self.assertEqual(set(table["val_mae"]), {1.0})
        report = json.loads((self.out / "metrics.json").read_text(encoding="utf-8"))
        model = report["model"]
        self.assertEqual((model["kind"], model["mode"], model["folder"]), ("pooled", "checkpoint", str(folder)))
        self.assertEqual((model["version"], model["validated"], model["data"]["last"]), (VERSION, False, "2025-04-30"))
        self.assertIn(str(folder), (self.out / "summary.md").read_text(encoding="utf-8"))

    # 거부(종료 코드 2) — 데이터를 읽지 않고 표식·결과 폴더를 만들지 않음
    # 읽을 수 없는 --pooled(--final이어도 표식 전에), --retrain과 --pooled 같이, --retrain과 --final 같이(최종 판정은 저장 모델로),
    # 음수 간격, --retrain 없는 --since, --since가 --start 이후
    def testrefusal(self):
        cases = [("--pooled", str(self.root / "none"), "--final"),
                 ("--pooled", str(self.root / "none"), "--retrain", "0"),
                 ("--retrain", "0", "--final"),
                 ("--retrain", "-1"),
                 ("--since", "2024-01-01"),
                 ("--retrain", "0", "--since", "2025-05-01")]
        for extra in cases:
            with self.subTest(extra=extra):
                code, _, err = self.outcome(self.argv(*extra), reader=tripwire, core=tripwire)
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())
                self.assertFalse(self.marker.exists())
                self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
