FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

# ffmpeg (merging/remuxing), deno = the JavaScript runtime yt-dlp needs for YouTube's challenges
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates unzip \
    && curl -fsSL https://deno.land/install.sh | sh \
    && install -m 0755 /root/.deno/bin/deno /usr/local/bin/deno \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY yt_api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY yt_api /app/yt_api

EXPOSE 8080
CMD ["python", "-m", "yt_api.server"]
