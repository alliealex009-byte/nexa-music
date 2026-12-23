# Build from the repository root:  docker build -f search_api/Dockerfile -t nexa-search .
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates unzip \
    && curl -fsSL https://deno.land/install.sh | sh && install -m 0755 /root/.deno/bin/deno /usr/local/bin/deno \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY search_api/requirements.txt /tmp/req.txt
RUN pip install --no-cache-dir -r /tmp/req.txt
COPY search_api /srv/search_api
RUN useradd -r -u 10001 nexa && mkdir -p /data && chown nexa /data
USER nexa
VOLUME /data
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=3s CMD curl -fsS http://127.0.0.1:8090/healthz || exit 1
CMD ["python", "-m", "search_api"]
