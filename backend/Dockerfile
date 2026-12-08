FROM python:3.11-slim

WORKDIR /app

# KST 타임존 설정 — 장중 미완성봉 판정·예측 TTL·봇 시간창을 서버 TZ와 무관하게 고정
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
ENV TZ=Asia/Seoul

RUN addgroup --system app && adduser --system --ingroup app app

COPY requirements.txt .
# CPU 전용 PyTorch wheel 우선 설치 (CUDA 런타임 제외로 이미지·메모리 절감)
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu "torch>=2.0.0" && \
    pip install --no-cache-dir -r requirements.txt

COPY *.py .
COPY api/ api/
COPY service/ service/
COPY offline/ offline/

# 데이터 볼륨 마운트 지점을 app 소유로 미리 생성 — 빈 named volume이 이 소유권으로 초기화됨
RUN mkdir -p service/data service/trades data/research && chown -R app:app /app

USER app

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
