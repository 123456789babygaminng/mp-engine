"""MP backend: a small local server around yt-dlp + ffmpeg.

Run:  python server.py          then open http://localhost:5412
API:
  GET  /api/info?url=...                    -> title, thumbnail, duration, video + audio options
  POST /api/download {url,kind,quality,format} -> {id}
  GET  /api/job/<id>                        -> status, progress, phase, error
  GET  /api/file/<id>                       -> the finished file (deleted shortly after)
"""
import copy, os, re, shutil, tempfile, threading, time, uuid

from flask import Flask, jsonify, request, send_file, send_from_directory
import yt_dlp

ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(tempfile.gettempdir(), "mp-downloads")
shutil.rmtree(WORK, ignore_errors=True)   # leftovers from an earlier run: nothing is kept
os.makedirs(WORK, exist_ok=True)
MAX_BYTES = 2 * 1024**3          # 2 GB, as the fine print says
KEEP_SECONDS = 15 * 60           # unfetched files are removed after 15 minutes
PORT = int(os.environ.get("MP_PORT", 5412))
HOST = os.environ.get("MP_HOST", "127.0.0.1")
MAX_JOBS = int(os.environ.get("MP_MAX_JOBS", 3))      # downloads running at once (whole server)
INFO_PER_10MIN = 40                                   # link checks per visitor per 10 minutes

app = Flask(__name__, static_folder=None)
# pages that may use this engine: the live site on heysite and the local copy
ALLOWED_ORIGINS = {"https://mp-download.hey-site.com", f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"}


@app.after_request
def cors(resp):
    origin = request.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    return resp


@app.route("/api/<path:_p>", methods=["OPTIONS"])
def preflight(_p):
    return ("", 204)


@app.get("/api/mem")
def api_mem():
    def rd(f):
        try:
            return open(f).read().strip()
        except Exception:  # noqa: BLE001
            return None
    out = {k: rd(f"/sys/fs/cgroup/{k}") for k in ("memory.current", "memory.max", "memory.peak")}
    ev = rd("/sys/fs/cgroup/memory.events")
    out["events"] = ev.replace(chr(10), ", ") if ev else None
    return jsonify(out)


@app.get("/api/ping")
def api_ping():
    import shutil as _sh, urllib.request
    try:
        urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=2)
        pot = True
    except Exception:  # noqa: BLE001
        pot = False
    return jsonify(ok=True, engine="mp", ytdlp=yt_dlp.version.__version__, pot=pot, deno=bool(_sh.which("deno")),
                   cookies=bool(COOKIES), proxy=bool(PROXY))
jobs = {}
hits = {}


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote_addr or "?")


def too_many(ip):
    now = time.time()
    with lock:
        lst = [t for t in hits.get(ip, []) if now - t < 600]
        lst.append(now)
        hits[ip] = lst
    return len(lst) > INFO_PER_10MIN
lock = threading.Lock()

VIDEO_FMTS = ("mp4", "webm")
AUDIO_FMTS = ("mp3", "m4a", "wav")
AUDIO_LEVELS = [("High", 320), ("Standard", 192), ("Small", 128)]


# ---------- helpers ----------
# Optional, set on the host (never in the repo):
#  - a YouTube cookies file as secret file  /etc/secrets/youtube-cookies.txt  (or MP_COOKIES=path)
#  - a proxy URL in MP_PROXY, e.g. a residential proxy, so YouTube does not see a datacenter IP
COOKIES_SRC = os.environ.get("MP_COOKIES", "/etc/secrets/youtube-cookies.txt")
COOKIES = None
if os.path.isfile(COOKIES_SRC):
    COOKIES = os.path.join(tempfile.gettempdir(), "mp-cookies.txt")   # writable copy, yt-dlp updates it
    shutil.copyfile(COOKIES_SRC, COOKIES)
PROXY = os.environ.get("MP_PROXY") or None
FFMPEG_DIR = os.environ.get("MP_FFMPEG") or None        # folder with ffmpeg/ffprobe, if not the one on PATH


def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20,
         "noprogress": True, "restrictfilenames": False, "concurrent_fragment_downloads": 4}
    if COOKIES:
        o["cookiefile"] = COOKIES
    if PROXY:
        o["proxy"] = PROXY
    if FFMPEG_DIR:
        o["ffmpeg_location"] = FFMPEG_DIR
    return o


