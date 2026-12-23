# 환경변수 및 전략 파라미터 설정
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_env_file = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    app_key: str
    app_secret: str
    cano: str
    acnt_prdt_cd: str = "01"
    discord_webhook_url: str = ""
    url_base: str = "https://openapi.koreainvestment.com:9443"
    url_ws: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"
    redis_url: str = "redis://localhost:6379/0"
    kafka_bootstrap: str = "localhost:9092"
    kafka_tick_topic: str = "ticks"
    elasticsearch_url: str = "http://localhost:9200"
    api_key: str = ""
    redis_password: str = ""
    ui_origins: str = ""              # 화면을 여는 주소 추가분 (쉼표 구분) — 기본 주소 목록과 해석은 api/security.py

    symbol_list: list[str] = ["005930", "373220", "035720", "000660"]
    target_buy_count: int = 3
    buy_percent: float = 0.33

    # 전략 파라미터
    stop_loss_pct: float = -3.0       # 손절 라인 (%)
    take_profit_pct: float = 5.0      # 익절 라인 (%)
    buy_score_threshold: int = 55     # 매수 시그널 최소 스코어
    use_prediction: bool = False      # Transformer 예측 연동 (느림, 선택)
    bot_restart_on_crash: bool = True # 장중 예외 종료 시 백오프 재시작 (3회 한도)
    # 공용 예측 모델 폴더 (meta.json·weights.pt, offline.pool이 만듦) — research_data 볼륨 안, 컨테이너 /app/data/research/models/pooled
    pooled_dir: str = str(Path(__file__).resolve().parent / "data" / "research" / "models" / "pooled")

    # 모의투자 여부 — URL_BASE가 모의 도메인이면 자동 True (주문/잔고 TR 코드 분기 기준)
    @property
    def mock(self) -> bool:
        return "openapivts" in self.url_base or ":29443" in self.url_base

    model_config = SettingsConfigDict(
        env_file=str(_env_file),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
