"""TikTok archiver on GitHub Actions.

Same job the tt-archiver Worker does - watch the accounts, send each new video to
both Telegram chats - but the file comes from tikdownloader.io, so it is the
creator's original rather than TikTok's web rendition. The Worker cannot reach
that site: Cloudflare's egress has no browser TLS fingerprint and the site answers
403 "Just a moment...". curl_cffi can, and GitHub runners are not Cloudflare.

Account list: read from the Worker's /status so his /add and /remove stay the
single source of truth. Seen ids: kept in the recorder's KV store through /state.
Nothing is sent unless the store key arch_live.json exists (armed) - a scheduled
run on a fresh store can never dump a backlog into his chats.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse

from curl_cffi import requests as cr

import state

WORKER = os.environ.get('ARCH_WORKER', 'https://tt-archiver.hollogollo9090-635.workers.dev')
RUN_KEY = os.environ.get('ARCH_RUN_KEY', '')
CHATS = (os.environ.get('ARCH_CHATS') or '5944470754 1030104024').split()
SEEN_KEY = 'arch_seen.json'
LIVE_KEY = 'arch_live.json'
MAX_BYTES = 1900000000
CAPTION_FALLBACK = '⚠️ الموقع رفض، فنزّلته من تيك توك مباشرة، ممكن الجودة تطلع أقل من الأصل.'
UA = 'safari17_0'


def log(*a):
    print(*a, flush=True)


def summary(text):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(text + '\n')
    except OSError:
        pass


def accounts_from_worker():
    r = cr.get('%s/status?k=%s' % (WORKER, urllib.parse.quote(RUN_KEY)), impersonate=UA, timeout=40)
    j = r.json()
    return list(j.get('accounts') or [])


def discover(acct):
    r = cr.get('https://www.tiktok.com/embed/@%s' % acct, impersonate=UA, timeout=30)
    if r.status_code in (429, 403):
        time.sleep(3)
        r = cr.get('https://www.tiktok.com/embed/@%s' % acct, impersonate='chrome131', timeout=30)
    ids = []
    if r.status_code == 200:
        h = r.text
        for m in re.finditer(r'/video/(\d{15,25})', h):
            if m.group(1) not in ids:
                ids.append(m.group(1))
        for m in re.finditer(r'"itemId":"(\d{15,25})"', h):
            if m.group(1) not in ids:
                ids.append(m.group(1))
    return ids, r.headers.get('set-cookie') or '', r.status_code


def detail(acct, vid, cookie):
    """desc + nickname + duration, read the same way the Worker reads them."""
    out = {'desc': '', 'nick': '', 'duration': 0, 'images': []}
    try:
        r = cr.get('https://www.tiktok.com/@%s/video/%s' % (acct, vid), impersonate=UA,
                   timeout=30, headers={'cookie': cookie} if cookie else None)
        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            return out
        d = json.loads(m.group(1))

        def find(o):
            if isinstance(o, dict):
                if 'itemStruct' in o:
                    return o['itemStruct']
                for v in o.values():
                    got = find(v)
                    if got:
                        return got
            elif isinstance(o, list):
                for v in o:
                    got = find(v)
                    if got:
                        return got
            return None

        item = find(d) or {}
        out['desc'] = (item.get('desc') or '').strip()
        out['nick'] = ((item.get('author') or {}).get('nickname') or '').strip()
        out['duration'] = (item.get('video') or {}).get('duration') or 0
        for im in ((item.get('imagePost') or {}).get('images') or [])[:10]:
            urls = ((im.get('imageURL') or {}).get('urlList') or [])
            if urls:
                out['images'].append(urls[0])
    except Exception as e:
        log('detail failed for %s/%s: %s' % (acct, vid, e))
    return out


def original(acct, vid, path):
    """The creator's original via tikdownloader.io. Returns True on success."""
    page = 'https://www.tiktok.com/@%s/video/%s' % (acct, vid)
    r = cr.post('https://tikdownloader.io/api/ajaxSearch',
                data={'q': page, 'lang': 'en'},
                headers={'Origin': 'https://tikdownloader.io', 'Referer': 'https://tikdownloader.io/en',
                         'X-Requested-With': 'XMLHttpRequest'},
                impersonate=UA, timeout=60)
    data = (r.json() or {}).get('data') or ''
    link = None
    for mm in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', data, re.S):
        if 'HD' in re.sub(r'<[^>]+>', '', mm.group(2)):
            link = mm.group(1).replace('&amp;', '&')
            break
    if not link:
        return False
    d = cr.get(link, impersonate=UA, timeout=600, allow_redirects=True)
    if d.status_code != 200 or len(d.content) < 20480:
        return False
    if len(d.content) > MAX_BYTES:
        log('original too big (%d bytes), skipping' % len(d.content))
        return False
    open(path, 'wb').write(d.content)
    return True