def friendly(err):
    """Turn a yt-dlp error into one sentence that says what to do."""
    m = str(err)
    low = m.lower()
    if "needs to be reloaded" in low:
        return "YouTube asked MP to try again. Paste the link once more."
    if "not a bot" in low or "confirm you" in low or "rate-limit" in low or "429" in low or "too many requests" in low:
        return "This site is blocking MP's server right now. Try a link from another site."
    if "unsupported url" in low:
        return "MP cannot read this page. Try the direct link to the video or song."
    if "private" in low:
        return "This video is private. Only public media can be downloaded."
    if "sign in" in low or "login" in low or "log in" in low or "cookies" in low:
        return "This media is behind a login. MP only reads what is public."
    if "members" in low or "premium" in low or "paid" in low:
        return "This media is for paying members only. MP only reads what is public."
    if "not available in your country" in low or "geo" in low:
        return "This media is not available in your region."
    if "unavailable" in low or "removed" in low or "404" in low:
        return "This media is no longer available. Check the link."
    if "name or service not known" in low or "getaddrinfo" in low or "timed out" in low:
        return "That site did not answer. Check the link and try again."
    if "ffmpeg" in low:
        return "Converting failed. Try another format."
    return "That did not work. Check the link and try again."


def clean_name(s, limit=90):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "download")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:limit].rstrip(" .") or "download")


def qlabel(h):
    return {4320: "8K", 2160: "4K"}.get(h, f"{h}p")


def fsize(f, duration):
    s = f.get("filesize") or f.get("filesize_approx")
    if not s and f.get("tbr") and duration:
        s = f["tbr"] * 1000 / 8 * duration
    return int(s) if s else None


def probe_ok(path):
    """True if ffprobe finds a real audio/video stream with a known codec and a duration."""
    import json as _json, subprocess
    try:
        probe = os.path.join(FFMPEG_DIR, "ffprobe") if FFMPEG_DIR else "ffprobe"
        r = subprocess.run([probe, "-v", "error", "-show_entries", "stream=codec_name,codec_type:format=duration",
                            "-of", "json", path], capture_output=True, text=True, timeout=30)
        d = _json.loads(r.stdout or "{}")
        streams = [x for x in d.get("streams", []) if x.get("codec_type") in ("video", "audio")
                   and x.get("codec_name") not in (None, "unknown")]
        return bool(streams) and float((d.get("format") or {}).get("duration") or 0) > 0
    except Exception:  # noqa: BLE001
        return os.path.getsize(path) > 100_000


def normalize_url(u):
    u = (u or "").strip()
    if u and not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


# ---------- info cache: the download reuses the analysis made for the list ----------
INFO_TTL = 20 * 60
info_cache = {}


def cache_put(info, *urls):
    now = time.time()
    with lock:
        for u in urls:
            if u:
                info_cache[u] = (now, info)
        if len(info_cache) > 40:
            for k, _ in sorted(info_cache.items(), key=lambda kv: kv[1][0])[:len(info_cache) - 40]:
                info_cache.pop(k, None)


def cache_get(url):
    hit = info_cache.get(url)
    return hit[1] if hit and time.time() - hit[0] < INFO_TTL else None


# ---------- YouTube client fallback ----------
YT_CLIENTS = [None, ["web_safari"], ["mweb"], ["tv"], ["web_embedded"], ["tv_simply"], ["android_vr"]]
# with cookies: web_safari gets HLS formats that need no PO token, tv needs none either
YT_CLIENTS_COOKIES = [["web_safari"], ["tv"], None, ["mweb"], ["web_embedded"]]
yt_good = {"client": None}          # the client that worked last time is tried first


def is_youtube(url):
    return bool(re.search(r"(youtube\.com|youtu\.be|youtube-nocookie\.com)", url or "", re.I))


def extract(url, opts, download=False, errors=None):
    """extract_info; for YouTube try several player clients until one is not blocked."""
    clients = [None]
    if is_youtube(url):
        first = yt_good["client"]
        order = YT_CLIENTS_COOKIES if COOKIES else YT_CLIENTS
        clients = ([first] if first else []) + [c for c in order if c != first]
    last = None
    for c in clients:
        o = dict(opts)
        if c:
            o["extractor_args"] = {"youtube": {"player_client": c}}
        try:
            with yt_dlp.YoutubeDL(o) as ydl:
                info = ydl.extract_info(url, download=download)
            if is_youtube(url):
                yt_good["client"] = c
            return info
        except Exception as e:  # noqa: BLE001
            last = e
            if errors is not None:
                errors.append(f"{c}: {str(e)[:300]}")
            low = str(e).lower()
            if not is_youtube(url) or "private" in low or "removed" in low or "terminated" in low:
                break
    raise last


