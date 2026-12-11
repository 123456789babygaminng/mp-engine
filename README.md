# MP engine

The download engine behind https://mp-download.hey-site.com (Flask + yt-dlp + ffmpeg, Docker).

API: `GET /api/ping`, `GET /api/info?url=`, `POST /api/download`, `GET /api/job/<id>`, `GET /api/file/<id>`.
