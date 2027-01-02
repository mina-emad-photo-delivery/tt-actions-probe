#!/usr/bin/env python3
"""Offline self-test for compress_bot.py: no Telegram calls leave the runner.

Part 1 mocks api() and drives handle_message with synthetic updates, so every
command path is checked against the bot's own strings.
Part 2 generates a large test video, then compresses it with the bot's own
compress() and preset, and prints size/time/disk numbers.
"""
import json
import os
import subprocess
import sys
import time

os.environ.setdefault("BOT_TOKEN", "123456:selftest-token")
os.environ.setdefault("WORK_DIR", "/tmp/selftest/work")
os.makedirs(os.environ["WORK_DIR"], exist_ok=True)
os.environ.setdefault("BOT_STATE", "/tmp/selftest/state.json")
os.environ.setdefault("ALLOWED_CHAT_IDS", "5944470754,1030104024")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import compress_bot as cb  # noqa: E402

CALLS = []


def fake_api(method, params=None, timeout=60):
    CALLS.append((method, params))
    if method == "getMe":
        return {"username": "MinaTech998_bot", "id": 8781170456}
    if method == "sendMessage":
        return {"message_id": 1000 + len(CALLS), "chat": {"id": params["chat_id"]}}
    if method == "editMessageText":
        return True
    if method == "getFile":
        return {"file_path": "documents/file_1.mp4", "file_size": 1650000000}
    return {"ok": True}


cb.api = fake_api
cb.save_state = lambda state: None

CHAT = 5944470754
results = []


def run(label, msg, chat=CHAT):
    CALLS.clear()
    state = {"offset": 0, "quality": {}}
    msg = dict(msg)
    msg.setdefault("chat", {"id": chat})
    msg.setdefault("message_id", 10)
    msg.setdefault("date", int(time.time()))
    cb.handle_message(state, msg)
    texts = [p.get("text") for m, p in CALLS if m == "sendMessage" and p]
    results.append({"case": label, "calls": [m for m, _ in CALLS], "texts": texts})
    return texts


run("start", {"text": "/start"})
run("help", {"text": "/help"})
run("quality-none", {"text": "/quality"})
run("quality-low", {"text": "/quality low"})
run("quality-bad", {"text": "/quality ultra"})
run("file", {"text": "/file"})
run("plain-text", {"text": "hello"})
run("video", {"video": {"file_id": "FID1", "file_name": "a.mp4", "file_size": 1600000000}})
run("document-video", {"document": {"file_id": "FID2", "file_name": "b.mkv",
                                    "mime_type": "video/x-matroska", "file_size": 2000000000}})
run("not-allowed", {"text": "/start"}, chat=999)
run("start-with-pairing-code", {"text": "/start 123456"})

print("=== CASE RESULTS ===")
print(json.dumps(results, ensure_ascii=False, indent=1))

# ---- part 2: real ffmpeg capacity test -------------------------------------
if os.environ.get("BIGTEST") == "yes":
    src = "/tmp/selftest/big.mp4"
    dur_s = int(os.environ.get("BIGTEST_SECONDS", "1200"))
    t0 = time.time()
    gen = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
           "-t", str(dur_s), "-c:v", "libx264", "-preset", "ultrafast",
           "-b:v", "11M", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
           "-shortest", src]
    subprocess.run(gen, check=True)
    gen_s = time.time() - t0
    in_size = os.path.getsize(src)
    print("GENERATED %s bytes=%.2f GB in %.0fs" % (src, in_size / 1e9, gen_s))
    dst = "/tmp/selftest/out.mp4"
    d, sz = cb.probe(src)
    t0 = time.time()
    marks = []
    cb.compress(src, dst, "medium", d, lambda pct: marks.append(pct))
    comp_s = time.time() - t0
    out_size = os.path.getsize(dst)
    print("COMPRESSED dur=%ss in=%.2f GB out=%.2f GB ratio=%.0f%% time=%.0fs"
          % (d, in_size / 1e9, out_size / 1e9, out_size * 100.0 / in_size, comp_s))
    print("progress_calls=%d first=%s last=%s" % (len(marks), marks[:1], marks[-1:]))
    print("DISK", subprocess.run(["df", "-h", "/"], capture_output=True, text=True).stdout.strip().splitlines()[-1])
