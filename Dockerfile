FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# libatomic1: needed by the Playwright client's node driver (browser itself runs in the `browser` service)
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

RUN useradd -m -u 1000 app && mkdir -p /app/data && chown app /app/data
USER app

EXPOSE 8003
CMD ["/app/.venv/bin/uvicorn", "scrapegate.main:app", "--host", "0.0.0.0", "--port", "8003", "--proxy-headers"]
