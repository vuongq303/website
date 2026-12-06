FROM node:22-bookworm-slim AS web-build
WORKDIR /build
ENV NEXT_TELEMETRY_DISABLED=1
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM node:22-bookworm-slim AS frontend
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000
COPY --from=web-build --chown=node:node /build/.next/standalone/ ./
COPY --from=web-build --chown=node:node /build/.next/static/ ./.next/static/
COPY --from=web-build --chown=node:node /build/public/ ./public/
USER node
EXPOSE 3000
CMD ["node", "server.js"]

FROM python:3.11-slim-bookworm AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg espeak-ng ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && python -m venv /opt/venv \
    && groupadd --gid 10001 vietdub \
    && useradd --uid 10001 --gid vietdub --create-home --shell /usr/sbin/nologin vietdub \
    && install -d -o vietdub -g vietdub /srv/vietdub/data /srv/vietdub/models
WORKDIR /opt/app
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-core.txt && pip check

FROM python-base AS api
COPY --chown=vietdub:vietdub backend/ ./backend/
COPY --chown=vietdub:vietdub tools/import_legacy.py ./tools/import_legacy.py
USER vietdub
EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM python-base AS worker
ARG TORCH_VARIANT=cpu
RUN case "$TORCH_VARIANT" in cpu|cu126) ;; *) exit 1 ;; esac \
    && pip install --no-cache-dir --index-url "https://download.pytorch.org/whl/$TORCH_VARIANT" \
        "torch==2.8.0+$TORCH_VARIANT" "torchaudio==2.8.0+$TORCH_VARIANT" \
    && pip install --no-cache-dir -r requirements.txt -r requirements-separation.txt -r requirements-diarization.txt \
    && pip check \
    && python -c 'import torch, torchaudio, ctranslate2, soundfile; assert torch.__version__.split("+")[0] == "2.8.0"; assert torchaudio.__version__.split("+")[0] == "2.8.0"; print(torch.__version__, torch.version.cuda, ctranslate2.__version__)'
ENV LD_LIBRARY_PATH=/opt/venv/lib/python3.11/site-packages/nvidia/cublas/lib:/opt/venv/lib/python3.11/site-packages/nvidia/cudnn/lib
COPY --link --chown=10001:10001 backend/ ./backend/
USER vietdub
CMD ["celery", "-A", "backend.worker:celery_app", "worker", "--concurrency=1", "--prefetch-multiplier=1", "--loglevel=INFO"]

FROM worker AS model-tools
USER root
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY --chown=vietdub:vietdub tools/provision_models.sh /opt/app/tools/provision_models.sh
USER vietdub
ENTRYPOINT ["sh", "/opt/app/tools/provision_models.sh"]
