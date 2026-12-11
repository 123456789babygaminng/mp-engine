#!/bin/sh
# With a YouTube cookies file the PO-token server is not needed: skip it to stay under 512 MB.
if [ ! -f /etc/secrets/youtube-cookies.txt ] && [ -z "$MP_PROXY" ]; then
  cd /pot && NODE_OPTIONS=--max-old-space-size=96 node build/main.js --host 127.0.0.1 --port 4416 &
fi
cd /app && exec gunicorn -w 1 --threads 4 -b 0.0.0.0:${PORT:-7860} --timeout 0 server:app
