FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ARG CODEX_VERSION=0.147.0
ARG CLAUDE_CODE_VERSION=2.1.232
RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ffmpeg nodejs npm curl ca-certificates socat ripgrep \
    && npm install --global "@openai/codex@${CODEX_VERSION}" \
    && rm -rf /var/lib/apt/lists/* /root/.npm \
    && useradd --create-home --uid 10001 bob \
    && pip install --no-cache-dir uv==0.8.4
USER bob
# Claude Code (second brain). Installed as the unprivileged user: it refuses bypass mode as root.
RUN curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_CODE_VERSION}" \
    && /home/bob/.local/bin/claude --version
USER root
WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --no-install-project
COPY . .
COPY docker/entrypoint.sh /usr/local/bin/bob-entrypoint
RUN .venv/bin/python -c "from lib.datapull import _write_bob_launcher; _write_bob_launcher()" \
    && mkdir -p /data/client /data/codex /data/claude /data/metadata /data/secrets \
    && chown -R bob:bob /app /data && chmod 700 /data/secrets
USER bob
ENV PATH=/home/bob/.local/bin:$PATH \
    DISABLE_UPDATES=1 DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
ENTRYPOINT ["/usr/local/bin/bob-entrypoint"]
# --no-sync: run what the image installed (no dev libraries); starting never downloads anything.
CMD ["uv","run","--no-sync","uvicorn","server.app:app","--host","0.0.0.0","--port","8000"]
