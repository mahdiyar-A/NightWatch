FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml README.md ./
COPY nightwatch ./nightwatch
RUN pip install .
# Data the app reads at runtime: replayable scenarios, runbooks, the model fleet and the recorded proof runs.
COPY fixtures ./fixtures
COPY lab ./lab
COPY chaos ./chaos
COPY soak ./soak
COPY runbooks ./runbooks
COPY models.yaml ./models.yaml
RUN useradd --create-home --uid 10001 nightwatch && chown -R nightwatch /app
USER nightwatch
ENV FIXTURES_DIR=/app/fixtures PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8080'), timeout=4)"
# One worker on purpose: the drain, sweeper and effect loops run inside the process, and a single instance owns them
# (Postgres locks keep a second instance safe, but there is no benefit to running more). `exec` makes uvicorn PID 1 so
# SIGTERM (Cloud Run, Docker stop, Kubernetes) reaches it and the graceful shutdown runs: in-flight runs are marked
# interrupted and the sweeper/continuation path picks them up on the next start.
CMD ["sh", "-c", "exec uvicorn nightwatch.api:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 8"]
