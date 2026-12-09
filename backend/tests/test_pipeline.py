import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service.ai.pipeline as pipeline_module
import service.trading.bot as bot_module


# B — 일일 리포트의 '오늘'과 개장 여부는 한국 시각(clock) 기준
class ReportTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.calls: list[dict] = []

        async def report(trades, portfolio, market, *, today_str: str = "", market_open: bool = True) -> str:
            self.calls.append({"today": today_str, "open": market_open})
            return "리포트"

        async def holdings() -> tuple[dict, dict]:
            return {}, {"tot_evlu_amt": "0", "evlu_pfls_smtl_amt": "0"}

        async def cash() -> int:
            return 0

        async def indices() -> list[dict]:
            return []

        for p in (
            mock.patch.object(pipeline_module.gemini, "enabled", True),
            mock.patch.object(pipeline_module.gemini, "report", report),
            mock.patch.object(pipeline_module.kis, "holdings", holdings),
            mock.patch.object(pipeline_module.kis, "cash", cash),
            mock.patch.object(pipeline_module.kis, "indices", indices),
            mock.patch.object(bot_module.bot, "status", lambda: {"today_trades": []}),
        ):
            p.start()
            self.addCleanup(p.stop)

    # 00:30(UTC로는 아직 전날) — 날짜 문자열과 개장 여부가 한국 날짜를 따름: 토요일·성탄절은 휴장, 월요일은 개장
    async def testday(self):
        cases = (
            (datetime(2026, 12, 5, 0, 30), "2026-12-05", False),
            (datetime(2026, 12, 7, 0, 30), "2026-12-07", True),
            (datetime(2026, 12, 25, 0, 30), "2026-12-25", False),
        )
        for at, day, want in cases:
            with self.subTest(at=at), mock.patch.object(pipeline_module, "clock", lambda at=at: at):
                self.assertEqual(await pipeline_module.pipeline.report(), "리포트")
                self.assertTrue(self.calls[-1]["today"].startswith(day), self.calls[-1])
                self.assertIs(self.calls[-1]["open"], want)


if __name__ == "__main__":
    unittest.main()
