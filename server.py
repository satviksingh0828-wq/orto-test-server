import hmac
import math
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from importlib.metadata import version
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

KEY = os.environ.get("API_KEY", "").encode()
MAX_DURATION = 1200
MAX_BYTES = 100 * 1024 * 1024
QUALITIES = (64, 128, 192, 256, 320)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
WORK = threading.BoundedSemaphore(1)
RATE_LOCK = threading.Lock()
REQUESTS = deque()
CACHE = {}
CACHE_LOCK = threading.Lock()
REVISION = '3'
BLOCK_UNTIL = 0.0
BLOCK_ERROR = None
MEDIA_FORMATS = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,flac,ogg,aac'

class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message

def parse_video(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise ApiError(400, "INVALID_URL", "A YouTube video URL is required.")
    try:
        u = urlsplit(url)
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443):
            raise ValueError()
        host = u.hostname
        parts = u.path.strip("/").split("/")
        if host == "youtu.be" and len(parts) == 1:
            vid = parts[0]
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if u.path == "/watch":
                vid = parse_qs(u.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in ("shorts", "live", "embed"):
                vid = parts[1]
            else:
                raise ValueError()
        else:
            raise ValueError()
        if not VIDEO_ID.fullmatch(vid):
            raise ValueError()
        return vid
    except (ValueError, TypeError):
        raise ApiError(400, "INVALID_URL", "Use a valid HTTPS YouTube video or Shorts link.") from None

def canonical(vid):
    return "https://www.youtube.com/watch?v=" + vid

def run(args, seconds, stage, cwd=None):
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, start_new_session=True, cwd=cwd,
                          env={k: v for k, v in os.environ.items() if k != "API_KEY"}) as p:
        try:
            out, err = p.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            raise ApiError(504, "TIMEOUT", stage + " timed out.") from None
        if p.returncode:
            raw = err.decode(errors="replace")
            message = raw.lower()
            # Log only a bounded diagnostic, never credentials or media URLs.
            cleaned = re.sub(r"https?://[^\s]+", "[url]", raw)
            cleaned = re.sub(r"(?i)(token|cookie|authorization|api[_-]?key)\s*[:=]\s*[^\s,]+", r"\1=[redacted]", cleaned)
            print(json.dumps({"stage": stage, "exit": p.returncode, "diagnostic": cleaned[-1200:]}), file=sys.stderr, flush=True)
            if stage == "YouTube request":
                if "confirm you" in message and "bot" in message:
                    raise ApiError(502, "YOUTUBE_BOT_CHECK", "YouTube requires a bot verification for this server.")
                if "429" in message or "too many requests" in message:
                    raise ApiError(503, "YOUTUBE_RATE_LIMIT", "YouTube is rate limiting requests.")
                if "403" in message or "forbidden" in message:
                    raise ApiError(502, "YOUTUBE_FORBIDDEN", "YouTube refused access to the requested media.")
                if "sign in" in message or "login required" in message:
                    raise ApiError(422, "YOUTUBE_AUTH_REQUIRED", "The video requires YouTube authentication.")
                if any(x in message for x in ("private video", "video unavailable", "not available", "age-restricted", "drm protected")):
                    raise ApiError(422, "VIDEO_UNAVAILABLE", "Video is unavailable for authorized extraction.")
                if "challenge" in message or "javascript runtime" in message or "nsig" in message:
                    raise ApiError(502, "EXTRACTOR_CHALLENGE", "YouTube extraction challenge failed.")
                if any(x in message for x in ("timed out", "temporary failure", "connection reset", "network is unreachable", "name resolution")):
                    raise ApiError(503, "UPSTREAM_NETWORK", "Temporary upstream connection failure.")
            raise ApiError(502, "PROCESS_FAILED", stage + " failed.")
        return out

