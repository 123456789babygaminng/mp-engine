# MP engine: Flask + yt-dlp + ffmpeg, plus what YouTube needs on a cloud server:
#  - Deno: yt-dlp solves YouTube's JavaScript challenges with it
#  - bgutil PO-token server (Node) + its yt-dlp plugin: proof-of-origin tokens against the "not a bot" check
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2-node AS pot
FROM node:22-bookworm-slim AS node
FROM denoland/deno:bin-2.9.9 AS deno

FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=pot /app /pot
RUN useradd -m -u 1000 user
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py start.sh ./
RUN chmod +x start.sh
USER user
ENV MP_HOST=0.0.0.0 MP_PORT=7860 MP_MAX_JOBS=2 PYTHONUNBUFFERED=1 DENO_NO_UPDATE_CHECK=1 DENO_NO_PROMPT=1 DENO_V8_FLAGS=--max-old-space-size=200 MALLOC_ARENA_MAX=2
EXPOSE 7860
CMD ["./start.sh"]
