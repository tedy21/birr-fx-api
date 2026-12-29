FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never

WORKDIR /code

# Install packages first, so Docker can reuse this layer when only the app changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache

COPY app ./app

# The same image also runs the migrations, so both always match.
COPY alembic.ini ./
COPY migrations ./migrations

# Do not run the API as root.
RUN useradd --system --no-create-home appuser
USER appuser

CMD ["/code/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
