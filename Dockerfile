FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY pyproject.toml README.md ./
COPY nightwatch ./nightwatch
RUN pip install .
COPY fixtures ./fixtures
COPY lab ./lab
COPY runbooks ./runbooks
ENV FIXTURES_DIR=/app/fixtures PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "uvicorn nightwatch.api:app --host 0.0.0.0 --port ${PORT}"]
