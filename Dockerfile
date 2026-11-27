# FinPulse Agent Platform：只需要 Python 標準函式庫，沒有任何套件要安裝。
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY server.py ./
COPY fp ./fp
COPY web ./web
COPY knowledge ./knowledge
RUN useradd -m app && mkdir -p /app/var && chown -R app /app
USER app
# 雲端主機每次啟動都是全新資料；先產生 60 則模擬對話，儀表板才有數字。
CMD ["sh", "-c", "python server.py --host 0.0.0.0 --port ${PORT:-10000} --simulate 60"]