def ytdlp(url, path):
    cmd = ['yt-dlp', '-f', 'bv*+ba/b', '--merge-output-format', 'mp4', '--no-part',
           '--retries', '5', '--fragment-retries', '5', '-o', path, url]
    return subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0 and os.path.exists(path)


def probe(path):
    try:
        out = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                       '-show_entries', 'stream=width,height',
                                       '-show_entries', 'format=duration', '-of', 'json', path])
        j = json.loads(out)
        st = (j.get('streams') or [{}])[0]
        dur = float((j.get('format') or {}).get('duration') or 0)
        return int(st.get('width') or 0), int(st.get('height') or 0), int(round(dur))
    except Exception:
        return 0, 0, 0


def send(token, path, caption, w, h, dur):
    thumb = path + '.jpg'
    subprocess.call(['ffmpeg', '-y', '-loglevel', 'error', '-ss', '1', '-i', path,
                     '-frames:v', '1', '-vf', 'scale=320:-2', thumb])
    results = []
    for c in CHATS:
        args = ['curl', '-s', '-F', 'video=@%s' % path, '-F', 'supports_streaming=true',
                '-F', 'width=%d' % w, '-F', 'height=%d' % h, '-F', 'duration=%d' % dur,
                '--form-string', 'caption=%s' % caption]
        if os.path.exists(thumb):
            args += ['-F', 'thumbnail=@%s' % thumb]
        args.append('http://localhost:8081/bot%s/sendVideo?chat_id=%s' % (token, c))
        out = subprocess.check_output(args).decode('utf-8', 'ignore')
        try:
            j = json.loads(out)
        except Exception:
            j = {'ok': False, 'raw': out[:200]}
        results.append({'chat': c, 'ok': j.get('ok'), 'id': (j.get('result') or {}).get('message_id'),
                        'size': (j.get('result') or {}).get('video', {}).get('file_size')})
    return results


def send_photos(token, paths, caption):
    """A TikTok photo post: one image or a media group, same caption shape as a video."""
    results = []
    for c in CHATS:
        if len(paths) == 1:
            args = ['curl', '-s', '-F', 'photo=@%s' % paths[0], '--form-string', 'caption=%s' % caption,
                    'http://localhost:8081/bot%s/sendPhoto?chat_id=%s' % (token, c)]
        else:
            media = [{'type': 'photo', 'media': 'attach://p%d' % i} for i in range(len(paths))]
            media[0]['caption'] = caption
            args = ['curl', '-s', '--form-string', 'media=%s' % json.dumps(media)]
            for i, p in enumerate(paths):
                args += ['-F', 'p%d=@%s' % (i, p)]
            args.append('http://localhost:8081/bot%s/sendMediaGroup?chat_id=%s' % (token, c))
        out = subprocess.check_output(args).decode('utf-8', 'ignore')
        try:
            j = json.loads(out)
        except Exception:
            j = {'ok': False, 'raw': out[:200]}
        res = j.get('result')
        ids = [m.get('message_id') for m in res] if isinstance(res, list) else [(res or {}).get('message_id')]
        results.append({'chat': c, 'ok': j.get('ok'), 'ids': ids})
    return results


