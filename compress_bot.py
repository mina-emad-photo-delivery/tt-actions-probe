#!/usr/bin/env python3
"""
Telegram video compression bot.

Talks to a self-hosted telegram-bot-api server running in --local mode
(download without size limit, upload up to 2000 MB).

Pure Python 3 stdlib: no pip dependencies.

Config via environment:
  BOT_TOKEN              required, from BotFather
  API_BASE               default http://127.0.0.1:8081  (local bot-api server)
  TG_PREFIX_CONTAINER    default /var/lib/telegram-bot-api (path inside bot-api container)
  TG_PREFIX_HOST         default /srv/telegram-bot-api     (same dir on this host)
  WORK_DIR               default /srv/telegram-bot-api/work (must live inside the shared volume)
"""

import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import zipfile
import queue

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
API_BASE = os.environ.get("API_BASE", "http://127.0.0.1:8081").rstrip("/")
# Cloud mode: plain api.telegram.org (no local bot-api). Download limit ~20MB,
# upload limit ~50MB. Used by the small-file free-hosting prototype.
CLOUD = "api.telegram.org" in API_BASE
# Generous, explicit deadlines for long transfers: a 1.6 GB upload
# must never be cut by a library default.
UPLOAD_TIMEOUT = int(os.environ.get("UPLOAD_TIMEOUT", "600"))
sys.stderr.write("[build] compress_bot md5=%s guard=budget1 UPLOAD_TIMEOUT=%d jobids=1\n" % (__import__("hashlib").md5(open(__file__,"rb").read()).hexdigest(), UPLOAD_TIMEOUT))
DISK_RESERVE = int(os.environ.get("DISK_RESERVE_MB", "400")) * 1024 * 1024
WORK_FACTOR = float(os.environ.get("WORK_FACTOR", "2.2"))
sys.stderr.write("[build] compress_bot disk-guard v1 reserve=%dMB factor=%.1f\n" % (DISK_RESERVE // (1024*1024), WORK_FACTOR))
CLOUD_MAX_IN = int(os.environ.get("CLOUD_MAX_IN", str(19 * 1024 * 1024)))
PREFIX_CONTAINER = os.environ.get("TG_PREFIX_CONTAINER", "/var/lib/telegram-bot-api").rstrip("/")
PREFIX_HOST = os.environ.get("TG_PREFIX_HOST", "/srv/telegram-bot-api").rstrip("/")
WORK_DIR = os.environ.get("WORK_DIR", os.path.join(PREFIX_HOST, "work"))

PRESETS = {
    #        crf  max_width  audio_bitrate  label
    "low":    (30, 1280, "64k", "high compression (smaller size, lower quality)"),
    "medium": (26, 1920, "96k", "medium (default)"),
    "high":   (23, 1920, "128k", "high quality (bigger size)"),
}
PRESET_LABELS_AR = {
    "low": "ضغط عالي (حجم أصغر، جودة أقل)",
    "medium": "متوسط (افتراضي)",
    "high": "جودة عالية (حجم أكبر شوية)",
}
DEFAULT_PRESET = "medium"

os.makedirs(WORK_DIR, exist_ok=True)
STATE_PATH = os.environ.get("BOT_STATE", "/data/compress-state.json")

# Owner-only mode. FAIL CLOSED: chats are served only when explicitly allowed
# (ALLOWED_CHAT_IDS env) or after pairing with the PAIRING_CODE env code.
ALLOWED_CHAT_IDS = {x.strip() for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip()}
PAIRING_CODE = os.environ.get("PAIRING_CODE", "").strip()


def chat_allowed(state, chat_id):
    cid = str(chat_id)
    if ALLOWED_CHAT_IDS:
        return cid in ALLOWED_CHAT_IDS
    owner = state.get("owner_chat_id") if isinstance(state, dict) else None
    if owner:
        return cid == str(owner)
    return False  # fail closed: unconfigured means nobody is served


def try_pair(state, chat_id, text, msg_id):
    """Pair the first chat that presents the pairing code; no jobs run before
    owner verification. Returns True when this message paired."""
    if not PAIRING_CODE or state.get("owner_chat_id"):
        return False
    parts = text.split()
    candidate = ""
    if len(parts) == 2 and parts[0].startswith("/start"):
        candidate = parts[1]
    elif len(parts) == 1 and parts[0] and not parts[0].startswith("/"):
        candidate = parts[0]
    if candidate and hmac.compare_digest(candidate, PAIRING_CODE):
        state["owner_chat_id"] = str(chat_id)
        save_state(state)
        send_message(chat_id,
                     "تمام ✅ البوت اتربط بحسابك. ابعتلي الفيديو دلوقتي.",
                     reply_to=msg_id)
        log("paired owner chat %s" % chat_id)
        return True
    return False

_JOB = threading.local()
LOG_LOCK = threading.Lock()


def log(msg):
    with LOG_LOCK:
        _line = "[%s] [job=%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), getattr(_JOB, "id", "-"), msg)
        sys.stderr.write(_line)
        sys.stderr.flush()
        try:
            with open("/data/logs/compress-jobs.log", "a") as _fh:
                _fh.write(_line)
        except Exception:
            pass


# ---------------- Telegram API helpers ----------------

def api(method, params=None, timeout=60):
    url = "%s/bot%s/%s" % (API_BASE, BOT_TOKEN, method)
    data = None
    if params is not None:
        data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            _b = e.read().decode("utf-8", "replace").replace("\n", " ")[:300]
        except Exception:
            _b = ""
        e.msg = "%s | %s" % (e.msg, _b)
        raise
    if not out.get("ok"):
        raise RuntimeError("%s failed: %s" % (method, out))
    return out["result"]


def send_message(chat_id, text, reply_to=None):
    params = {"chat_id": chat_id, "text": text}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to}
    return api("sendMessage", params)


def edit_message(chat_id, message_id, text):
    try:
        api("editMessageText", {"chat_id": chat_id,
                                "message_id": message_id, "text": text})
    except Exception as e:
        log("edit_message failed: %s" % e)


def run_detached(cmd, timeout=UPLOAD_TIMEOUT):
    """Run a child with no controlling terminal and stdin on /dev/null.

    A child that inherits the console pty is stopped by job control (SIGTTIN/
    SIGTTOU) and then waits forever using no CPU, which is exactly what froze
    delivery after the download had already finished. setsid detaches it from
    the terminal and output goes to temp files instead of pipes.
    Returns (returncode, stdout_bytes, stderr_bytes).
    """
    out = tempfile.TemporaryFile()
    err = tempfile.TemporaryFile()
    devnull = os.open("/dev/null", os.O_RDONLY)
    actions = [(os.POSIX_SPAWN_DUP2, devnull, 0),
               (os.POSIX_SPAWN_DUP2, out.fileno(), 1),
               (os.POSIX_SPAWN_DUP2, err.fileno(), 2)]
    try:
        exe = cmd[0]
        if os.sep not in exe:
            exe = shutil.which(exe) or exe
        pid = os.posix_spawn(exe, cmd, os.environ, file_actions=actions, setsid=True)
    finally:
        os.close(devnull)
    deadline = (time.time() + timeout) if timeout else None
    rc = None
    while True:
        wpid, status = os.waitpid(pid, os.WNOHANG)
        if wpid == pid:
            rc = os.waitstatus_to_exitcode(status)
            break
        if deadline is not None and time.time() >= deadline:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
            rc = -9
            break
        time.sleep(0.05)
    out.seek(0)
    data = out.read()
    out.close()
    err.seek(0)
    errdata = err.read()
    err.close()
    return rc, data, errdata


def probe_video(path):
    """(width, height, duration_s) of the first video stream; zeros on failure."""
    try:
        rc, stdout, stderr = run_detached(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                           "-show_entries", "stream=width,height:format=duration",
                                           "-of", "json", path], timeout=60)
        data = json.loads(stdout.decode("utf-8", "replace") or "{}")
        st = (data.get("streams") or [{}])[0]
        return (int(st.get("width") or 0), int(st.get("height") or 0),
                int(float((data.get("format") or {}).get("duration") or 0) + 0.5))
    except Exception as e:
        log("ffprobe failed: %s" % e)
        return 0, 0, 0


