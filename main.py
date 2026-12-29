import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

app = FastAPI(title="NABIL YT API")

# API key: environment variable e API_KEY thakle seta, na thakle ei default key
DEFAULT_API_KEY = "NABILYTAPI777292"
API_KEY = (os.environ.get("API_KEY") or DEFAULT_API_KEY).strip()
MIN_KEY_LEN = 16

# Startup validation: API_KEY na thakle (ba khub choto hole) server chalu-i hobe na
if not API_KEY:
    raise SystemExit(
        "\n[STARTUP ERROR] API_KEY environment variable set kora nei.\n"
        "  Ekta key banan:  python -c \"import secrets; print(secrets.token_urlsafe(32))\"\n"
        "  Tarpor set korun: export API_KEY=\"apnar_key\"  (ba hosting er Environment settings e)\n"
    )
if len(API_KEY) < MIN_KEY_LEN:
    raise SystemExit(
        f"\n[STARTUP ERROR] API_KEY khub choto ({len(API_KEY)} character). "
        f"Kompokkhe {MIN_KEY_LEN} character lagbe.\n"
    )
_DEFAULT_COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
COOKIES_FILE = os.environ.get("YT_COOKIES_FILE", _DEFAULT_COOKIES).strip()
YTDLP_TIMEOUT = int(os.environ.get("YTDLP_TIMEOUT", "240"))

# m4a age chai: browser, iPhone, Discord/Telegram bot shob jaygay play hoy
AUDIO_FMT = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best[height<=480]/best"

# (cookies use korbe kina, extra args)
AUDIO_ATTEMPTS = [
    (True,  ["-f", AUDIO_FMT]),
    (True,  ["--extractor-args", "youtube:player_client=tv,web_safari", "-f", AUDIO_FMT]),
    (True,  ["--extractor-args", "youtube:player_client=mweb,web_embedded", "-f", AUDIO_FMT]),
    (False, ["--extractor-args", "youtube:player_client=tv,web_safari", "-f", AUDIO_FMT]),
    (False, ["--extractor-args", "youtube:player_client=android_vr,tv_embedded", "-f", AUDIO_FMT]),
]

