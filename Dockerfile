# ─────────────────────────────────────────────────────
# Gmail Important Mail Notifier - Docker 이미지
#
# [빌드] docker build -t gmail-notifier .
# [실행] docker run -p 8080:8080 --env-file .env gmail-notifier
#
# [구조]
#   Python 3.11 slim → pip install → app/ + config/ 복사
#   gunicorn으로 Flask 앱 실행 (워커 1, 스레드 8)
#
# [Cloud Run 배포 시]
#   - 인증: 메타데이터 서버 자동 인증 (서비스 계정 키 불필요)
#   - 포트: PORT 환경변수 (기본 8080)
#   - 시크릿: GOOGLE_APPLICATION_CREDENTIALS는 Secret Manager에서 주입
# ─────────────────────────────────────────────────────

# Use Python 3.11 slim image
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Copy requirements first for better caching
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app/ ./app/
COPY config/ ./config/
COPY gunicorn.conf.py ./

# 파이썬 파일을 미리 풀어 둔다 — python:slim 이미지는 표준 부품의 풀어 둔 파일을 지우고 나와서, 서버가 켜질 때마다 새로 풀었다.
# 이미지 안의 파일은 바뀌지 않으므로 원본과 비교하지 않게(unchecked-hash) 한다. 풀리지 않는 예제 파일이 섞여 있어도 빌드는 계속한다.
RUN python -m compileall -q -f --invalidation-mode unchecked-hash /usr/local/lib/python3.11 app || true

# Create empty state file with valid JSON
RUN echo '{"processed": {}, "last_fetched": null}' > state.json

# non-root 사용자로 실행 (보안)
RUN addgroup --system --gid 1001 appuser && \
    adduser --system --uid 1001 --ingroup appuser appuser && \
    chown -R appuser:appuser /app
USER appuser

# Expose port (Cloud Run uses PORT env var)
ENV PORT=8080
EXPOSE 8080

# Cloud Run provides credentials via metadata server, no need for key file
# Use gunicorn for production
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 0 app.main:app