def ytdlp(vid, *args, seconds, cwd=None):
    return run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cache-dir",
                "--no-playlist", "--no-warnings", "--no-progress", "--socket-timeout", "12",
                "--retries", "1", "--fragment-retries", "1", "--extractor-retries", "1",
                "--js-runtimes", "node:"+shutil.which("node"), *args, "--", canonical(vid)], seconds, "YouTube request", cwd)

def extract_metadata(vid):
    raw = ytdlp(vid, "--skip-download", "--dump-single-json", seconds=45)
    try:
        d = json.loads(raw)
        if d.get("id") != vid or d.get("_type") in ("playlist", "multi_video"):
            raise ValueError()
        duration = d.get("duration")
        if type(duration) not in (float, int) or duration <= 0 or d.get("is_live") or d.get("live_status") in ("is_live", "is_upcoming"):
            raise ApiError(422, "UNSUPPORTED_VIDEO", "Live or unknown-duration video is unsupported.")
        duration = round(duration)
        return {"video_id": vid, "url": canonical(vid), "title": str(d.get("title") or vid)[:300],
                "channel": str(d.get("channel") or d.get("uploader") or "")[:200],
                "duration_seconds": duration, "thumbnail": "https://i.ytimg.com/vi/" + vid + "/hqdefault.jpg",
                "convertible": duration <= MAX_DURATION, "max_duration_seconds": MAX_DURATION,
                "metadata_source": "extractor", "extraction_status": "available",
                "qualities_kbps": list(QUALITIES), "estimated_bytes": {str(q): duration*q*125 for q in QUALITIES}}
    except (TypeError, ValueError, AttributeError):
        raise ApiError(502, "INVALID_METADATA", "Video metadata unavailable.") from None

def oembed_metadata(vid, failure):
    url = "https://www.youtube.com/oembed?" + "url=" + quote(canonical(vid), safe="") + "&format=json"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "OrtoMetadata/2"})
        with urllib.request.urlopen(req, timeout=8) as response:
            d = json.loads(response.read(32768))
        if not isinstance(d.get("title"), str):
            raise ValueError()
        return {"video_id": vid, "url": canonical(vid), "title": d["title"][:300],
                "channel": str(d.get("author_name", ""))[:200],
                "duration_seconds": None, "thumbnail": "https://i.ytimg.com/vi/" + vid + "/hqdefault.jpg",
                "convertible": None, "max_duration_seconds": MAX_DURATION,
                "qualities_kbps": list(QUALITIES), "estimated_bytes": None,
                "metadata_source": "youtube_oembed", "extraction_status": "unverified",
                "extraction_error": {"code": failure.code, "message": failure.message}}
    except Exception:
        raise failure from None

def metadata(vid, allow_partial=False):
    global BLOCK_UNTIL, BLOCK_ERROR
    now = time.monotonic()
    with CACHE_LOCK:
        item = CACHE.get(vid)
        if item and item[0] > now and (allow_partial or item[1]["metadata_source"] == "extractor"):
            return item[1]
    try:
        if BLOCK_ERROR and now < BLOCK_UNTIL:
            raise BLOCK_ERROR
        result = extract_metadata(vid)
        BLOCK_UNTIL, BLOCK_ERROR = 0.0, None
    except ApiError as e:
        if e.code in ("YOUTUBE_BOT_CHECK", "YOUTUBE_RATE_LIMIT") and now >= BLOCK_UNTIL:
            BLOCK_UNTIL, BLOCK_ERROR = now + 120, e
        if not allow_partial:
            raise
        result = oembed_metadata(vid, e)
    ttl = 600 if result["metadata_source"] == "extractor" else 60
    with CACHE_LOCK:
        for k in list(CACHE):
            if CACHE[k][0] <= now:
                CACHE.pop(k, None)
        if len(CACHE) >= 128:
            CACHE.pop(next(iter(CACHE)))
        CACHE[vid] = (now + ttl, result)
    return result

def authorize(header):
    return len(header) <= 512 and hmac.compare_digest(header.encode(), KEY)

