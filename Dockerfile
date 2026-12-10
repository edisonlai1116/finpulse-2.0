# FinPulse Agent Platform：只需要 Python 標準函式庫，沒有任何套件要安裝。
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY server.py ./
COPY fp ./fp
COPY web ./web
COPY knowledge ./knowledge
# 「下載公司電腦版」是從這個容器裡的檔案打包：啟動檔、說明與 fp/package.py 列的資料夾都要在（踩過：只複製程式，下載的 zip 沒有 start.bat）
COPY start.bat start.sh check.bat 公司電腦使用說明.txt README.md CLAUDE.md PROGRESS.md ./
COPY tests ./tests
COPY docs ./docs
COPY tools ./tools
RUN useradd -m app && mkdir -p /app/var && chown -R app /app
USER app
# 雲端主機的硬碟是暫時的：有設 FP_BACKUP_REPO／FP_BACKUP_TOKEN 時，啟動先從 GitHub 還原同仁問過的對話、之後定時備份；
# 還原後沒有任何對話（第一次啟動或沒設備份）才產生 60 則模擬對話，儀表板才有數字。exec：讓關機訊號直接送到 Python，關機前能先備份。
CMD ["sh", "-c", "exec python server.py --host 0.0.0.0 --port ${PORT:-10000} --simulate 60"]