def make_thumbnail(path):
    """JPEG cover (max 320 px, under 200 KB) next to the video; path or None."""
    dest = path + ".thumb.jpg"
    for t in ("1", "0"):
        try:
            run_detached(["ffmpeg", "-y", "-v", "error", "-ss", t, "-i", path, "-frames:v", "1",
                          "-vf", "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'", "-q:v", "5", dest],
                         timeout=60)
            if os.path.exists(dest) and 0 < os.path.getsize(dest) < 200 * 1024:
                return dest
        except Exception as e:
            log("thumbnail failed: %s" % e)
    return None


def send_video(chat_id, host_path, caption, reply_to=None):
    """Send a file; multipart upload in cloud mode, local path otherwise."""
    w, h, d = probe_video(host_path)
    meta = {"width": w, "height": h, "duration": d, "thumb": make_thumbnail(host_path)}
    log("video meta: %sx%s dur=%ss thumb=%s" % (w, h, d, "yes" if meta["thumb"] else "no"))
    if CLOUD:
        return send_video_multipart(chat_id, host_path, caption, reply_to, meta)
    container_path = host_to_container(host_path)
    params = {
        "chat_id": chat_id,
        "video": "file://%s" % container_path,
        "caption": caption,
        "supports_streaming": True,
    }
    for k in ("width", "height", "duration"):
        if meta.get(k):
            params[k] = meta[k]
    if meta.get("thumb"):
        params["thumbnail"] = "file://%s" % host_to_container(meta["thumb"])
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to}
    # No client-side timeout: the server uploads to Telegram, which can take
    # many minutes for multi-hundred-MB files.
    return api("sendVideo", params, timeout=UPLOAD_TIMEOUT)


