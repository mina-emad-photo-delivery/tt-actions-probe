#!/usr/bin/env python3
"""Send the reel videos the Instagram archiver Worker could not fetch itself.

The Worker detects a reel but Instagram will not hand a Cloudflare IP the video
URL, so it puts the shortcode on a queue (KV prefix rq:) instead of sending the
cover as a still. This runner downloads the video and posts it, then clears the
queue entry.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import requests

BASE = os.environ.get("IG_BASE", "https://ig-archiver.hollogollo9090-635.workers.dev").rstrip("/")
KEY = os.environ.get("IG_RUN_KEY", "")      # the archiver Worker run key
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")  # the bot that posts
CHATS = os.environ.get("CHATS", "5944470754 1030104024").split()
DRY = os.environ.get("DRY", "no").lower().startswith("y")
TG = "http://127.0.0.1:8081/bot" + TOKEN
TMP = "/tmp/reels"


def summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except OSError:
        pass


def api(method, path, body=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    url = BASE + path + ("&" if "?" in path else "?") + "k=" + KEY
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-key", KEY)
    req.add_header("user-agent", "ig-reel-runner/1.0 (github actions)")
    if data is not None:
        req.add_header("content-type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def queue():
    return api("GET", "/reelq").get("q") or []


def ack(sc, status, note=""):
    return api("POST", "/reelq", {"sc": sc, "status": status, "note": str(note)[:200]})


def download(sc, dest):
    url = "https://www.instagram.com/reel/%s/" % sc
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "-f", "bv*+ba/b",
           "--merge-output-format", "mp4", "-o", dest, url]
    last = ""
    for attempt in (1, 2):
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if p.returncode == 0 and os.path.exists(dest) and os.path.getsize(dest) > 20000:
            return dest, ""
        lines = (p.stderr or p.stdout or "").strip().splitlines()
        last = lines[-1] if lines else "yt-dlp failed"
        time.sleep(5)
    return None, last


def probe(path):
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=size,duration", "-of", "json", path],
        capture_output=True, text=True, timeout=180)
    try:
        j = json.loads(p.stdout or "{}")
        st = (j.get("streams") or [{}])[0]
        fm = j.get("format") or {}
        return {"w": st.get("width"), "h": st.get("height"),
                "bytes": int(fm.get("size") or os.path.getsize(path)),
                "dur": fm.get("duration")}
    except Exception:
        return {"bytes": os.path.getsize(path)}


def send_video(path, caption, cover):
    out = []
    for chat in CHATS:
        data = {"chat_id": chat, "caption": (caption or "")[:1024], "supports_streaming": "true"}
        if cover:
            data["thumbnail"] = cover
        with open(path, "rb") as fh:
            r = requests.post(TG + "/sendVideo", data=data,
                              files={"video": ("reel.mp4", fh, "video/mp4")}, timeout=900)
        try:
            j = r.json()
        except Exception:
            raise RuntimeError("sendVideo http %s" % r.status_code)
        if not j.get("ok"):
            raise RuntimeError(j.get("description") or "sendVideo failed")
        out.append({"chat": chat, "id": j["result"]["message_id"]})
    return out


def main():
    summary("- key present: %s, token present: %s" % (bool(KEY), bool(TOKEN)))
    if not KEY or not TOKEN:
        print("missing IG_RUN_KEY or TELEGRAM_TOKEN, nothing to do")
        summary("- stopping: missing IG_RUN_KEY or TELEGRAM_TOKEN")
        return 0
    try:
        items = queue()
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("queue not authorised yet (403), nothing to do")
            return 0
        raise
    print("queue: %d" % len(items))
    summary("- queue: %d" % len(items))
    if DRY:
        for it in items:
            print("dry", it.get("sc"), it.get("acct"), it.get("tries"))
        return 0
    os.makedirs(TMP, exist_ok=True)
    for it in items:
        sc = it.get("sc")
        if not sc:
            continue
        dest = os.path.join(TMP, sc + ".mp4")
        path, err = download(sc, dest)
        if not path:
            print(sc, "download failed:", err)
            summary("- %s download failed: %s" % (sc, err))
            ack(sc, "fail", "download: " + err)
            continue
        info = probe(path)
        print(sc, "downloaded", json.dumps(info))
        summary("- %s downloaded: %s bytes, %sx%s, %ss" % (sc, info.get("bytes"), info.get("w"), info.get("h"), info.get("dur")))
        try:
            ids = send_video(path, it.get("cap") or "", it.get("cover") or "")
        except Exception as e:
            print(sc, "send failed:", e)
            summary("- %s send failed: %s" % (sc, e))
            ack(sc, "fail", "send: " + str(e))
            continue
        print(sc, "sent", json.dumps(ids))
        summary("- %s sent: %s" % (sc, json.dumps(ids)))
        for i in range(4):
            try:
                ack(sc, "ok")
                break
            except Exception as e:
                print("ack retry", i, e)
                time.sleep(3)
        try:
            os.remove(path)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
