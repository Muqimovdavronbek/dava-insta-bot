FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data \
    WORK_DIR=/tmp/dava-insta-work \
    PREFETCH_CONCURRENCY=3 \
    SEND_INTERVAL=0.35

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py core.py downloader.py music.py youtube.py store.py setup_bot.py export_history.py ./

RUN mkdir -p /app/data /tmp/dava-insta-work

CMD ["python", "bot.py"]
