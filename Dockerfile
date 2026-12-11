FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 user
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
USER user
ENV MP_HOST=0.0.0.0 MP_PORT=7860 MP_MAX_JOBS=3 PYTHONUNBUFFERED=1
EXPOSE 7860
CMD ["sh", "-c", "gunicorn -w 1 --threads 16 -b 0.0.0.0:${PORT:-7860} --timeout 0 server:app"]
