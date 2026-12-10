FROM python:3.12-slim

WORKDIR /app

# klient PostgreSQL (pg_dump/pg_restore) do kopii zapasowych w trybie PG
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt

# Kod aplikacji NIE jest wbudowany w obraz - folder jest montowany (docker-compose.yml),
# dzieki czemu admin aktualizuje serwer z poziomu aplikacji (bez przebudowy obrazu).
ENV RU_DATA_DIR=/app/data \
    RU_STATIC_DIR=/app \
    PYTHONUNBUFFERED=1

EXPOSE 5050

CMD ["python", "server_main.py"]
