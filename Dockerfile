FROM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend
WORKDIR /build
COPY scripts/build_frontend.sh scripts/
COPY frontend/package.json frontend/package-lock.json frontend/
COPY app/static/index.html app/static/index.html
RUN ROUTEPILOT_FRONTEND_EVIDENCE_DIR=/build/frontend-evidence bash scripts/build_frontend.sh

FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NUMBA_CACHE_DIR=/tmp/numba
WORKDIR /opt/routepilot
RUN groupadd -r routepilot && useradd -r -g routepilot -d /opt/routepilot routepilot
COPY requirements-bootstrap.txt requirements.txt ./
# Sprint 22B: hash-locked installer tooling first, then the hash-locked
# application set from prebuilt wheels only (no source builds in the image).
RUN pip install --no-cache-dir --disable-pip-version-check --require-hashes -r requirements-bootstrap.txt \
 && pip install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary :all: -r requirements.txt
COPY app/ ./app/
COPY --from=frontend /build/app/static/vendor/ ./app/static/vendor/
COPY --from=frontend /build/frontend-evidence/ ./dependency-evidence/frontend/
RUN mkdir -p /opt/routepilot/data /tmp/numba && chown -R routepilot:routepilot /opt/routepilot/data /tmp/numba
USER routepilot
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/ready', timeout=8)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
