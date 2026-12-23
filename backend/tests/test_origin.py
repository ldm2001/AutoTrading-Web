import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
import api.trade as trade_module
import api.ws as ws_module
from api import security
from config import Settings, settings

# 운영 화면 — nginx를 443으로 게시하므로 브라우저 Origin에 포트가 안 붙음
_PROD = ("https://localhost", "https://127.0.0.1")
_EVIL = "https://evil.example"


class SecurityOriginTest(unittest.TestCase):
    def testloopback(self):
        self.assertIn("http://127.0.0.1:5173", main._ALLOWED_ORIGINS)

    def testcorsparity(self):
        cors = next(
            middleware
            for middleware in main.app.user_middleware
            if middleware.cls.__name__ == "CORSMiddleware"
        )
        self.assertEqual(set(cors.kwargs["allow_origins"]), main._ALLOWED_ORIGINS)


# 운영 화면 접속 — Origin이 목록에 없으면 조회만 되고 주문·봇 조작은 403, 실시간 시세는 연결 거부
class UiOriginTest(unittest.TestCase):
    def setUp(self) -> None:
        self._api_key = settings.api_key
        settings.api_key = "testkey"

    def tearDown(self) -> None:
        settings.api_key = self._api_key

    # 관심종목 저장 요청의 응답 (파일은 안 씀)
    def reply(self, headers: dict):
        client = TestClient(main.appfactory(), raise_server_exceptions=False)
        with mock.patch.object(trade_module, "watchrec", lambda codes: None):
            return client.put("/api/trading/watchlist", json={"codes": ["005930"]}, headers=headers)

    def testwrite(self):
        for origin in _PROD:
            with self.subTest(origin=origin):
                self.assertEqual(self.reply({"X-API-Key": "testkey", "Origin": origin}).status_code, 200)

    def testsocket(self):
        for origin in _PROD:
            with self.subTest(origin=origin):
                self.assertTrue(ws_module.wsok({"origin": origin, "x-api-key": "testkey"}))
        self.assertFalse(ws_module.wsok({"origin": _EVIL, "x-api-key": "testkey"}))
        # Origin 없는 접속(비브라우저)은 키 검증만
        self.assertTrue(ws_module.wsok({"x-api-key": "testkey"}))
        self.assertFalse(ws_module.wsok({"x-api-key": "wrong"}))

    # 거부 응답은 JSON detail — 평문이면 주문 패널이 '네트워크 오류'로 바꿔 보여 줘 주문이 나갔는지 헷갈림
    def testdetail(self):
        resp = self.reply({"X-API-Key": "testkey", "Origin": _EVIL})
        self.assertEqual(resp.status_code, 403)
        detail = resp.json()["detail"]
        self.assertIn(_EVIL, detail)
        self.assertIn("UI_ORIGINS", detail)

        bare = self.reply({})
        self.assertEqual(bare.status_code, 403)
        self.assertIn("X-API-Key", bare.json()["detail"])

    # 거부는 서버 로그에도 남음 (HTTP·웹소켓 공통) — 줄바꿈으로 가짜 로그 줄을 못 만들고 길이도 제한
    def testlog(self):
        with self.assertLogs("api.security", level="WARNING") as logs:
            self.assertFalse(security.csrfok(_EVIL, "testkey"))
            self.assertFalse(security.originok(_EVIL))
        self.assertEqual(len(logs.output), 2)
        for line in logs.output:
            self.assertIn(_EVIL, line)
            self.assertIn("UI_ORIGINS", line)

        with self.assertLogs("api.security", level="WARNING") as logs:
            security.originok("https://a\nERROR fake " + "x" * 5000)
        self.assertNotIn("\n", logs.output[0])
        self.assertLess(len(logs.output[0]), 400)


# UI_ORIGINS(쉼표 구분) — 기본 목록에 더해짐
class OriginSettingTest(unittest.TestCase):
    # 브라우저가 보내는 모양으로 맞춤 — 소문자, 기본 포트·끝 슬래시 없음
    def testshape(self):
        good, bad = security.origins(
            " https://100.64.0.1 , HTTPS://Mac.Tail12.ts.net:443/ ,http://192.168.0.5:80,"
            "https://192.168.0.5:3001,https://[fd7a::1]:8443,http://192.168.0.5:443,,"
        )
        self.assertEqual(bad, [])
        self.assertEqual(good, {
            "https://100.64.0.1",
            "https://mac.tail12.ts.net",
            "http://192.168.0.5",
            "https://192.168.0.5:3001",
            "https://[fd7a::1]:8443",
            "http://192.168.0.5:443",
        })
        self.assertEqual(security.origins(""), (set(), []))

    # 주소 하나를 정확히 가리키지 않는 값은 허용 목록에 못 들어감
    def testjunk(self):
        for raw in (
            "*", "https://*", "https://*.ts.net", "null", "localhost", "100.64.0.1", "//localhost",
            "ftp://100.64.0.1", "https://", "https://100.64.0.1/ui", "https://100.64.0.1?a=1",
            "https://user@100.64.0.1", "https://100.64.0.1:port", "https://100.64.0.1 https://evil.example",
            '["https://100.64.0.1"]',
        ):
            with self.subTest(raw=raw):
                self.assertEqual(security.origins(raw), (set(), [raw]))

        # 하나가 틀려도 나머지는 살아 있음
        self.assertEqual(security.origins("100.64.0.1,https://100.64.0.2"), ({"https://100.64.0.2"}, ["100.64.0.1"]))

    # .env → 설정 → 허용 목록까지 이어지고, 기본 주소는 그대로 남음
    def testextra(self):
        with mock.patch.dict(os.environ, {"UI_ORIGINS": "https://100.64.0.1"}):
            raw = Settings(_env_file=None).ui_origins
        spec = importlib.util.spec_from_file_location("security_copy", security.__file__)
        copy = importlib.util.module_from_spec(spec)
        with mock.patch.object(settings, "ui_origins", raw):
            spec.loader.exec_module(copy)
        self.assertEqual(copy.ALLOWED_ORIGINS, security.ALLOWED_ORIGINS | {"https://100.64.0.1"})
        self.assertTrue(copy.originok("https://100.64.0.1"))
        self.assertTrue(copy.csrfok("https://100.64.0.1", None))

    # 기동 로그 — 지금 허용하는 주소 전부, 못 읽은 값은 ERROR (서버는 뜸)
    def testboot(self):
        with mock.patch.object(settings, "ui_origins", "100.64.0.1"), self.assertLogs("main", level="INFO") as logs:
            main.appfactory()
        for origin in main._ALLOWED_ORIGINS:
            self.assertTrue(any(origin in line for line in logs.output), origin)
        errors = [line for line in logs.output if line.startswith("ERROR")]
        self.assertEqual(len(errors), 1)
        self.assertIn("100.64.0.1", errors[0])
        self.assertIn("UI_ORIGINS", errors[0])


if __name__ == "__main__":
    unittest.main()