# ---------- info ----------
def build_info(info):
    duration = info.get("duration") or 0
    formats = info.get("formats") or [info]

    audio_only = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audio_only, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    audio_size = fsize(best_audio, duration) if best_audio else 0

    def hevc(f):
        return bool(re.match(r"(h265|hevc|hev1|hvc1|bytevc)", (f.get("vcodec") or "").lower()))

    # H.265/ByteVC1-only qualities (TikTok) do not play everywhere: drop them when a playable version exists
    playable = [f for f in formats if f.get("height") and f.get("vcodec") not in (None, "none") and not hevc(f)]
    by_h = {}
    for f in formats:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        size = fsize(f, duration)
        if f.get("acodec") in (None, "none") and size:
            size += audio_size or 0
        cur = by_h.get(h)
        fps = f.get("fps") or 0
        short = min(h, f.get("width") or h)
        only_hevc = hevc(f) and (cur["only_hevc"] if cur else True)
        if cur and not hevc(f):
            cur["only_hevc"] = False
        if not cur or fps > cur["fps"] or (size and (cur["size"] or 0) < size and fps >= cur["fps"]):
            by_h[h] = {"fps": fps, "size": size, "short": short,
                       "only_hevc": only_hevc if not cur else (cur["only_hevc"] and hevc(f))}

    video = []
    for h in sorted(by_h, reverse=True):
        v = by_h[h]
        fps = round(v["fps"]) if v["fps"] else None
        sh = v.get("short") or h
        bits = ([f"{sh}p"] if sh >= 2160 else []) + ([f"{fps} fps"] if fps else []) +                (["H.265, may not play everywhere"] if v.get("only_hevc") and playable else [])
        video.append({"id": str(h), "label": qlabel(sh), "detail": " · ".join(bits),
                      "size": v["size"], "tooBig": bool(v["size"] and v["size"] > MAX_BYTES)})
    if video:
        video[0]["tag"] = "Best"
        rec = next((v for v in video if int(v["id"]) <= 1080), video[-1])
        rec["tag"] = "Recommended" if rec is not video[0] else "Best"

    has_audio = bool(audio_only) or any(f.get("acodec") not in (None, "none") for f in formats)
    audio = []
    if has_audio:
        for name, kbps in AUDIO_LEVELS:
            size = int(duration * kbps * 1000 / 8) if duration else None
            audio.append({"id": str(kbps), "label": name, "detail": f"{kbps} kbps", "size": size,
                          "tooBig": bool(size and size > MAX_BYTES)})
        audio[0]["tag"] = "Best"
        audio[1]["tag"] = "Recommended"

    # direct file links (…/clip.mp4, …/song.mp3) often come without codec info: offer the original file
    if not video and not audio and info.get("url"):
        ext = (info.get("ext") or "").lower()
        size = info.get("filesize") or info.get("filesize_approx")
        if ext in ("mp4", "webm", "mkv", "mov", "m4v", "avi", "flv", "ts", "3gp"):
            video = [{"id": "9999", "label": "Original", "detail": ext.upper(), "size": size,
                      "tag": "Best", "tooBig": bool(size and size > MAX_BYTES)}]
        if ext in ("mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac", "weba") or video:
            for name, kbps in AUDIO_LEVELS:
                s = int(duration * kbps * 1000 / 8) if duration else None
                audio.append({"id": str(kbps), "label": name, "detail": f"{kbps} kbps", "size": s, "tooBig": False})
            audio[0]["tag"] = "Best"
            audio[1]["tag"] = "Recommended"

    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        thumb = info["thumbnails"][-1].get("url")
    top = max(by_h) if by_h else None
    top_fps = round(by_h[top]["fps"]) if top and by_h[top]["fps"] else None
    top_label = qlabel(by_h[top].get("short") or top) if top else None
    return {
        "url": info.get("webpage_url") or info.get("original_url"),
        "title": info.get("title") or "Untitled",
        "uploader": info.get("uploader") or info.get("channel"),
        "site": info.get("extractor_key") or info.get("extractor"),
        "thumbnail": thumb,
        "duration": duration,
        "top": (top_label + (f" · {top_fps} fps" if top_fps else "")) if top else None,
        "video": video,
        "audio": audio,
    }