def send_video_multipart(chat_id, host_path, caption, reply_to=None, meta=None):
    """Upload a video with multipart/form-data (cloud Bot API)."""
    boundary = "----tgbot%x" % int(time.time() * 1000)
    fields = {
        "chat_id": str(chat_id),
        "caption": caption,
        "supports_streaming": "true",
    }
    meta = meta or {}
    for k in ("width", "height", "duration"):
        if meta.get(k):
            fields[k] = str(meta[k])
    if meta.get("thumb"):
        fields["thumbnail"] = "attach://thumb"
    if reply_to:
        fields["reply_parameters"] = json.dumps({"message_id": reply_to})
    buf = []
    for k, v in fields.items():
        buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (boundary, k, v)).encode())
    if meta.get("thumb"):
        buf.append(("--%s\r\nContent-Disposition: form-data; name=\"thumb\"; "
                    "filename=\"thumb.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n" % boundary).encode())
        with open(meta["thumb"], "rb") as fh:
            buf.append(fh.read())
        buf.append(b"\r\n")
    fname = os.path.basename(host_path)
    buf.append(("--%s\r\nContent-Disposition: form-data; name=\"video\"; "
                "filename=\"%s\"\r\nContent-Type: video/mp4\r\n\r\n"
                % (boundary, fname)).encode())
    with open(host_path, "rb") as fh:
        buf.append(fh.read())
    buf.append(("\r\n--%s--\r\n" % boundary).encode())
    body = b"".join(buf)
    req = urllib.request.Request(
        "%s/bot%s/sendVideo" % (API_BASE, BOT_TOKEN), data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT) as resp:
        out = json.loads(resp.read().decode())
    if not out.get("ok"):
        raise RuntimeError("sendVideo failed: %s" % out)
    return out["result"]


def send_document(chat_id, path, caption="", reply_to=None):
    """Send a file as a document; multipart upload in cloud mode, local path otherwise."""
    if CLOUD:
        return send_document_multipart(chat_id, path, caption, reply_to)
    params = {
        "chat_id": chat_id,
        "document": "file://%s" % host_to_container(path),
        "caption": caption,
    }
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to}
    return api("sendDocument", params, timeout=UPLOAD_TIMEOUT)


def send_document_multipart(chat_id, path, caption, reply_to=None):
    """Upload a document with multipart/form-data (cloud Bot API)."""
    boundary = "----tgbot%x" % int(time.time() * 1000)
    fields = {"chat_id": str(chat_id), "caption": caption[:1024]}
    if reply_to:
        fields["reply_parameters"] = json.dumps({"message_id": reply_to})
    buf = []
    for k, v in fields.items():
        buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (boundary, k, v)).encode())
    fname = os.path.basename(path)
    buf.append(("--%s\r\nContent-Disposition: form-data; name=\"document\"; "
                "filename=\"%s\"\r\nContent-Type: text/x-python\r\n\r\n"
                % (boundary, fname)).encode())
    with open(path, "rb") as fh:
        buf.append(fh.read())
    buf.append(("\r\n--%s--\r\n" % boundary).encode())
    body = b"".join(buf)
    req = urllib.request.Request(
        "%s/bot%s/sendDocument" % (API_BASE, BOT_TOKEN), data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT) as resp:
        out = json.loads(resp.read().decode())
    if not out.get("ok"):
        raise RuntimeError("sendDocument failed: %s" % out)
    return out["result"]


