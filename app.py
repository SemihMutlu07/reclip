import os
import sys
import re
import time
import json
import shutil
import select
import uuid
import tempfile
import threading
import subprocess
import importlib.util
from urllib.parse import quote
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)

# Prefer H.264 + AAC so the merged MP4 plays everywhere (WhatsApp, iOS).
# Prefer direct progressive/DASH HTTPS over HLS (m3u8) to avoid fragment churn,
# slow startup, and mid-stream truncation.
H264_VIDEO_SELECTOR = (
    "bestvideo[vcodec^=avc1][ext=mp4][protocol^=http][protocol!=m3u8_native][protocol!=m3u8]/"
    "bestvideo[vcodec^=avc1][ext=mp4]/bestvideo[vcodec^=avc1]/bestvideo[ext=mp4]/bestvideo"
)
AAC_AUDIO_SELECTOR = (
    "bestaudio[ext=m4a][format_note*=original][protocol^=http][protocol!=m3u8_native][protocol!=m3u8]/"
    "bestaudio[ext=m4a][protocol^=http][protocol!=m3u8_native][protocol!=m3u8]/"
    "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio"
)
BEST_COMBINED_SELECTOR = "best[vcodec^=avc1][ext=mp4]/best[vcodec^=avc1]/best[ext=mp4]/best"

_FRAGMENTED_PROTOCOLS = {"m3u8", "m3u8_native", "http_dash_segments"}

INSTAGRAM_PHOTO_CAROUSEL_ERROR = (
    "ReClip and yt-dlp do not yet support image-only Instagram carousel media."
)

FIRST_BYTE_TIMEOUT = 60


def _transcode_enabled() -> bool:
    """Whether to re-encode non-H.264 video to H.264 when merging.

    Disable with RECLIP_WHATSAPP_COMPAT=0 to keep the original video stream.
    """
    val = os.environ.get("RECLIP_WHATSAPP_COMPAT", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def _resolve_ytdlp():
    """Return the yt-dlp invocation as a list of argv tokens.

    Prefer the yt-dlp *module* inside the running interpreter. This is robust
    against project venvs that were copied/moved from another machine, where
    the `venv/bin/yt-dlp` script carries a stale shebang to an interpreter that
    no longer exists (which surfaces as `FileNotFoundError` / ENOENT).
    """
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    bin_ytdlp = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "yt-dlp")
    if os.path.isfile(bin_ytdlp):
        return [bin_ytdlp]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    return ["yt-dlp"]


YTDLP = _resolve_ytdlp()


# --------------------------------------------------------------------------- #
# TikTok support. yt-dlp can no longer strip TikTok's page with a bare request,
# but with `--impersonate chrome` (curl_cffi installed) it impersonates a real
# Chrome TLS fingerprint and solves the anti-bot JS challenge itself — no browser
# window needed. TikTok's challenge is intermittent, so we retry a few times.
# --------------------------------------------------------------------------- #

def _is_tiktok(url: str) -> bool:
    return "tiktok.com" in url.lower()


def _impersonate_ytdlp() -> list:
    """Base yt-dlp command for TikTok: impersonate Chrome (uses curl_cffi)."""
    return [*YTDLP, "--no-playlist", "--impersonate", "chrome"]


def _tiktok_fetch_info(url: str) -> dict:
    """Return TikTok metadata via yt-dlp + Chrome impersonation."""
    last_error = ""
    for attempt in range(4):
        cmd = [*_impersonate_ytdlp(), "-j", url]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        except (subprocess.TimeoutExpired, OSError) as e:
            last_error = str(e)
            continue
        if result.returncode == 0:
            try:
                info = json.loads(result.stdout)
            except json.JSONDecodeError as e:
                return {"error": f"Could not parse video info: {e}"}
            formats = _pick_video_formats(info.get("formats", []))
            if not formats:
                formats = [{
                    "id": "all",
                    "label": "Video",
                    "height": None,
                    "vcodec": "",
                    "combined": True,
                    "ext": "mp4",
                }]
            return {
                "title": info.get("title") or info.get("fulltitle") or "TikTok video",
                "thumbnail": info.get("thumbnail") or "",
                "duration": info.get("duration"),
                "uploader": info.get("uploader") or info.get("channel") or "TikTok",
                "formats": formats,
            }
        last_error = _ytdlp_error(result.stderr)
        time.sleep(1.5)
    if not last_error:
        last_error = "Could not fetch TikTok video info"
    if "impersonate" in last_error.lower() or "curl_cffi" in last_error.lower():
        last_error += " (install curl-cffi for TikTok: pip install curl-cffi)"
    return {"error": last_error}


