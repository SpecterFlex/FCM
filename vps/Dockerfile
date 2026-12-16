# CrossMarket VPS image: FastAPI application + migrations + simulator.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Review N6: run as a non-root user. The app only reads /app (migrations run
# from there, uvicorn serves from there) and talks to the database; nothing
# needs root, and the compose services mount no volumes into /app.
# PYTHONDONTWRITEBYTECODE already keeps __pycache__ from being written, but
# chown anyway so any future runtime write keeps working.
RUN groupadd --system --gid 1001 app \
    && useradd --system --uid 1001 --gid app --home-dir /app --no-create-home app \
    && chown -R app:app /app

USER app

EXPOSE 8000