PENDING = 'arch_pending.json'


def _acct_hash(acct):
    return hashlib.md5(acct.encode()).hexdigest()[:8]


def load_pending():
    try:
        with open(PENDING, 'r', encoding='utf-8') as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_pending(d):
    try:
        with open(PENDING, 'w', encoding='utf-8') as fh:
            json.dump(d, fh, indent=1)
        return True
    except Exception as e:
        log('pending save failed: %s' % e)
        return False


def merge_pending(st):
    """Anything the last run sent but could not record into KV goes back into seen."""
    pend = load_pending()
    if not pend:
        return False
    changed = False
    for acct in list(st['seen'].keys()):
        ids = pend.get(_acct_hash(acct)) or []
        if not ids:
            continue
        cur = st['seen'].get(acct) or []
        new = [i for i in ids if i not in cur]
        if new:
            st['seen'][acct] = (cur + new)[-120:]
            changed = True
            log('merged %d pending ids for %s' % (len(new), _acct_hash(acct)))
    return changed


def remember_pending(acct, vid):
    pend = load_pending()
    lst = pend.get(_acct_hash(acct)) or []
    if vid not in lst:
        lst.append(vid)
    pend[_acct_hash(acct)] = lst[-120:]
    return save_pending(pend)


def put_seen(st, tries=3, wait=4):
    """state.put, retried; returns True only when KV actually took it."""
    for i in range(tries):
        if state.put(SEEN_KEY, st):
            return True
        if i < tries - 1:
            time.sleep(wait)
    return False


