FROM node:22-slim AS frontend
WORKDIR /build
COPY scripts/build_frontend.sh scripts/
COPY app/static/index.html app/static/index.html
RUN ROUTEPILOT_FRONTEND_EVIDENCE_DIR=/build/frontend-evidence bash scripts/build_frontend.sh

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NUMBA_CACHE_DIR=/tmp/numba
WORKDIR /opt/routepilot
RUN groupadd -r routepilot && useradd -r -g routepilot -d /opt/routepilot routepilot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
COPY --from=frontend /build/app/static/vendor/ ./app/static/vendor/
COPY --from=frontend /build/frontend-evidence/ ./dependency-evidence/frontend/
RUN mkdir -p /opt/routepilot/data /tmp/numba && chown -R routepilot:routepilot /opt/routepilot/data /tmp/numba
USER routepilot
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/ready', timeout=8)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