MIME = {
    "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac",
    "webm": "audio/webm", "opus": "audio/ogg", "ogg": "audio/ogg",
    "mp3": "audio/mpeg", "wav": "audio/wav",
}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _check_key(x_key: Optional[str]):
    if not x_key or not secrets.compare_digest(x_key, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Key")


def _js_runtime_args() -> list[str]:
    # Notun yt-dlp YouTube er jonno ekta JS runtime (deno/node) chay, na thakle
    # onek format pay na ba "Requested format is not available" dey
    for rt in ("deno", "node", "bun"):
        if shutil.which(rt):
            return ["--js-runtimes", rt] if rt != "deno" else []
    return []


def _yt_base_args(tmp_dir: Optional[str] = None, use_cookies: bool = True) -> list[str]:
    args = ["yt-dlp", "--no-playlist", "--no-progress", "--force-ipv4",
            "--retries", "3", "--extractor-retries", "2"]
    args += _js_runtime_args()
    if use_cookies and COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        # yt-dlp cookies file e abar likhe — ekshathe onek request e file nosto hoy.
        # Tai protiti request e alada copy use kori.
        cookie_path = COOKIES_FILE
        if tmp_dir:
            cookie_path = os.path.join(tmp_dir, "cookies.txt")
            shutil.copyfile(COOKIES_FILE, cookie_path)
        args += ["--cookies", cookie_path]
    return args


def _normalize_url(raw: str) -> str:
    raw = raw.strip()
    if ID_RE.match(raw):
        return f"https://www.youtube.com/watch?v={raw}"
    if not re.match(r"^https?://", raw, re.I):
        raise HTTPException(status_code=400, detail="url must be a YouTube link or 11-char video id")
    return raw


def _cleanup_dir(path: str):
    shutil.rmtree(path, ignore_errors=True)


def _clear_downloads(path: str):
    for name in os.listdir(path):
        if name == "cookies.txt":
            continue
        target = os.path.join(path, name)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        else:
            try:
                os.remove(target)
            except OSError:
                pass


def _short_err(stderr: str) -> str:
    lines = [l for l in (stderr or "").splitlines() if "ERROR" in l]
    return (lines[-1] if lines else (stderr or "").strip()[-400:])[:400]


@app.get("/")
def health():
    try:
        ver = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception as e:
        ver = f"not found: {e}"
    return {
        "ok": True,
        "service": "nabil-yt-api",
        "yt_dlp_version": ver,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "js_runtime": next((r for r in ("deno", "node", "bun") if shutil.which(r)), None),
        "cookies_loaded": bool(COOKIES_FILE and os.path.isfile(COOKIES_FILE)),
        "api_key_set": bool(API_KEY),
    }


@app.get("/search")
def search(q: str = Query(..., min_length=1), x_key: Optional[str] = Header(default=None)):
    _check_key(x_key)
    q = q.strip()
    is_url = bool(re.match(r"^https?://", q, re.I))
    target = q if is_url else f"ytsearch5:{q}"
    tmp_dir = tempfile.mkdtemp(prefix="ytsearch_")
    cmd = _yt_base_args(tmp_dir, use_cookies=True) + ["--dump-json", "--flat-playlist", target]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as e:
        _cleanup_dir(tmp_dir)
        raise HTTPException(status_code=500, detail=f"Search error: {e}")
    _cleanup_dir(tmp_dir)

    results = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue
        vid = data.get("id")
        if not vid:
            continue
        dur = data.get("duration")
        results.append({
            "id": vid,
            "title": data.get("title") or "Unknown",
            "url": f"https://www.youtube.com/watch?v={vid}",
            "duration": dur if isinstance(dur, (int, float)) else None,
            "live": bool(data.get("is_live")) or data.get("live_status") == "is_live",
        })

    if not results:
        return JSONResponse(status_code=404, content={"results": [], "error": _short_err(proc.stderr)})
    return {"results": results}


@app.get("/audio")
def audio(
    url: str = Query(..., min_length=1),
    title: str = Query(default="track"),
    download: bool = Query(default=False, description="true dile download hobe, na dile browser/player e play hobe"),
    x_key: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None, description="<audio src> e header deya jay na, tai ?key= o chole"),
):
    _check_key(x_key or key)
    url = _normalize_url(url)
    tmp_dir = tempfile.mkdtemp(prefix="ytapi_")
    out_tmpl = os.path.join(tmp_dir, "audio.%(ext)s")

    files: list[str] = []
    errors: list[str] = []

    for use_cookies, extra in AUDIO_ATTEMPTS:
        _clear_downloads(tmp_dir)
        cmd = (_yt_base_args(tmp_dir, use_cookies=use_cookies) + extra
               + ["--match-filter", "!is_live", "-o", out_tmpl, url])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=YTDLP_TIMEOUT)
        except subprocess.TimeoutExpired:
            errors.append("timeout")
            continue
        except Exception as e:
            errors.append(str(e))
            continue

        files = [
            os.path.join(tmp_dir, f) for f in os.listdir(tmp_dir)
            if f.startswith("audio.") and not f.endswith((".part", ".ytdl", ".temp"))
            and os.path.getsize(os.path.join(tmp_dir, f)) > 0
        ]
        if proc.returncode == 0 and files:
            break
        files = []
        err = _short_err(proc.stderr)
        errors.append(err)
        print(f"[AUDIO RETRY FAIL] cookies={use_cookies} extra={extra} err={err}")
        # Video private/removed hole baki try kore labh nai
        if re.search(r"Private video|Video unavailable|removed|copyright", err, re.I):
            break

    if not files:
        _cleanup_dir(tmp_dir)
        last = errors[-1] if errors else "unknown error"
        hint = ""
        if re.search(r"Sign in to confirm|not a bot", " ".join(errors), re.I):
            hint = " | Hint: server IP block kora. Notun cookies.txt dao ba proxy use koro."
        raise HTTPException(status_code=502, detail=f"yt-dlp failed: {last}{hint}")

    file_path = max(files, key=os.path.getsize)
    ext = os.path.splitext(file_path)[1].lstrip(".").lower() or "m4a"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", title)[:40].strip("_") or "track"

    return FileResponse(
        path=file_path,
        media_type=MIME.get(ext, "application/octet-stream"),
        filename=f"{safe_name}.{ext}",
        content_disposition_type="attachment" if download else "inline",
        headers={"X-Ext": ext, "Accept-Ranges": "bytes", "Cache-Control": "no-store"},
        background=BackgroundTask(_cleanup_dir, tmp_dir),
    )