def main():
    dry = (os.environ.get('ARCH_DRY') or 'no').lower() == 'yes'
    seed_in = (os.environ.get('ARCH_SEED') or 'no').lower()
    seed = seed_in == 'yes'
    arm = seed_in in ('yes', 'arm')
    only = (os.environ.get('ARCH_ONLY') or '').strip().lower().replace('@', '')
    token = os.environ.get('TELEGRAM_TOKEN') or ''

    if token:
        try:
            me = cr.get('https://api.telegram.org/bot%s/getMe' % token, timeout=20).json()
            log('bot: @%s' % ((me.get('result') or {}).get('username') or 'unknown'))
        except Exception as e:
            log('getMe failed: %s' % e)

    st = state.get(SEEN_KEY) or {}
    st.setdefault('seen', {})
    st.setdefault('seeded', {})
    if merge_pending(st):
        log('merged ids from a previous run whose state write failed')
        if put_seen(st, tries=1):
            save_pending({})
    live = bool(state.get(LIVE_KEY))

    accounts = accounts_from_worker()
    log('worker accounts: %d' % len(accounts))
    if only:
        accounts = [only]

    armed = live or seed
    log('dry=%s seed=%s armed=%s token=%s accounts=%d' % (dry, seed, armed, 'yes' if token else 'no', len(accounts)))

    plan = []
    for acct in accounts:
        ids, cookie, code = discover(acct)
        if not ids:
            log('%-24s no ids (http %s)' % (acct, code))
            continue
        seen = set(st['seen'].get(acct) or [])
        if seed or not st['seeded'].get(acct):
            st['seen'][acct] = ids[-120:]
            st['seeded'][acct] = 1
            log('%-24s seeded with %d ids, nothing sent' % (acct, len(ids)))
            continue
        fresh = [i for i in ids if i not in seen]
        log('%-24s %d ids, %d new' % (acct, len(ids), len(fresh)))
        for vid in reversed(fresh):
            plan.append((acct, vid, cookie))

    log('to send: %d' % len(plan))
    if arm and not dry:
        import datetime
        state.put(LIVE_KEY, {'live': True, 'at': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')})
        log('armed: arch_live.json written, scheduled runs will now send')
    if dry or not armed or not token:
        for acct, vid, _ in plan:
            log('would send %s/%s' % (acct, vid))
        log('not sending (dry=%s armed=%s token=%s)' % (dry, armed, 'yes' if token else 'no'))
        state.put(SEEN_KEY, st)
        return 0

    sent = 0
    for acct, vid, cookie in plan:
        info = detail(acct, vid, cookie)
        cap = '@%s%s\n%s' % (acct, (' · ' + info['nick']) if info['nick'] else '', info['desc'])
        if info.get('images'):
            with tempfile.TemporaryDirectory() as td:
                paths = []
                for i, u in enumerate(info['images']):
                    p = os.path.join(td, 'p%d.jpg' % i)
                    try:
                        r = cr.get(u, impersonate=UA, timeout=90, headers={'referer': 'https://www.tiktok.com/'})
                        if r.status_code == 200 and len(r.content) > 5000:
                            open(p, 'wb').write(r.content)
                            paths.append(p)
                        else:
                            log('photo %d http %s size %d' % (i, r.status_code, len(r.content)))
                    except Exception as e:
                        log('photo %d failed for %s/%s: %s' % (i, acct, vid, e))
                if not paths:
                    log('SKIP %s/%s: photo post, no images fetched' % (acct, vid))
                    continue
                total = sum(os.path.getsize(p) for p in paths)
                log('sending photo post %s/%s %d images %d bytes' % (acct, vid, len(paths), total))
                res = send_photos(token, paths, cap[:1024])
                log('result %s' % json.dumps(res))
                summary('- photo post %s/%s: %d images, %d bytes, %s' % (acct, vid, len(paths), total, json.dumps(res)))
                if all(r['ok'] for r in res):
                    sent += 1
                    st['seen'].setdefault(acct, []).append(vid)
                    st['seen'][acct] = st['seen'][acct][-120:]
                    if not put_seen(st):
                        log('STATE WRITE FAILED after sending %s/%s - recording it for the next run' % (acct, vid))
                        remember_pending(acct, vid)
                        summary('- %s/%s sent but NOT recorded in KV; queued for the next run' % (acct, vid))
            continue
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'v.mp4')
            fell_back = False
            try:
                ok = original(acct, vid, path)
            except Exception as e:
                log('site failed for %s/%s: %s' % (acct, vid, e))
                ok = False
            if not ok:
                fell_back = True
                ok = ytdlp('https://www.tiktok.com/@%s/video/%s' % (acct, vid), path)
            if not ok:
                log('SKIP %s/%s: no file' % (acct, vid))
                continue
            if fell_back:
                cap = (cap + '\n\n' + CAPTION_FALLBACK)[:1024]
            w, h, dur = probe(path)
            size = os.path.getsize(path)
            log('sending %s/%s %d bytes %dx%d %ds fallback=%s' % (acct, vid, size, w, h, dur, fell_back))
            res = send(token, path, cap[:1024], w, h, dur)
            log('result %s' % json.dumps(res))
            summary('- video %s/%s: %d bytes %dx%d, %s' % (acct, vid, size, w, h, json.dumps(res)))
            if all(r['ok'] for r in res):
                sent += 1
                st['seen'].setdefault(acct, []).append(vid)
                st['seen'][acct] = st['seen'][acct][-120:]
                if not put_seen(st):
                    log('STATE WRITE FAILED after sending %s/%s - recording it for the next run' % (acct, vid))
                    remember_pending(acct, vid)
                    summary('- %s/%s sent but NOT recorded in KV; queued for the next run' % (acct, vid))
    log('sent %d' % sent)
    if load_pending():
        if put_seen(st):
            save_pending({})
            log('state written at the end of the run, pending list cleared')
        else:
            log('state still failing at the end of the run, pending list kept for the next run')
    return 0


if __name__ == '__main__':
    sys.exit(main())