@app.get("/api/info")
def api_info():
    url = normalize_url(request.args.get("url"))
    if too_many(client_ip()):
        return jsonify(error="Too many links in a short time. Wait a few minutes, then try again."), 429
    if not url:
        return jsonify(error="Paste a link first. It starts with https://"), 400
    errs = []
    try:
        info = extract(url, base_opts(), errors=errs)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                return jsonify(error="This link is a playlist with nothing MP can read."), 422
            info = entries[0]
        out = build_info(info)
        out["url"] = out["url"] or url
        cache_put(info, url, out["url"])
        if not out["video"] and not out["audio"]:
            return jsonify(error="MP found no video or audio on this page."), 422
        return jsonify(out)
    except Exception as e:  # noqa: BLE001
        body = {"error": friendly(e)}
        if request.args.get("debug") == "1":
            body["debug"] = errs
        return jsonify(body), 422


# ---------- download jobs ----------
def run_job(jid, url, kind, quality, fmt):
    job = jobs[jid]
    folder = os.path.join(WORK, jid)
    os.makedirs(folder, exist_ok=True)
    opts = base_opts()
    opts["outtmpl"] = os.path.join(folder, "%(title).80B.%(ext)s")
    streams = {"n": 0}

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            pct = d.get("downloaded_bytes", 0) / total if total else 0
            fname = d.get("filename", "")
            if fname != streams.get("cur"):
                streams["cur"] = fname
                streams["n"] += 1
            job.update(progress=min(pct, 1.0), phase="Downloading" + (" audio" if streams["n"] > 1 else ""),
                       speed=d.get("speed"), eta=d.get("eta"))
        elif d["status"] == "finished":
            job.update(progress=1.0)

    def pp_hook(d):
        if d["status"] == "started":
            name = d.get("postprocessor", "")
            if "Merger" in name:
                job.update(phase="Merging", progress=1.0)
            elif "Extract" in name or "Convertor" in name or "Remux" in name:
                job.update(phase="Converting", progress=1.0)

    opts["progress_hooks"] = [hook]
    opts["postprocessor_hooks"] = [pp_hook]

    if kind == "video":
        h = int(quality)
        if fmt == "webm":
            opts["format"] = (f"bv*[height<={h}][ext=webm]+ba[ext=webm]/bv*[height<={h}]+ba/b[height<={h}]/b")
            opts["merge_output_format"] = "webm"
        else:
            opts["format"] = (f"bv*[height={h}][vcodec^=avc1]+ba[ext=m4a]/b[height={h}][vcodec^=avc]/"
                              f"b[height={h}][vcodec^=h264]/bv*[height={h}][ext=mp4]+ba[ext=m4a]/"
                              f"b[height={h}]/bv*[height={h}]+ba/"
                              f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/b[height<={h}][vcodec^=avc]/"
                              f"b[height<={h}][vcodec^=h264]/bv*[height<={h}][vcodec^=avc]+ba/"
                              f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]/b")
            opts["merge_output_format"] = "mp4"
            opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
        suffix = "original" if h >= 9999 else None   # filled in from the real file below
    else:
        kbps = int(quality)
        opts["format"] = "ba/b"
        pp = {"key": "FFmpegExtractAudio", "preferredcodec": fmt}
        if fmt != "wav":
            pp["preferredquality"] = str(kbps)
        opts["postprocessors"] = [pp]
        suffix = f"{kbps}kbps" if fmt != "wav" else "wav"

    def finished_file():
        files = [os.path.join(folder, f) for f in os.listdir(folder)
                 if not f.endswith((".part", ".ytdl", ".temp"))]
        files = [f for f in files if os.path.isfile(f)]
        return max(files, key=os.path.getsize) if files else None

    try:
        # Some CDNs (TikTok) hand datacenter IPs a dummy file for one of their mirrors.
        # Check every result with ffprobe; on junk, exclude that format and try again.
        bad, info, path = [], None, None
        base_format = opts.get("format", "b")
        for attempt in range(5):
            o = dict(opts)
            if bad:
                excl = "".join(f"[format_id!={b}]" for b in bad)
                o["format"] = "/".join(part + excl if "+" not in part else
                                       "+".join(x + excl for x in part.split("+"))
                                       for part in base_format.split("/"))
                if attempt == 4 and kind == "video" and fmt == "mp4":
                    # last resort: take any version and re-encode to H.264 so it plays everywhere
                    o["format"] = "b" + excl + "/bv*" + excl + "+ba"
                    o["postprocessors"] = [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}]
                    o["postprocessor_args"] = {"videoconvertor": ["-c:v", "libx264", "-preset", "veryfast",
                                                                  "-crf", "23", "-c:a", "aac"]}
                job.update(phase="Trying another mirror", progress=0.0)
            for f in os.listdir(folder):
                os.remove(os.path.join(folder, f))
            cached = cache_get(url)
            info = None
            if cached:
                try:
                    with yt_dlp.YoutubeDL(o) as ydl:
                        info = ydl.process_ie_result(copy.deepcopy(cached), download=True)
                except Exception:  # noqa: BLE001  (stale links etc.: analyse again)
                    info = None
                    for f in os.listdir(folder):
                        os.remove(os.path.join(folder, f))
            if info is None:
                info = extract(url, o, download=True)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = next(e for e in info["entries"] if e)
            path = finished_file()
            if path and probe_ok(path):
                break
            ids = [x.get("format_id") for x in (info.get("requested_formats") or [info]) if x.get("format_id")]
            if not ids or all(i in bad for i in ids):
                path = None
                break
            bad += [i for i in ids if i not in bad]
            path = None
        if not path:
            raise RuntimeError("no file")
        size = os.path.getsize(path)
        if size > MAX_BYTES:
            raise RuntimeError("too big")
        ext = os.path.splitext(path)[1].lstrip(".")
        if suffix is None:
            w, hh = info.get("width"), info.get("height")
            suffix = qlabel(min(w, hh)) if w and hh else (qlabel(hh) if hh else "video")
        job.update(status="done", progress=1.0, phase="Ready", path=path, size=size,
                   name=f"{clean_name(info.get('title'))} [{suffix}].{ext}")
    except Exception as e:  # noqa: BLE001
        msg = ("This file is larger than 2 GB. Pick a smaller quality." if str(e) == "too big" else
               "The site sent MP a broken file. Try again or pick another quality." if str(e) == "no file" else friendly(e))
        job.update(status="error", error=msg)
        shutil.rmtree(folder, ignore_errors=True)


