FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY downloader.py video_downloader.py subtitile_downloader.py telegram_bot.py ./

ENV DOWNLOAD_ROOT=/tmp/ttc_telegram_bot
ENV MAX_PART_SIZE_MB=1900

CMD ["python", "-u", "telegram_bot.py"]