def _ytdlp_error(stderr: str) -> str:
    """Return the meaningful yt-dlp ERROR line when present."""
    lines = [ln.strip() for ln in stderr.strip().splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("ERROR:"):
            return ln
    return lines[-1] if lines else "yt-dlp failed"


def _instagram_photo_carousel_error(stderr: str, url: str) -> str | None:
    """Detect Instagram image-only carousel posts from yt-dlp output."""
    if "instagram.com" not in url.lower():
        return None
    stderr_lower = stderr.lower()
    if "no video formats found" not in stderr_lower:
        return None
    if stderr_lower.count("no video formats found") > 1:
        return INSTAGRAM_PHOTO_CAROUSEL_ERROR
    j_result = subprocess.run(
        [*YTDLP, "--no-playlist", "-J", url],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if not j_result.stdout.strip():
        return INSTAGRAM_PHOTO_CAROUSEL_ERROR
    try:
        info = json.loads(j_result.stdout)
    except json.JSONDecodeError:
        return INSTAGRAM_PHOTO_CAROUSEL_ERROR
    if info.get("_type") != "playlist":
        return None
    entries = info.get("entries") or []
    if info.get("playlist_count", 0) > 0 and entries and all(e is None for e in entries):
        return INSTAGRAM_PHOTO_CAROUSEL_ERROR
    return None


def _info_error(stderr: str, url: str) -> str:
    ig_err = _instagram_photo_carousel_error(stderr, url)
    if ig_err:
        return ig_err
    return _ytdlp_error(stderr)


def _is_h264(fmt: dict) -> bool:
    vcodec = (fmt.get("vcodec") or "").lower()
    return vcodec.startswith("avc1") or "h264" in vcodec


def _is_unknown_video_metadata(fmt: dict) -> bool:
    """Video stream with no codec tag (e.g. some X/http progressive URLs)."""
    return (
        fmt.get("vcodec", "none") == "none"
        and fmt.get("video_ext", "none") != "none"
    )


def _is_video_only_format(fmt: dict) -> bool:
    vcodec = (fmt.get("vcodec") or "").lower()
    return bool(vcodec and vcodec != "none")


def _format_tbr(fmt: dict) -> float:
    return fmt.get("tbr") or fmt.get("vbr") or 0


def _is_direct_http(fmt: dict) -> bool:
    proto = (fmt.get("protocol") or "").strip().lower()
    return proto not in _FRAGMENTED_PROTOCOLS


def _format_rank(fmt: dict) -> tuple[bool, float]:
    return (_is_direct_http(fmt), _format_tbr(fmt))


def _picked_format(fmt: dict, label: str, height) -> dict:
    """Format entry the UI sends back to /api/stream."""
    ext = fmt.get("ext") or fmt.get("video_ext") or "mp4"
    combined = fmt.get("acodec") not in (None, "none") or _is_unknown_video_metadata(fmt)
    entry = {
        "id": fmt["format_id"],
        "label": label,
        "height": height,
        "vcodec": fmt.get("vcodec") or "",
        "combined": combined,
        "ext": ext,
    }
    size = fmt.get("filesize")
    if isinstance(size, int) and size > 0:
        entry["size"] = size
    return entry


def _pick_video_formats(formats: list) -> list:
    """WhatsApp MP4 picker: H.264 first; unknown-metadata fallback; VP9/HEVC only if no H.264."""
    by_height: dict[int, list] = {}
    unknown_no_height = []

    for fmt in formats:
        if _is_h264(fmt) or _is_unknown_video_metadata(fmt):
            height = fmt.get("height")
            if height:
                by_height.setdefault(height, []).append(fmt)
            elif _is_unknown_video_metadata(fmt):
                unknown_no_height.append(fmt)

    picked = []
    for height, fmts in by_height.items():
        h264_fmts = [f for f in fmts if _is_h264(f)]
        if h264_fmts:
            best = max(h264_fmts, key=_format_rank)
        else:
            unknown_fmts = [f for f in fmts if _is_unknown_video_metadata(f)]
            if not unknown_fmts:
                continue
            best = max(unknown_fmts, key=_format_rank)
        picked.append(_picked_format(best, f"{height}p", height))

    for fmt in unknown_no_height:
        picked.append(_picked_format(fmt, "Original", 0))

    if not any(_is_h264(f) for f in formats):
        picked_heights = {p["height"] for p in picked if p["height"]}
        fallback_by_height: dict[int, list] = {}
        for fmt in formats:
            height = fmt.get("height")
            if height and height not in picked_heights and _is_video_only_format(fmt):
                fallback_by_height.setdefault(height, []).append(fmt)
        for height, fmts in fallback_by_height.items():
            best = max(fmts, key=_format_rank)
            picked.append(_picked_format(best, f"{height}p", height))

    picked.sort(key=lambda x: x["height"], reverse=True)
    return picked


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output.

    With ``-j`` yt-dlp prints one JSON object per line. Some extractors
    emit multiple videos even with ``--no-playlist``, so stdout contains
    several objects and a plain ``json.loads`` raises "Extra data".
    Return the first valid object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


# --------------------------------------------------------------------------- #
# Streaming download: bytes go straight from yt-dlp/ffmpeg into the browser's
# own download manager, so Chrome shows the download and its progress.
# --------------------------------------------------------------------------- #

def _safe_filename(title: str, ext: str) -> str:
    safe = "".join(c for c in (title or "") if c not in r'\/:*?"<>|').strip()[:100].strip()
    return f"{safe}{ext}" if safe else f"reclip{ext}"


def _clean_ext(ext: str | None, default: str = "mp4") -> str:
    ext = (ext or "").strip().lower().lstrip(".")
    return ext if re.fullmatch(r"[a-z0-9]{2,5}", ext) else default


def _stream_plan(url, format_choice, format_id, combined, vcodec, title, ext) -> dict:
    """Build the process plan for one browser download.

    - video, video-only format: yt-dlp video pipe + yt-dlp audio pipe -> ffmpeg
      (streaming fragmented MP4, H.264/AAC) -> browser
    - video, combined (progressive) format: yt-dlp bytes stream as-is
    - audio: yt-dlp audio pipe -> ffmpeg (MP3) -> browser
    """
    base = _impersonate_ytdlp() if _is_tiktok(url) else [*YTDLP, "--no-playlist"]
    base = [*base, "--retries", "10", "--fragment-retries", "10"]

    if format_choice == "audio":
        return {
            "ytdlp": [*base, "-f", AAC_AUDIO_SELECTOR, "-o", "-", url],
            "ytdlp_audio": None,
            "ffmpeg": [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-vn", "-c:a", "libmp3lame", "-b:a", "192k",
                "-f", "mp3", "pipe:1",
            ],
            "content_type": "audio/mpeg",
            "filename": _safe_filename(title, ".mp3"),
        }

    fmt = (format_id or "").strip()
    if fmt == "all":
        fmt = ""

    if combined:
        ext_clean = _clean_ext(ext, "mp4")
        content_type = {
            "webm": "video/webm",
            "mkv": "video/x-matroska",
            "mov": "video/quicktime",
        }.get(ext_clean, "video/mp4")
        return {
            "ytdlp": [*base, "-f", fmt or BEST_COMBINED_SELECTOR, "-o", "-", url],
            "ytdlp_audio": None,
            "ffmpeg": None,
            "content_type": content_type,
            "filename": _safe_filename(title, f".{ext_clean}"),
        }

    vcodec_l = (vcodec or "").lower()
    if _transcode_enabled() and vcodec_l and not (vcodec_l.startswith("avc1") or "h264" in vcodec_l):
        video_args = [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-profile:v", "main",
        ]
    else:
        video_args = ["-c:v", "copy"]

    return {
        "ytdlp": [*base, "-f", fmt or H264_VIDEO_SELECTOR, "-o", "-", url],
        "ytdlp_audio": [*base, "-f", AAC_AUDIO_SELECTOR, "-o", "-", url],
        "ffmpeg": [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:IN_VIDEO", "-i", "pipe:IN_AUDIO",
            *video_args,
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "128k",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "pipe:1",
        ],
        "content_type": "video/mp4",
        "filename": _safe_filename(title, ".mp4"),
    }


class _Pipeline:
    """Running producer processes and their pipes for one stream."""

    def __init__(self):
        self.procs = []
        self.err_files = []
        self.stdout = None
        self.fd = None
        # yt-dlp writes fragment temp files (e.g. "--Frag42.part") relative to
        # its cwd when streaming "-o -"; keep them in a private temp dir.
        self.workdir = tempfile.mkdtemp(prefix="reclip-")

    def close(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        deadline = time.time() + 2
        for p in self.procs:
            try:
                p.wait(timeout=max(0.05, deadline - time.time()))
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except OSError:
                    pass
        if self.stdout is not None:
            try:
                self.stdout.close()
            except OSError:
                pass
            self.stdout = None
        for f in self.err_files:
            try:
                f.close()
            except OSError:
                pass
        self.err_files = []
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
            self.workdir = None


def _spawn_pipeline_proc(pipe: _Pipeline, cmd, **kwargs):
    return subprocess.Popen(cmd, cwd=pipe.workdir, bufsize=0, **kwargs)


def _start_pipeline(plan: dict) -> _Pipeline:
    pipe = _Pipeline()

    def err_tmp():
        f = tempfile.TemporaryFile()
        pipe.err_files.append(f)
        return f

    if plan["ffmpeg"] is None:
        yt = _spawn_pipeline_proc(
            pipe, plan["ytdlp"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=err_tmp(),
        )
        pipe.procs.append(yt)
        pipe.stdout = yt.stdout
        pipe.fd = yt.stdout.fileno()
        return pipe

    if plan["ytdlp_audio"] is None:
        # One producer feeding ffmpeg on stdin.
        yt = _spawn_pipeline_proc(
            pipe, plan["ytdlp"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=err_tmp(),
        )
        pipe.procs.append(yt)
        ff = _spawn_pipeline_proc(
            pipe, plan["ffmpeg"], stdin=yt.stdout,
            stdout=subprocess.PIPE, stderr=err_tmp(),
        )
        pipe.procs.append(ff)
        try:
            yt.stdout.close()
        except OSError:
            pass
        pipe.stdout = ff.stdout
        pipe.fd = ff.stdout.fileno()
        return pipe

    # Two producers (video + audio) feeding one ffmpeg process.
    v = _spawn_pipeline_proc(
        pipe, plan["ytdlp"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=err_tmp(),
    )
    pipe.procs.append(v)
    a = _spawn_pipeline_proc(
        pipe, plan["ytdlp_audio"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=err_tmp(),
    )
    pipe.procs.append(a)
    vfd = v.stdout.fileno()
    afd = a.stdout.fileno()
    cmd = [
        f"pipe:{vfd}" if tok == "pipe:IN_VIDEO" else
        f"pipe:{afd}" if tok == "pipe:IN_AUDIO" else tok
        for tok in plan["ffmpeg"]
    ]
    ff = _spawn_pipeline_proc(
        pipe, cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=err_tmp(), pass_fds=(vfd, afd),
    )
    pipe.procs.append(ff)
    try:
        v.stdout.close()
    except OSError:
        pass
    try:
        a.stdout.close()
    except OSError:
        pass
    pipe.stdout = ff.stdout
    pipe.fd = ff.stdout.fileno()
    return pipe


def _pipeline_error(pipe: _Pipeline, url: str) -> str:
    """Pick the most useful error message from the pipeline's stderr files."""
    texts = []
    for f in pipe.err_files:
        try:
            f.seek(0)
            text = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        if text.strip():
            texts.append(text)
    for text in texts:
        if "ERROR:" in text:
            return _info_error(text, url)
    for text in texts:
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        if lines:
            return lines[-1]
    return "Download failed"


def _read_first_chunk(pipe: _Pipeline, timeout: int):
    """Block until the first media chunk arrives or the timeout expires."""
    ready, _, _ = select.select([pipe.fd], [], [], timeout)
    if not ready:
        return None
    return os.read(pipe.fd, 65536)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    # yt-dlp can no longer extract TikTok, so use a real browser for metadata.
    if _is_tiktok(url):
        info = _tiktok_fetch_info(url)
        if "error" in info:
            return jsonify({"error": info["error"]}), 400
        return jsonify(info)

    cmd = [*YTDLP, "--no-playlist", "-j", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": _info_error(result.stderr, url)}), 400

        info = parse_ytdlp_json(result.stdout)
        formats = _pick_video_formats(info.get("formats", []))

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = [*YTDLP, "--flat-playlist", "-J", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": _info_error(result.stderr, url)}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# Prepared streams waiting for the browser to fetch them (keyed by token).
# /api/prepare starts the pipeline and waits for the first media chunk, so the
# page learns immediately whether the download is ready or failed. The browser
# then fetches /api/stream/<token> and its download manager takes over.
_pending_streams = {}
_pending_lock = threading.Lock()
PENDING_STREAM_TTL = 60


def _sweep_pending_streams():
    cutoff = time.time() - PENDING_STREAM_TTL
    with _pending_lock:
        for token, entry in list(_pending_streams.items()):
            if entry["created"] < cutoff:
                _pending_streams.pop(token, None)
                entry["pipe"].close()


@app.route("/api/prepare", methods=["POST"])
def prepare_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return jsonify({"error": "No URL provided"}), 400

    _sweep_pending_streams()
    plan = _stream_plan(
        url,
        data.get("format") or "video",
        data.get("format_id") or "",
        bool(data.get("combined")),
        data.get("vcodec") or "",
        data.get("title") or "",
        data.get("ext") or "",
    )

    attempts = 5 if _is_tiktok(url) else 1
    pipe = None
    first_chunk = None
    last_error = "Download failed"
    for attempt in range(attempts):
        pipe = _start_pipeline(plan)
        chunk = _read_first_chunk(pipe, FIRST_BYTE_TIMEOUT)
        if chunk:
            first_chunk = chunk
            break
        last_error = _pipeline_error(pipe, url)
        pipe.close()
        pipe = None
        if attempt + 1 < attempts:
            time.sleep(1.5)

    if first_chunk is None:
        return jsonify({"error": last_error}), 502

    token = uuid.uuid4().hex[:16]
    entry = {
        "pipe": pipe,
        "first_chunk": first_chunk,
        "plan": plan,
        "size": str(data.get("size") or ""),
        "created": time.time(),
    }
    with _pending_lock:
        _pending_streams[token] = entry
    return jsonify({"token": token, "filename": plan["filename"]})


@app.route("/api/stream/<token>")
def stream_download(token):
    """Stream a prepared media file directly to the browser as an attachment.

    The browser's download manager owns the transfer from the first byte, so
    the page is free and Chrome shows the download progress itself.
    """
    with _pending_lock:
        entry = _pending_streams.pop(token, None)
    if entry is None:
        return jsonify({"error": "Download request expired — press Download again"}), 404

    pipe = entry["pipe"]
    first_chunk = entry["first_chunk"]
    plan = entry["plan"]

    def generate():
        try:
            yield first_chunk
            while True:
                buf = os.read(pipe.fd, 65536)
                if not buf:
                    break
                yield buf
        finally:
            pipe.close()

    filename = plan["filename"]
    base, ext = os.path.splitext(filename)
    ascii_base = base.encode("ascii", "ignore").decode().replace('"', "").strip()
    ascii_name = f"{ascii_base}{ext}" if ascii_base else f"reclip{ext}"
    headers = {
        "Content-Type": plan["content_type"],
        "Content-Disposition": (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename)}"
        ),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    size = entry["size"].strip()
    if plan["ffmpeg"] is None and size.isdigit() and int(size) > 0:
        headers["Content-Length"] = size

    return Response(generate(), headers=headers, direct_passthrough=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    # Each download stream holds its request open; serve requests concurrently.
    app.run(host=host, port=port, threaded=True)