@app.post("/api/download")
def api_download():
    d = request.get_json(silent=True) or {}
    url = normalize_url(d.get("url"))
    kind = d.get("kind")
    fmt = (d.get("format") or "").lower()
    quality = str(d.get("quality") or "")
    if not url or kind not in ("video", "audio") or not quality.isdigit():
        return jsonify(error="Pick a quality and a format first."), 400
    if (kind == "video" and fmt not in VIDEO_FMTS) or (kind == "audio" and fmt not in AUDIO_FMTS):
        return jsonify(error="That format is not available."), 400
    ip = client_ip()
    with lock:
        running = [j for j in jobs.values() if j["status"] == "working"]
        if any(j.get("ip") == ip for j in running):
            return jsonify(error="One download at a time. Wait until the current one is finished."), 429
        if len(running) >= MAX_JOBS:
            return jsonify(error="MP is busy right now. Try again in a minute."), 503
    jid = uuid.uuid4().hex[:12]
    with lock:
        jobs[jid] = {"status": "working", "progress": 0.0, "phase": "Starting", "created": time.time(), "ip": ip}
    threading.Thread(target=run_job, args=(jid, url, kind, quality, fmt), daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/job/<jid>")
def api_job(jid):
    job = jobs.get(jid)
    if not job:
        return jsonify(error="This download has expired. Start it again."), 404
    return jsonify({k: job.get(k) for k in ("status", "progress", "phase", "error", "name", "size", "speed", "eta")})


@app.get("/api/file/<jid>")
def api_file(jid):
    job = jobs.get(jid)
    if not job or job.get("status") != "done" or not os.path.exists(job.get("path", "")):
        return jsonify(error="This download has expired. Start it again."), 404
    job["fetched"] = time.time()
    return send_file(job["path"], as_attachment=True, download_name=job["name"])


def janitor():
    """Nothing is kept: remove files 60 s after they were fetched, or after 15 min if never fetched."""
    while True:
        time.sleep(30)
        now = time.time()
        for jid, job in list(jobs.items()):
            fetched = job.get("fetched")
            if (fetched and now - fetched > 60) or now - job["created"] > KEEP_SECONDS:
                shutil.rmtree(os.path.join(WORK, jid), ignore_errors=True)
                with lock:
                    jobs.pop(jid, None)


# ---------- static page ----------
@app.get("/")
def index():
    return send_from_directory(ROOT, "index.html")


@app.get("/<path:p>")
def static_files(p):
    if p.startswith("api/") or p.endswith(".py"):
        return jsonify(error="Not found."), 404
    return send_from_directory(ROOT, p)


# start the cleaner also when run by gunicorn (cloud)
threading.Thread(target=janitor, daemon=True).start()

if __name__ == "__main__":
    print(f"MP running on http://{HOST}:{PORT}")
    app.run(host=HOST, port=PORT, threaded=True)
