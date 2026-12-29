import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

app = FastAPI(title="NABIL YT API")

DEFAULT_API_KEY = "NABILYTAPI777292"
API_KEY = (os.environ.get("API_KEY") or DEFAULT_API_KEY).strip()
MIN_KEY_LEN = 16

if not API_KEY:
    raise SystemExit("\n[STARTUP ERROR] API_KEY set kora nei.\n")
if len(API_KEY) < MIN_KEY_LEN:
    raise SystemExit(f"\n[STARTUP ERROR] API_KEY kompokkhe {MIN_KEY_LEN} character lagbe.\n")

_DEFAULT_COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
COOKIES_FILE = os.environ.get("YT_COOKIES_FILE", _DEFAULT_COOKIES).strip()
YT_PROXY = (os.environ.get("YT_PROXY") or "").strip()
YT_REMOTE_COMPONENTS = (os.environ.get("YT_REMOTE_COMPONENTS") or "").strip()
YTDLP_TIMEOUT = int(os.environ.get("YTDLP_TIMEOUT", "240"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))

DOWNLOAD_SEM = asyncio.Semaphore(max(1, MAX_CONCURRENT))

AUDIO_FMT = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best[height<=480]/best"

# (use_cookies, extractor_args_or_None, format_selector, extract_m4a_with_ffmpeg)
AUDIO_ATTEMPTS = [
    (True,  None, AUDIO_FMT, False),
    (True,  "youtube:player_client=tv_embedded,web_safari", AUDIO_FMT, False),
    (True,  "youtube:player_client=mweb,web", "bestaudio/best", False),
    (False, "youtube:player_client=tv_embedded,web_safari", AUDIO_FMT, False),
    (False, "youtube:player_client=android_vr,mweb", "bestaudio/best", shutil.which("ffmpeg") is not None),
]

MIME = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "webm": "audio/webm",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _check_key(x_key: Optional[str]):
    if not x_key or not secrets.compare_digest(x_key, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Key")


def _detect_js_runtime() -> Optional[str]:
    for rt in ("deno", "node", "bun"):
        if shutil.which(rt):
            return rt
    return None


def _yt_base_args(tmp_dir: Optional[str] = None, use_cookies: bool = True) -> list[str]:
    args = [
        "yt-dlp",
        "--no-playlist",
        "--no-progress",
        "--force-ipv4",
        "--retries", "3",
        "--extractor-retries", "3",
        "--no-check-certificates",
    ]
    rt = _detect_js_runtime()
    if rt:
        args += ["--js-runtimes", rt]
    if YT_REMOTE_COMPONENTS:
        args += ["--remote-components", YT_REMOTE_COMPONENTS]
    if YT_PROXY:
        args += ["--proxy", YT_PROXY]
    if use_cookies and COOKIES_FILE and os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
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
    lines = [l.strip() for l in (stderr or "").splitlines() if "ERROR" in l or "WARNING" in l]
    if lines:
        return " | ".join(lines[-2:])[:450]
    return (stderr or "").strip()[-450:]


@app.get("/")
def health():
    try:
        ver = subprocess.run(
            ["yt-dlp", "--version"], capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except Exception as e:
        ver = f"not found: {e}"
    return {
        "ok": True,
        "service": "nabil-yt-api",
        "yt_dlp_version": ver,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "js_runtime": _detect_js_runtime(),
        "proxy_set": bool(YT_PROXY),
        "cookies_loaded": bool(COOKIES_FILE and os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0),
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


def _run_audio_attempts(url: str, tmp_dir: str):
    out_tmpl = os.path.join(tmp_dir, "audio.%(ext)s")
    errors: list[str] = []

    for use_cookies, extractor_args, fmt, extract_m4a in AUDIO_ATTEMPTS:
        _clear_downloads(tmp_dir)
        cmd = _yt_base_args(tmp_dir, use_cookies=use_cookies)
        if extractor_args:
            cmd += ["--extractor-args", extractor_args]
        cmd += ["-f", fmt, "-o", out_tmpl]
        if extract_m4a:
            cmd += ["-x", "--audio-format", "m4a"]
        cmd.append(url)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=YTDLP_TIMEOUT)
        except subprocess.TimeoutExpired:
            errors.append(f"cookies={use_cookies}: timeout")
            continue
        except Exception as e:
            errors.append(f"cookies={use_cookies}: {e}")
            continue

        files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if f.startswith("audio.")
            and not f.endswith((".part", ".ytdl", ".temp"))
            and os.path.getsize(os.path.join(tmp_dir, f)) > 0
        ]
        if proc.returncode == 0 and files:
            return files, errors

        err = _short_err(proc.stderr) or f"exit={proc.returncode}"
        errors.append(f"cookies={use_cookies}: {err}")
        print(f"[AUDIO RETRY FAIL] cookies={use_cookies} client={extractor_args} err={err}")
        if re.search(r"Private video|Video unavailable|removed|copyright", err, re.I):
            break

    return [], errors


@app.get("/audio")
async def audio(
    url: str = Query(..., min_length=1),
    title: str = Query(default="track"),
    download: bool = Query(default=False),
    x_key: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
):
    _check_key(x_key or key)
    url = _normalize_url(url)
    tmp_dir = tempfile.mkdtemp(prefix="ytapi_")

    async with DOWNLOAD_SEM:
        files, errors = await asyncio.to_thread(_run_audio_attempts, url, tmp_dir)

    if not files:
        _cleanup_dir(tmp_dir)
        joined = " || ".join(errors) if errors else "unknown error"
        hint = ""
        if re.search(r"Sign in to confirm|not a bot|cookies", joined, re.I):
            hint = " | Server IP/cookies block: fresh Netscape cookies.txt ba residential YT_PROXY din."
        elif re.search(r"Requested format is not available|nsig|signature", joined, re.I):
            hint = " | yt-dlp update korun (pip install -U yt-dlp) ar deno/node install korun."
        raise HTTPException(status_code=502, detail=f"yt-dlp failed: {joined}{hint}")

    file_path = max(files, key=os.path.getsize)
    ext = os.path.splitext(file_path)[1].lstrip(".").lower() or "m4a"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", title)[:40].strip("_") or "track"
    encoded_name = quote(f"{safe_name}.{ext}")

    disposition = "attachment" if download else "inline"
    return FileResponse(
        path=file_path,
        media_type=MIME.get(ext, "application/octet-stream"),
        filename=f"{safe_name}.{ext}",
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}.{ext}"; filename*=UTF-8\'\'{encoded_name}',
            "X-Ext": ext,
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(_cleanup_dir, tmp_dir),
    )