def rate_check():
    now = time.monotonic()
    with RATE_LOCK:
        while REQUESTS and REQUESTS[0] <= now - 60:
            REQUESTS.popleft()
        if len(REQUESTS) >= 12:
            raise ApiError(429, "RATE_LIMIT", "Too many requests. Retry later.")
        REQUESTS.append(now)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "orto"
    sys_version = ""
    def setup(self):
        self.request.settimeout(15)
        super().setup()
    def log_message(self, fmt, *args):
        pass
    def headers_common(self, status, content_type, size):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
    def reply(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.headers_common(status, "application/json; charset=utf-8", len(data))
        self.end_headers()
        self.wfile.write(data)
    def error(self, e):
        self.reply(e.status, {"error": {"code": e.code, "message": e.message}})
    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"ok": True, "revision": REVISION})
        else:
            self.reply(404, {"error": {"code": "NOT_FOUND", "message": "Not found."}})
    def send_mp3(self, dest, title):
        size = dest.stat().st_size
        if not 0 < size <= MAX_BYTES:
            raise ApiError(502, "OUTPUT_LIMIT", "Invalid output size.")
        title = re.sub(r'[^\w .()-]', "_", title).strip(" .")[:100] or "audio"
        self.headers_common(200, "audio/mpeg", size)
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(title+".mp3", safe=""))
        self.end_headers()
        with dest.open("rb") as f:
            shutil.copyfileobj(f, self.wfile, 65536)

    def convert_file(self):
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/octet-stream":
            raise ApiError(415, "INVALID_CONTENT_TYPE", "Use a binary application/octet-stream body.")
        if self.headers.get("X-Authorized") != "true":
            raise ApiError(400, "INVALID_OPTIONS", "Confirm authorization with X-Authorized: true.")
        try:
            q = int(self.headers.get("X-Audio-Quality", ""))
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "INVALID_OPTIONS", "Valid bitrate and body size required.") from None
        if q not in QUALITIES:
            raise ApiError(400, "INVALID_OPTIONS", "Unsupported MP3 bitrate.")
        if not 0 < n <= MAX_BYTES:
            raise ApiError(413, "SOURCE_LIMIT", "Upload must be between 1 byte and 100 MB.")
        with tempfile.TemporaryDirectory(prefix="orto-upload-") as td:
            src = Path(td) / "input"
            dest = Path(td) / "result.mp3"
            with src.open("wb") as f:
                remaining = n
                deadline = time.monotonic() + 120
                while remaining:
                    if time.monotonic() > deadline:
                        raise ApiError(408, "UPLOAD_TIMEOUT", "Upload timed out.")
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        raise ApiError(400, "INCOMPLETE_UPLOAD", "Incomplete request body.")
                    f.write(chunk)
                    remaining -= len(chunk)
            # Only local file input and known media demuxers. Never fetch URLs from uploaded content.
            common = ["-v", "error", "-protocol_whitelist", "file", "-format_whitelist", MEDIA_FORMATS]
            try:
                raw = run(["ffprobe", *common, "-show_entries", "format=duration:stream=codec_type",
                           "-of", "json", str(src)], 20, "Media inspection", td)
                info = json.loads(raw)
                duration = float(info["format"]["duration"])
                if not math.isfinite(duration) or duration <= 0 or not any(x.get("codec_type") == "audio" for x in info.get("streams", [])):
                    raise ValueError()
            except (ApiError, ValueError, TypeError, KeyError):
                raise ApiError(422, "INVALID_MEDIA", "Unsupported media, missing audio, or unknown duration.") from None
            if duration > MAX_DURATION:
                raise ApiError(422, "DURATION_LIMIT", "Media exceeds 20 minutes.")
            run(["ffmpeg", "-nostdin", "-y", *common, "-threads", "1", "-i", str(src),
                 "-map", "0:a:0", "-vn", "-t", str(MAX_DURATION), "-c:a", "libmp3lame",
                 "-b:a", str(q)+"k", "-threads", "1", str(dest)], 180, "Audio conversion", td)
            self.send_mp3(dest, "audio")

    def do_POST(self):
        locked = False
        try:
            if not authorize(self.headers.get("X-API-Key", "")):
                raise ApiError(401, "UNAUTHORIZED", "Valid API key required.")
            if self.path == "/v1/convert-file":
                rate_check()
                locked = WORK.acquire(blocking=False)
                if not locked:
                    raise ApiError(429, "BUSY", "Server is busy. Retry later.")
                return self.convert_file()
            if self.path not in ("/v1/metadata", "/v1/convert"):
                raise ApiError(404, "NOT_FOUND", "Not found.")
            if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
                raise ApiError(415, "INVALID_CONTENT_TYPE", "Use application/json.")
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 4096:
                    raise ValueError()
                d = json.loads(self.rfile.read(n))
                if not isinstance(d, dict):
                    raise ValueError()
            except (ValueError, UnicodeError):
                raise ApiError(400, "INVALID_BODY", "Invalid JSON or request size.") from None
            vid = parse_video(d.get("url"))
            convert = self.path == "/v1/convert"
            if convert:
                q = d.get("quality")
                if type(q) is not int or q not in QUALITIES or d.get("authorized") is not True:
                    raise ApiError(400, "INVALID_OPTIONS", "Choose a supported quality and confirm authorization.")
            rate_check()
            locked = WORK.acquire(blocking=False)
            if not locked:
                raise ApiError(429, "BUSY", "Server is busy. Retry later.")
            info = metadata(vid, allow_partial=not convert)
            if not convert:
                return self.reply(200, info)
            if not info["convertible"]:
                raise ApiError(422, "DURATION_LIMIT", "Video exceeds 20 minutes.")
            with tempfile.TemporaryDirectory(prefix="orto-") as td:
                ytdlp(vid, "--format", "bestaudio", "--max-filesize", "100M",
                      "--match-filter", "duration <= 1200 & !is_live",
                      "--output", "source.%(ext)s", seconds=140, cwd=td)
                paths = [p for p in Path(td).glob("source.*") if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
                if len(paths) != 1 or paths[0].stat().st_size > MAX_BYTES:
                    raise ApiError(422, "SOURCE_LIMIT", "Audio unavailable or exceeds 100 MB.")
                dest = Path(td) / "result.mp3"
                run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(paths[0]),
                     "-vn", "-t", str(MAX_DURATION), "-c:a", "libmp3lame", "-b:a", str(q)+"k",
                     "-threads", "1", str(dest)], 180, "Audio conversion", td)
                self.send_mp3(dest, info["title"] or vid)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        except ApiError as e:
            self.error(e)
        except Exception as e:
            print("Internal error:", type(e).__name__, file=sys.stderr, flush=True)
            self.reply(500, {"error": {"code": "INTERNAL_ERROR", "message": "Internal server error."}})
        finally:
            if locked:
                WORK.release()

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16
    slots = threading.BoundedSemaphore(16)
    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

if __name__ == "__main__":
    if len(KEY) < 32 or len(KEY) > 256:
        sys.exit("API_KEY must be set to a strong secret of 32–256 bytes.")
    for tool in ("ffmpeg", "ffprobe", "node"):
        if not shutil.which(tool):
            sys.exit("Required executable missing: "+tool)
    try:
        versions = {"yt-dlp": version("yt-dlp"), "yt-dlp-ejs": version("yt-dlp-ejs"),
                    "node": subprocess.check_output(["node", "--version"], text=True, timeout=5).strip(),
                    "ffmpeg": subprocess.check_output(["ffmpeg", "-version"], text=True, timeout=5).splitlines()[0]}
        print(json.dumps({"runtime": versions, "revision": REVISION}), flush=True)
    except Exception:
        sys.exit("Runtime verification failed.")
    port = int(os.environ.get("PORT", "10000"))
    host = os.environ.get("HOST", "0.0.0.0")
    print("Listening on port", port, flush=True)
    Server((host, port), Handler).serve_forever()
