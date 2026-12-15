#!/usr/bin/env python3
"""javdb -> Torznab bridge. Web scrape route, no login required (over18 cookie + browser UA).
Stdlib only. Env: JAVDB_BASE, PORT (9797), APIKEY/TORZNAB_API_KEY (optional),
JAVDB_COOKIE (optional logged-in cookie; or cookie.txt in DATA_DIR, legacy compat),
DATA_DIR (/data), HTTPS_PROXY/HTTP_PROXY honoured by urllib.
PUSHOVER_USER/PUSHOVER_TOKEN[/PUSHOVER_DEVICE]: fault alerts (optional).
Cache: ids.json (code->vid, legacy format reused), results.json (hit 7d / miss 24h).
Health: 3 consecutive upstream search/detail failures (302 loop, login
redirect, network) => account-anomaly state: one Pushover alert, upstream
lookups paused with exponential backoff (30m -> 6h cap, cached hits still
served), probe after backoff, Pushover again on recovery. Repeat alerts
while down are throttled to one per 6h."""
import html, json, os, re, threading, time, urllib.parse, urllib.request, http.cookiejar
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

BASE = os.environ.get("JAVDB_BASE", "https://javdb.com").rstrip("/")
PORT = int(os.environ.get("PORT", "9797"))
APIKEY = os.environ.get("TORZNAB_API_KEY") or os.environ.get("APIKEY", "")
DATA = os.environ.get("DATA_DIR", "/data")
HIT_TTL = int(os.environ.get("HIT_TTL", str(7 * 86400)))
MISS_TTL = int(os.environ.get("MISS_TTL", "86400"))
MAX_PAGES = int(os.environ.get("MAX_CODE_PAGES", "20"))
SEEDERS = int(os.environ.get("SEEDERS", "5"))
SIZE_FALLBACK = int(os.environ.get("SIZE_FALLBACK", str(6 * 1024 ** 3)))
MIN_INTERVAL = float(os.environ.get("MIN_INTERVAL", "1.2"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

os.makedirs(DATA, exist_ok=True)
IDS_FILE = os.path.join(DATA, "ids.json")
RESULTS_FILE = os.path.join(DATA, "results.json")
COOKIE_FILE = os.path.join(DATA, "cookie.txt")
lock = threading.Lock()
net_lock = threading.Lock()
last_req = [0.0]
SEARCH_OFF = [0.0, 0.0]

FAIL_THRESHOLD = int(os.environ.get("FAIL_THRESHOLD", "3"))
BACKOFF_BASE = int(os.environ.get("BACKOFF_BASE_S", "1800"))
BACKOFF_MAX = int(os.environ.get("BACKOFF_MAX_S", str(6 * 3600)))
ALERT_REPEAT = int(os.environ.get("ALERT_REPEAT_S", str(6 * 3600)))
HEALTH_FILE = os.path.join(DATA, "health.json")
health_lock = threading.Lock()
HEALTH = {"streak": 0, "down": False, "since": 0.0, "last_alert": 0.0,
          "backoff_until": 0.0, "backoff_s": BACKOFF_BASE, "last_error": ""}


def _load(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


IDS = _load(IDS_FILE, {})
RESULTS = _load(RESULTS_FILE, {})  # code -> {ts, vid, magnets:[...]} ; magnets empty = miss
cj = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
opener.addheaders = [("User-Agent", UA), ("Accept-Language", "zh-TW,zh;q=0.9"), ("Accept", "text/html")]
cj.set_cookie(http.cookiejar.Cookie(0, "over18", "1", None, False, BASE.split("//")[1], False, False, "/", True,
                                     False, None, False, None, None, {}))


def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _health_load():
    saved = _load(HEALTH_FILE, {})
    if isinstance(saved, dict):
        HEALTH.update({k: saved[k] for k in HEALTH if k in saved})


def _health_save():
    try:
        _save(HEALTH_FILE, HEALTH)
    except Exception as e:
        log("health save failed", e)


def pushover(title, message):
    user = os.environ.get("PUSHOVER_USER", "").strip()
    token = os.environ.get("PUSHOVER_TOKEN", "").strip()
    if not user or not token:
        log("pushover not configured, alert skipped:", title)
        return False
    fields = {"token": token, "user": user, "title": title, "message": message}
    device = os.environ.get("PUSHOVER_DEVICE", "").strip()
    if device:
        fields["device"] = device

    def send():
        try:
            req = urllib.request.Request(
                "https://api.pushover.net/1/messages.json",
                data=urllib.parse.urlencode(fields).encode(),
                headers={"User-Agent": UA})
            with urllib.request.build_opener(
                    urllib.request.ProxyHandler()).open(req, timeout=20) as r:
                log("pushover sent", title, r.status)
        except Exception as e:  # never log fields: they carry credentials
            log("pushover send failed", title, type(e).__name__)

    threading.Thread(target=send, daemon=True).start()
    return True


def record_success():
    with health_lock:
        was_down = HEALTH["down"]
        HEALTH.update(streak=0, down=False, backoff_until=0.0,
                      backoff_s=BACKOFF_BASE, last_error="")
        _health_save()
    if was_down:
        log("upstream recovered")
        pushover("javdb 索引器已恢复",
                 "上游搜索恢复正常，退避停查已解除。")


def record_failure(err):
    now = time.time()
    alert = None
    with health_lock:
        HEALTH["streak"] += 1
        HEALTH["last_error"] = f"{type(err).__name__}: {err}"[:200]
        if not HEALTH["down"] and HEALTH["streak"] >= FAIL_THRESHOLD:
            HEALTH.update(down=True, since=now, backoff_s=BACKOFF_BASE,
                          backoff_until=now + BACKOFF_BASE, last_alert=now)
            alert = (f"连续 {HEALTH['streak']} 次上游搜索失败"
                     f"（{HEALTH['last_error']}），疑似 JavDB 账号临时停用"
                     f"或 cookie 失效。已退避停查 {BACKOFF_BASE // 60} 分钟，"
                     "恢复后自动通知；无需换 cookie，先等账号恢复。")
        elif HEALTH["down"]:
            HEALTH["backoff_s"] = min(HEALTH["backoff_s"] * 2, BACKOFF_MAX)
            HEALTH["backoff_until"] = now + HEALTH["backoff_s"]
            if now - HEALTH["last_alert"] >= ALERT_REPEAT:
                HEALTH["last_alert"] = now
                alert = (f"上游仍异常（{HEALTH['last_error']}），"
                         f"退避延长至 {HEALTH['backoff_s'] // 60} 分钟。")
        _health_save()
        down, until = HEALTH["down"], HEALTH["backoff_until"]
    if alert:
        log("upstream fault:", alert)
        pushover("javdb 索引器故障", alert)
    return down, until


class UpstreamDown(Exception):
    """Upstream fault state: handler answers 503 so Prowlarr marks the
    indexer unavailable and its Pushover health alert fires (all four
    indexers share that channel; direct Pushover here is optional)."""


def upstream_paused():
    with health_lock:
        return HEALTH["down"] and time.time() < HEALTH["backoff_until"]


_health_load()


def save_ids():
    with lock:
        _save(IDS_FILE, IDS)


def save_results():
    with lock:
        _save(RESULTS_FILE, RESULTS)


def user_cookie():
    v = os.environ.get("JAVDB_COOKIE", "").strip()
    if not v:
        try:
            v = open(COOKIE_FILE, encoding="utf-8").read().strip()
        except Exception:
            v = ""
    return v[7:].strip() if v.lower().startswith("cookie:") else v


def fetch(path):
    with net_lock:
        wait = MIN_INTERVAL - (time.time() - last_req[0])
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(BASE + path)
            ck = user_cookie()
            if ck:
                req.add_header("Cookie", "over18=1; " + ck)
            r = opener.open(req, timeout=25)
            body, final = r.read().decode("utf-8", "replace"), r.geturl()
        finally:
            last_req[0] = time.time()
    if "/login" in final or "/sign_in" in final:
        raise PermissionError(("cookie expired? " if user_cookie() else "") + "redirected to login: " + path)
    return body


def norm(code):
    code = code.upper().replace("_", "-")
    m = re.fullmatch(r"(\d{0,3}[A-Z]{2,10})-?(\d+)([A-Z]?)", code)
    return f"{m.group(1)}-{m.group(2)}{m.group(3)}" if m else code


ITEM_RE = re.compile(r'<a href="/v/([A-Za-z0-9]+)"[^>]*class="box".*?<div class="video-title"><strong>([^<]+)</strong>', re.S)


def scan_list(page_html):
    return {norm(html.unescape(c.strip())): vid for vid, c in ITEM_RE.findall(page_html)}


def find_id(code):
    """Returns (vid_or_None, conclusive).

    conclusive=False means the lookup failed (e.g. expired cookie -> 302
    loop) rather than proving the code does not exist; callers must not
    cache that as a 24h miss (2026-12-15: account suspension + stale
    cookie hid new codes for a day)."""
    if code in IDS:
        return IDS[code], True
    hits, searched, failed = {}, False, False
    if time.time() > SEARCH_OFF[0] or (user_cookie() and time.time() - SEARCH_OFF[1] > 300):
        try:
            hits = scan_list(fetch("/search?q=" + urllib.parse.quote(code) + "&f=all"))
            searched = bool(hits)
            record_success()
        except Exception as e:
            log("search failed, using code listing for 30 min:", e)
            record_failure(e)
            SEARCH_OFF[0] = time.time() + 1800
            SEARCH_OFF[1] = time.time()
            failed = True
    else:
        failed = True  # search suppressed after a recent failure: not proof of absence
    with lock:
        IDS.update(hits)
    if code in hits:
        save_ids()
        return hits[code], True
    if searched:
        save_ids()
        return None, True
    prefix = code.split("-")[0]
    num = int(re.sub(r"\D", "", code.split("-")[1]) or 0)
    pages = {}
    pages_failed = [False]

    def page(n):
        if n not in pages:
            try:
                h = scan_list(fetch(f"/video_codes/{urllib.parse.quote(prefix)}?f=download&page={n}"))
            except Exception as e:
                log("video_codes failed", prefix, n, e)
                h = {}
                pages_failed[0] = True
            with lock:
                IDS.update(h)
            nums = sorted(int(re.sub(r"\D", "", c.split("-")[1]) or 0) for c in h if c.startswith(prefix + "-"))
            pages[n] = (nums[0], nums[len(nums) // 2], nums[-1]) if nums else None
        return pages[n]

    lo, hi, n = 1, None, 1
    while len(pages) < MAX_PAGES and code not in IDS:
        r = page(n)
        if r is None or r[1] < num:
            hi = n
            break
        lo, n = n, n * 2
    while hi and hi - lo > 1 and len(pages) < MAX_PAGES and code not in IDS:
        mid = (lo + hi) // 2
        r = page(mid)
        if r is None or r[1] < num:
            hi = mid
        else:
            lo = mid
    for n in (lo, hi, lo - 1, (hi or lo) + 1, lo - 2, (hi or lo) + 2):
        if code in IDS or not n or n < 1 or len(pages) >= MAX_PAGES:
            break
        page(n)
    save_ids()
    vid = IDS.get(code)
    return vid, bool(vid) or not (failed or pages_failed[0])


def _ed2k_size(link):
    m = re.match(r"ed2k://\|file\|[^|]*\|(\d+)\|", link or "")
    return int(m.group(1)) if m else 0


def parse_magnets(page_html, code):
    start = page_html.find('id="magnets-content"')
    seg = page_html[start:] if start >= 0 else ""
    out = []
    for block in re.split(r'(?=<div class="item[ "])', seg)[1:]:
        mm = re.search(r'href="((?:magnet:|ed2k://)[^"]+)"', block)
        if not mm:
            continue
        magnet = html.unescape(mm.group(1))
        link_type = "ed2k" if magnet.startswith("ed2k://") else "magnet"
        name = re.search(r'<span class="name">([^<]*)</span>', block)
        name = html.unescape(name.group(1).strip()) if name else code
        size = re.search(r'data-size="(\d+)"', block)
        date = re.search(r'data-date="(\d{8})"', block)
        files = re.search(r'data-files="(\d+)"', block)
        tags = re.findall(r'<span class="tag[^"]*">([^<]+)</span>', block)
        ih = re.search(r"btih:([A-Za-z0-9]+)", magnet)
        out.append({"magnet": magnet, "link_type": link_type, "name": name,
                    "size": int(size.group(1)) * 1048576 if size else _ed2k_size(magnet),
                    "date": date.group(1) if date else "",
                    "files": int(files.group(1)) if files else 0,
                    "tags": [t.strip() for t in tags],
                    "hash": ih.group(1).lower() if ih else ""})
    return out


def lookup(code):
    """Returns (vid, magnets) using persistent result cache."""
    c = RESULTS.get(code)
    if c and c.get("v") == 2:
        ttl = HIT_TTL if c.get("magnets") else MISS_TTL
        if time.time() - c.get("ts", 0) < ttl:
            return c.get("vid", ""), c.get("magnets", [])
    if upstream_paused():
        log("upstream paused (fault backoff), serving cache only:", code)
        raise UpstreamDown(HEALTH["last_error"] or "upstream fault backoff")
    vid, conclusive = find_id(code)
    if not vid and not conclusive:
        log("lookup inconclusive (upstream failure), not caching miss:", code)
        if HEALTH["down"]:
            raise UpstreamDown(HEALTH["last_error"] or "upstream failure")
        return "", []
    if vid:
        try:
            mags = parse_magnets(fetch("/v/" + vid), code)
            record_success()
        except Exception as e:
            record_failure(e)
            raise
    else:
        mags = []
    with lock:
        RESULTS[code] = {"ts": time.time(), "vid": vid or "", "magnets": mags, "v": 2}
    save_results()
    return vid or "", mags


def title_of(code, m):
    name = re.sub(r"\.torrent$", "", m["name"], flags=re.I).strip()
    if code.replace("-", "") in name.upper().replace("-", ""):
        return name
    return f"{code} {name}"


def caps_xml():
    return ('<?xml version="1.0" encoding="UTF-8"?><caps><server title="javdb-torznab"/>'
            '<limits max="200" default="100"/><searching><search available="yes" supportedParams="q"/>'
            '<movie-search available="yes" supportedParams="q,imdbid"/><tv-search available="yes" supportedParams="q"/></searching>'
            '<categories><category id="6000" name="XXX"/><category id="2000" name="Movies"/></categories></caps>')


def rss(items):
    x = ['<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
         '<channel><title>javdb</title><link>' + escape(BASE) + '</link>']
    for code, vid, m in items:
        title = title_of(code, m)
        size = m["size"] or SIZE_FALLBACK
        tags = (" [" + " ".join(m["tags"]) + "]") if m["tags"] else ""
        try:
            pub = formatdate(time.mktime(time.strptime(m["date"], "%Y%m%d")), usegmt=True)
        except Exception:
            pub = formatdate(usegmt=True)
        mag = escape(m["magnet"], {'"': "&quot;"})
        is_ed2k = m["magnet"].startswith("ed2k://")
        guid = escape(m["magnet"]) if is_ed2k else escape(m["hash"] or m["magnet"])
        attrs = "" if is_ed2k else (f'<torznab:attr name="magneturl" value="{mag}"/>'
                                    f'<torznab:attr name="infohash" value="{m["hash"]}"/>')
        x.append(f'<item><title>{escape(title)}</title><guid>{guid}</guid>'
                 f'<comments>{escape(BASE + "/v/" + vid)}</comments><description>{escape(title + tags)}</description>'
                 f'<link>{mag}</link><pubDate>{pub}</pubDate><size>{size}</size>'
                 f'<enclosure url="{mag}" length="{size}" type="application/x-bittorrent"/>'
                 f'<torznab:attr name="category" value="6000"/><torznab:attr name="size" value="{size}"/>'
                 + attrs +
                 f'<torznab:attr name="files" value="{m["files"]}"/>'
                 f'<torznab:attr name="seeders" value="{SEEDERS}"/><torznab:attr name="peers" value="{SEEDERS}"/></item>')
    x.append("</channel></rss>")
    return "".join(x)


CODE_RE = re.compile(r"(?<![A-Za-z0-9])(\d{0,3}[A-Za-z]{2,10})[-_ ]?(\d{2,6})(?![0-9])")


def extract_code(q):
    m = CODE_RE.search(q or "")
    return norm(m.group(1) + "-" + m.group(2)) if m else None


def cached_items(limit=20):
    items = []
    for code, c in sorted(RESULTS.items(), key=lambda kv: -kv[1].get("ts", 0)):
        for m in c.get("magnets", [])[:3]:
            items.append((code, c.get("vid", ""), m))
        if len(items) >= limit:
            break
    return items[:limit]


def search(q):
    code = extract_code(q)
    if not code:
        if upstream_paused():
            raise UpstreamDown(HEALTH["last_error"] or "upstream fault backoff")
        return cached_items()  # Prowlarr create-test sends empty q; empty result = judged faulty
    try:
        vid, mags = lookup(code)
    except UpstreamDown:
        raise
    except Exception as e:
        log("search error", code, repr(e))
        if HEALTH["down"]:
            raise UpstreamDown(HEALTH["last_error"] or str(e))
        return []
    log("search", code, vid, len(mags), "magnets")
    return [(code, vid, m) for m in mags]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/rss+xml; charset=utf-8"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path in ("/health", "/healthz"):
            return self.send(200, "ok", "text/plain")
        if not u.path.rstrip("/").endswith("/api"):
            return self.send(404, "not found", "text/plain")
        if APIKEY and p.get("apikey") != APIKEY:
            return self.send(401, '<error code="100" description="Invalid API Key"/>', "application/xml")
        if p.get("t", "search") == "caps":
            return self.send(200, caps_xml(), "application/xml; charset=utf-8")
        try:
            return self.send(200, rss(search(p.get("q", ""))))
        except UpstreamDown as e:
            log("upstream down, 503:", e)
            return self.send(503, '<error code="900" description="javdb upstream fault: '
                             + escape(str(e)[:160], {'"': "&quot;"}) + '"/>',
                             "application/xml")
        except Exception as e:
            log("error", p.get("q"), repr(e))
            return self.send(200, rss(cached_items()))


if __name__ == "__main__":
    log("javdb-torznab on", PORT, "base", BASE, "cached ids", len(IDS),
        "cached results", len(RESULTS), "cookie", "yes" if user_cookie() else "no",
        "pushover", "yes" if os.environ.get("PUSHOVER_TOKEN") else "no",
        "health", "down" if HEALTH["down"] else "ok")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
