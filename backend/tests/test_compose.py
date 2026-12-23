import re
import sys
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.security import ALLOWED_ORIGINS

# 저장소 루트의 compose — 백엔드 이미지 안에는 없으므로 그때는 건너뜀
_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


# compose 보간을 변수 미설정 기준으로 풂 — ${VAR:-기본값}·${VAR-기본값}은 기본값, ${VAR}는 빈 값
def plain(text: str) -> str:
    return re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?-([^}]*))?\}", lambda m: m.group(1) or "", text)


# 포트 항목의 호스트 바인딩 주소 — "IP:호스트:컨테이너"가 아니면 빈 값(전 인터페이스)
def host(port) -> str:
    if isinstance(port, dict):
        return plain(str(port.get("host_ip", "")))
    parts = plain(str(port)).split(":")
    return parts[0] if len(parts) == 3 else ""


# 게시 포트 — nginx가 API 키를 붙여 주므로 포트에 닿기만 하면 실계좌 주문 가능 → 기본값은 루프백만
class ComposeTest(unittest.TestCase):
    def testloopback(self):
        if yaml is None or not _COMPOSE.exists():
            self.skipTest("compose 파일 또는 PyYAML 없음")
        doc = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
        ports = [(name, port) for name, svc in doc["services"].items() for port in svc.get("ports") or []]
        self.assertTrue(ports)
        for name, port in ports:
            with self.subTest(service=name, port=port):
                self.assertEqual(host(port), "127.0.0.1")

    # 화면을 여는 주소가 Origin 허용 목록에 있음 — 없으면 조회만 되고 주문·봇 조작이 전부 403
    # nginx는 3443(https)에서만 화면을 주고 3000은 https로 돌려보냄
    def testorigin(self):
        if yaml is None or not _COMPOSE.exists():
            self.skipTest("compose 파일 또는 PyYAML 없음")
        doc = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
        ports = [plain(str(port)).split(":") for port in doc["services"]["frontend"]["ports"]]
        sites = [(addr, outer) for addr, outer, inner in ports if inner == "3443"]
        self.assertTrue(sites)
        for addr, outer in sites:
            tail = "" if outer == "443" else f":{outer}"
            for name in (addr, "localhost"):
                with self.subTest(name=name, port=outer):
                    self.assertIn(f"https://{name}{tail}", ALLOWED_ORIGINS)


if __name__ == "__main__":
    unittest.main()
