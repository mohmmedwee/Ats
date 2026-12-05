FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY callcraft ./callcraft
RUN uv sync --frozen --no-dev
ENV CALLCRAFT_ENV=production PATH="/app/.venv/bin:$PATH"
EXPOSE 8080
USER nobody
CMD ["uvicorn", "callcraft.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