BOT_FILES = [
    os.path.abspath(__file__),
    "/app/bot/webhook_server.py",
    "/app/bot/egress_proxy.py",
    "/app/bot/ssrf_guard.py",
    "/app/start.sh",
    "/app/start_wrap.sh",
    "/app/bot/Dockerfile",
]


def send_own_source(chat_id, reply_to=None):
    """Send every file this bot needs to run, as one zip."""
    path = os.path.abspath(__file__)
    files = [path] + [p for p in BOT_FILES[1:] if os.path.isfile(p)]
    base = os.path.splitext(os.path.basename(path))[0]
    zip_path = os.path.join(tempfile.gettempdir(), base + "_files.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, os.path.basename(p))
    log("source bundle requested: %d files, %d bytes, to chat %s"
        % (len(files), os.path.getsize(zip_path), chat_id))
    send_document(chat_id, zip_path,
                  "ملفات البوت: %s ومعاها %d ملف" % (os.path.basename(path), len(files) - 1),
                  reply_to)
    log("source bundle sent: %s (%d files) to chat %s"
        % (os.path.basename(zip_path), len(files), chat_id))
    try:
        os.remove(zip_path)
    except OSError:
        pass


def fetch_input_file(file_path):
    """Return a local path for an incoming file, downloading it in cloud mode."""
    local = container_to_host(file_path)
    if os.path.exists(local):
        return local
    if not CLOUD:
        raise RuntimeError("downloaded file not found on host: %s" % local)
    url = "%s/file/bot%s/%s" % (API_BASE, BOT_TOKEN, file_path)
    ext = os.path.splitext(file_path)[1] or ".mp4"
    dst = os.path.join(WORK_DIR, "in_%d%s" % (int(time.time() * 1000), ext))
    log("cloud download %s -> %s" % (url, dst))
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT) as resp, open(dst, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dst


def container_to_host(path):
    if path.startswith(PREFIX_CONTAINER):
        return PREFIX_HOST + path[len(PREFIX_CONTAINER):]
    return path


def host_to_container(path):
    if path.startswith(PREFIX_HOST):
        return PREFIX_CONTAINER + path[len(PREFIX_HOST):]
    return path


# ---------------- state (per-chat quality) ----------------

def load_state():
    try:
        with open(STATE_PATH, "r") as f:
            return json.load(f)
    except Exception:
        return {"offset": 0, "quality": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


# ---------------- ffprobe / ffmpeg ----------------

def probe(path):
    rc, stdout, stderr = run_detached(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration,size", "-of", "json", path], timeout=120)
    info = json.loads(stdout.decode("utf-8", "replace") or "{}").get("format", {})
    duration = float(info.get("duration") or 0)
    size = int(info.get("size") or os.path.getsize(path))
    return duration, size


def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            if unit == "B":
                return "%d B" % n
            return "%.1f %s" % (n, unit)
        n /= 1024.0


def build_ffmpeg_cmd(src, dst, preset):
    crf, max_width, abitrate = PRESETS[preset][:3]
    scale = "scale='min(%d,iw)':-2" % max_width
    return [
        "ffmpeg", "-y", "-i", src,
        "-vf", scale,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", abitrate,
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        dst,
    ]


def compress(src, dst, preset, duration, progress_cb):
    cmd = build_ffmpeg_cmd(src, dst, preset)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    last_cb = 0.0
    for line in proc.stdout:
        m = re.match(r"out_time_ms=(\d+)", line)
        if m and duration > 0:
            pct = min(99, int(int(m.group(1)) / 1e6 / duration * 100))
            now = time.time()
            if now - last_cb >= 15:
                last_cb = now
                progress_cb(pct)
    proc.wait()
    if proc.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
        raise RuntimeError("ffmpeg failed with code %s" % proc.returncode)


# ---------------- job handling ----------------

jobs = queue.Queue()


def extract_file(msg):
    """Return (file_id, file_name, approx_size) from a message, or None."""
    for key in ("video", "animation", "video_note"):
        if key in msg:
            obj = msg[key]
            return obj["file_id"], obj.get("file_name") or "video.mp4", obj.get("file_size", 0)
    doc = msg.get("document")
    if doc and str(doc.get("mime_type", "")).startswith("video/"):
        return doc["file_id"], doc.get("file_name") or "video.mp4", doc.get("file_size", 0)
    return None


def worker():
    while True:
        job = jobs.get()
        try:
            process_job(*job)
        except Exception as e:
            log("job failed: %r default_timeout=%r" % (e, socket.getdefaulttimeout()))
            import traceback; traceback.print_exc()
            try:
                send_message(job[0],
                             "حصلت مشكلة وأنا بجهّز الفيديو ده ومعرفتش أكمّله. جرّب تبعته تاني.")
            except Exception:
                pass
        finally:
            jobs.task_done()


def record_delivery(workdir, receipt):
    path = os.path.join(WORK_DIR, "delivery-receipts.jsonl")
    with open(path, "a") as f:
        f.write(json.dumps({"at": time.time(), "job": os.path.basename(workdir), "message_id": receipt.get("message_id"), "chat_id": receipt.get("chat", {}).get("id")}) + "\n")
        f.flush()
        os.fsync(f.fileno())

DISK_BUDGET = int(os.environ.get("DISK_BUDGET_MB", "15000")) * 1024 * 1024
DISK_BASE = int(os.environ.get("DISK_BASE_MB", "1400")) * 1024 * 1024

def disk_free():
    # statvfs reports the host filesystem here, not the plan quota, so measure
    # what we actually store and subtract it from the quota instead.
    try:
        used = 0
        for root, dirs, files in os.walk("/data"):
            for f in files:
                try:
                    used += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return max(0, DISK_BUDGET - DISK_BASE - used)
    except Exception:
        return None

def disk_guard(chat_id, msg_id, approx_size):
    fb = disk_free()
    if fb is None or not approx_size:
        return True
    need = int(approx_size * WORK_FACTOR) + DISK_RESERVE
    if need <= fb:
        return True
    safe = max(0, int((fb - DISK_RESERVE) / WORK_FACTOR))
    log("disk guard refused chat=%s size=%s free=%s" % (chat_id, human_size(approx_size), human_size(fb)))
    send_message(chat_id,
                 "الفيديو ده %s، ومش هينفع أستقبله: المساحة الفاضية على السيرفر %s بس، ومحتاج حوالي %s عشان أضغطه وأبعته."
                 "\nأكبر حجم آمن دلوقتي حوالي %s. ابعت فيديو أصغر من كده."
                 % (human_size(approx_size), human_size(fb), human_size(need), human_size(safe)),
                 reply_to=msg_id)
    return False

def process_job(chat_id, msg_id, file_id, file_name, approx_size, msg_date=0):
    _JOB.id = "%s/%s" % (chat_id, msg_id)
    state = load_state()
    preset = state["quality"].get(str(chat_id), DEFAULT_PRESET)

    status = send_message(chat_id, "⏳ بجهّز الفيديو للضغط...", reply_to=msg_id)
    status_id = status["message_id"]

    _gt0 = time.time()
    log("getFile start chat=%s msg=%s file_id=%s approx=%s" % (chat_id, msg_id, str(file_id)[:48], human_size(approx_size or 0)))
    try:
        fobj = api("getFile", {"file_id": file_id}, timeout=UPLOAD_TIMEOUT)
    except Exception as _e:
        log("getFile failed chat=%s msg=%s date=%s file_id=%s after=%.1fs err=%r" % (chat_id, msg_id, msg_date, str(file_id)[:48], time.time() - _gt0, _e))
        raise
    log("getFile done chat=%s msg=%s secs=%.1f" % (chat_id, msg_id, time.time() - _gt0))
    src = fetch_input_file(fobj["file_path"])

    duration, in_size = probe(src)
    log("job chat=%s in=%s (%s, %.1fs) preset=%s"
        % (chat_id, src, human_size(in_size), duration, preset))

    edit_message(chat_id, status_id,
                 "🎬 بضغط الفيديو (%s)...\nالوضع: %s"
                 % (human_size(in_size), PRESET_LABELS_AR[preset]))

    def progress(pct):
        edit_message(chat_id, status_id,
                     "🎬 بضغط الفيديو (%s)... %d%%" % (human_size(in_size), pct))

    tmpdir = tempfile.mkdtemp(dir=WORK_DIR)
    delivered = False
    try:
        dst = os.path.join(tmpdir, "compressed.mp4")
        compress(src, dst, preset, duration, progress)

        out_size = os.path.getsize(dst)
        if out_size >= in_size and preset != "low":
            # Try harder once; keep whichever is smaller.
            dst2 = os.path.join(tmpdir, "compressed_low.mp4")
            edit_message(chat_id, status_id,
                         "🎬 النتيجة مش أصغر، بجرّب ضغط أقوى...")
            try:
                compress(src, dst2, "low", duration, progress)
                if os.path.getsize(dst2) < out_size:
                    dst = dst2
                    out_size = os.path.getsize(dst2)
            except Exception as e:
                log("second pass failed: %r" % e)

        if out_size >= in_size:
            caption = ("✅ خلصت، بس الفيديو الأصلي كان مضغوط كويس أصلًا.\n"
                       "قبل: %s • بعد: %s" % (human_size(in_size), human_size(out_size)))
        else:
            saved = 100 - out_size * 100 // in_size
            caption = ("✅ اتضغط!\nقبل: %s • بعد: %s (وفّرت %d%%)"
                       % (human_size(in_size), human_size(out_size), saved))

        edit_message(chat_id, status_id, "📤 برفعّلك النتيجة...")
        receipt = send_video(chat_id, dst, caption, reply_to=msg_id)
        v = (receipt or {}).get("video") or {}
        log("telegram video: %sx%s dur=%ss thumb=%s size=%s" % (
            v.get("width"), v.get("height"), v.get("duration"),
            "yes" if (v.get("thumbnail") or v.get("thumb")) else "NO", v.get("file_size")))
        record_delivery(tmpdir, receipt)
        delivered = True
        edit_message(chat_id, status_id, caption)
        log("done chat=%s out=%s" % (chat_id, human_size(out_size)))
    finally:
        if delivered:
            shutil.rmtree(tmpdir, ignore_errors=True)
            try:
                os.remove(src)
            except OSError:
                pass
        else:
            with open(os.path.join(tmpdir, "unsent.json"), "w") as f:
                json.dump({"chat": chat_id, "message": msg_id, "source": src}, f)
            log("unsent media preserved for intervention")


HELP_TEXT = (
    "ابعتلي أي فيديو وأنا هضغطهولك وأرجعهولك بحجم أصغر.\n\n"
    "الأوامر:\n"
    "/quality low - ضغط أقوى وحجم أصغر\n"
    "/quality medium - الوضع الافتراضي\n"
    "/quality high - جودة أعلى بحجم أكبر شوية\n"
    "/quality - تشوف الوضع الحالي\n"
    "/file - ابعت ملف البوت\n\n"
    "ملحوظة: الضغط بياخد وقت حسب طول الفيديو وحجمه، وببعتلك النسبة أول بأول."
)


# ---------------- document drop (file inbox) ----------------
# Mina drops files (e.g. a ZIP) on this bot. They are saved to the app volume
# and never enter the compression pipeline: this path only calls getFile,
# copies the file to INBOX_DIR and replies. Video uploads are untouched.

INBOX_DIR = os.environ.get("INBOX_DIR", "/data/inbox")


def inbox_dir():
    try:
        os.makedirs(INBOX_DIR, exist_ok=True)
    except Exception as e:
        log("inbox mkdir failed: %r" % e)
    return INBOX_DIR


def safe_name(name, fallback):
    name = os.path.basename(str(name or "").replace("\\", "/")).strip()
    name = re.sub(r"[^\w.\-() \[\]]+", "_", name).strip()
    return (name or fallback)[:180]


def free_path(dest_dir, name):
    dest = os.path.join(dest_dir, name)
    if not os.path.exists(dest):
        return dest
    base, ext = os.path.splitext(name)
    for i in range(1, 1000):
        cand = os.path.join(dest_dir, "%s-%d%s" % (base, i, ext))
        if not os.path.exists(cand):
            return cand
    return os.path.join(dest_dir, "%s-%d%s" % (base, int(time.time()), ext))


def incoming_path(file_path):
    """Absolute on-disk path for a getFile file_path, or None."""
    cands = []
    if os.path.isabs(file_path):
        cands.append(file_path)
        cands.append(container_to_host(file_path))
    else:
        for root in (os.environ.get("DATA_DIR", ""), PREFIX_CONTAINER, PREFIX_HOST, WORK_DIR):
            if root:
                cands.append(os.path.join(root, file_path))
    for c in cands:
        try:
            if c and os.path.exists(c):
                return c
        except Exception:
            continue
    return None


def inbox_oidc_token():
    """GitHub Actions OIDC token for the inbox Worker (no shared secret stored)."""
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not url or not tok:
        return ""
    try:
        req = urllib.request.Request(url + "&audience=compress-inbox",
                                     headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return (json.loads(resp.read().decode()) or {}).get("value") or ""
    except Exception as e:
        log("oidc token failed: %r" % e)
        return ""


def inbox_put(key, text):
    """PUT one value into the inbox store (Worker /state, OIDC-authenticated)."""
    base = os.environ.get("INBOX_URL", "").strip().rstrip("/")
    tok = inbox_oidc_token()
    if not base or not tok:
        return False
    url = "%s/state?key=%s" % (base, urllib.parse.quote(key))
    req = urllib.request.Request(url, data=text.encode("utf-8"), method="PUT",
                                 headers={"x-state-key": tok,
                                          "Content-Type": "application/json",
                                          "User-Agent": "compress-bot/1.0",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status in (200, 201, 204)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            body = ""
        log("inbox_put %s -> HTTP %s %s" % (key, e.code, body))
        return False


def inbox_upload(name, path):
    """Store a dropped file in the bot's remote inbox (Cloudflare KV via Worker).

    The runner is ephemeral, so a file saved only on disk is gone when the job
    ends. The file is split into base64 chunks and stored under inb-<slug>-NN,
    with inb-<slug>-m holding the manifest. Callers prove themselves with a
    GitHub Actions OIDC token, so no shared secret is stored anywhere.
    """
    base = os.environ.get("INBOX_URL", "").strip().rstrip("/")
    if not base:
        return False
    tok = inbox_oidc_token()
    if not tok:
        log("inbox upload skipped: no oidc token")
        return False
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        slug = __import__("hashlib").md5(("%s|%d" % (name, time.time())).encode()).hexdigest()[:10]
        chunk = 200 * 1024
        parts = 0
        for i in range(0, len(data), chunk):
            blob = __import__("base64").b64encode(data[i:i + chunk]).decode("ascii")
            if not inbox_put("inb-%s-%03d" % (slug, parts), blob):
                raise RuntimeError("chunk %d rejected" % parts)
            parts += 1
        manifest = {"name": name, "size": len(data), "parts": parts, "b64": True,
                    "ts": int(time.time()), "sha": __import__("hashlib").md5(data).hexdigest()}
        if not inbox_put("inb-%s-m" % slug, json.dumps(manifest)):
            raise RuntimeError("manifest rejected")
        log("inbox upload ok name=%s size=%s parts=%d slug=%s" % (name, human_size(len(data)), parts, slug))
        return slug
    except Exception as e:
        log("inbox upload failed name=%s err=%r" % (name, e))
        return False


def handle_document_drop(chat_id, msg_id, doc):
    """Save a non-video document to INBOX_DIR and confirm to the sender."""
    fallback = "file-%s.bin" % (doc.get("file_unique_id") or int(time.time()))
    name = safe_name(doc.get("file_name"), fallback)
    try:
        try:
            fobj = api("getFile", {"file_id": doc["file_id"]}, timeout=UPLOAD_TIMEOUT)
        except Exception as _e:
            log("getFile failed (document) chat=%s msg=%s err=%r" % (chat_id, msg_id, _e))
            raise
        src = incoming_path(fobj["file_path"])
        if src is None:
            src = fetch_input_file(fobj["file_path"])
        size = os.path.getsize(src)
        if inbox_upload(name, src):
            dest = src
        else:
            dest = free_path(inbox_dir(), name)
            shutil.move(src, dest)
    except Exception as e:
        log("document drop failed name=%s chat=%s: %r" % (name, chat_id, e))
        try:
            send_message(chat_id,
                         "\u274c وصلني الملف بس مش قادر أحفظه.\nالاسم: %s\nجرّب تبعته تاني."
                         % name, reply_to=msg_id)
        except Exception:
            pass
        return
    log("document saved %s (%s) chat=%s" % (dest, human_size(size), chat_id))
    send_message(chat_id,
                 "\u2705 وصل الملف وسجلته عندي.\nالاسم: %s\nالحجم: %s"
                 % (os.path.basename(dest), human_size(size)),
                 reply_to=msg_id)


def handle_message(state, msg):
    chat_id = msg["chat"]["id"]
    msg_id = msg["message_id"]
    text = (msg.get("text") or "").strip()

    if not chat_allowed(state, chat_id):
        if not try_pair(state, chat_id, text, msg_id):
            log("ignored message from unverified chat %s" % chat_id)
        return

    if text.startswith("/start") or text.startswith("/help"):
        send_message(chat_id, "أهلًا! 👋\n" + HELP_TEXT, reply_to=msg_id)
        return

    parts0 = text.split()
    if parts0 and parts0[0].split("@")[0].lower() == "/file":
        try:
            send_own_source(chat_id, msg_id)
        except Exception as e:
            log("send source failed: %r" % e)
            send_message(chat_id, "مش قادر أبعت الملف دلوقتي.", reply_to=msg_id)
        return


    if text.startswith("/quality"):
        parts = text.split()
        key = str(chat_id)
        if len(parts) == 2 and parts[1] in PRESETS:
            state["quality"][key] = parts[1]
            save_state(state)
            send_message(chat_id, "تمام ✅ الوضع دلوقتي: " + PRESET_LABELS_AR[parts[1]],
                         reply_to=msg_id)
        else:
            cur = state["quality"].get(key, DEFAULT_PRESET)
            send_message(chat_id,
                         "الوضع الحالي: %s\n\n%s" % (PRESET_LABELS_AR[cur], HELP_TEXT),
                         reply_to=msg_id)
        return

    doc = msg.get("document")
    if doc and not str(doc.get("mime_type", "")).startswith("video/"):
        handle_document_drop(chat_id, msg_id, doc)
        return

    found = extract_file(msg)
    if found:
        file_id, file_name, approx_size = found
        if not disk_guard(chat_id, msg_id, approx_size):
            return
        if CLOUD and approx_size and approx_size > CLOUD_MAX_IN:
            send_message(chat_id,
                         "الفيديو ده أكبر من %s. النسخة دي من البوت للفيديوهات الصغيرة بس (لحد حوالي %s)."
                         % (human_size(approx_size), human_size(CLOUD_MAX_IN)),
                         reply_to=msg_id)
            return
        pos = jobs.qsize()
        note = "📥 وصلني الفيديو، هبدأ عليه حالًا."
        if pos > 0:
            note = "📥 وصلني الفيديو، مستني دوره (قدامه %d فيديو)." % pos
        send_message(chat_id, note, reply_to=msg_id)
        jobs.put((chat_id, msg_id, file_id, file_name, approx_size, msg.get("date") or 0))
        return

    if text:
        send_message(chat_id, "ابعتلي فيديو وأنا أضغطهولك. اكتب /help للمساعدة.",
                     reply_to=msg_id)


def main():
    log("bot starting, api=%s work=%s" % (API_BASE, WORK_DIR))
    me = api("getMe")
    log("logged in as @%s" % me.get("username"))

    threading.Thread(target=worker, daemon=True).start()

    state = load_state()
    while True:
        try:
            updates = api("getUpdates", {
                "offset": state["offset"],
                "timeout": 30,
                "allowed_updates": ["message"],
            }, timeout=45)
            for upd in updates:
                state["offset"] = upd["update_id"] + 1
                msg = upd.get("message")
                if msg:
                    _age = int(time.time() - (msg.get("date") or time.time()))
                    if _age > 600:
                        log("skip stale update_id=%s age=%ds" % (upd.get("update_id"), _age))
                        try:
                            send_message(msg["chat"]["id"],
                                         "الرسالة دي وصلتني متأخرة جدًا، مش هينفع أشتغل عليها. ابعت تاني من فضلك.",
                                         reply_to=msg.get("message_id"))
                        except Exception:
                            pass
                    else:
                        try:
                            handle_message(state, msg)
                        except Exception as e:
                            log("handle_message failed: %r" % e)
            save_state(state)
        except Exception as e:
            log("poll error: %r" % e)
            time.sleep(5)


if __name__ == "__main__":
    main()
