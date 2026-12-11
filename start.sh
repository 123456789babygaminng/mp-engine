#!/bin/sh
# PO-token server for YouTube (port 4416, local only), then the web engine
cd /pot && node build/main.js --host 127.0.0.1 --port 4416 &
cd /app && exec gunicorn -w 1 --threads 8 -b 0.0.0.0:${PORT:-7860} --timeout 0 server:app
