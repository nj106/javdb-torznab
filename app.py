#!/usr/bin/env python3
"""javdb -> Torznab bridge. Web scrape route, no login required (over18 cookie + browser UA).
Stdlib only. Env: JAVDB_BASE, PORT (9797), APIKEY/TORZNAB_API_KEY (optional),
JAVDB_COOKIE (optional logged-in cookie; or cookie.txt in DATA_DIR, legacy compat),
DATA_DIR (/data), HTTPS_PROXY/HTTP_PROXY honoured by urllib.
Cache: ids.json (code->vid, legacy format reused), results.json (hit 7d / miss 24h)."""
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
        except Exception as e:
            log("search failed, using code listing for 30 min:", e)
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


def parse_magnets(page_html, code):
    start = page_html.find('id="magnets-content"')
    seg = page_html[start:] if start >= 0 else ""
    out = []
    for block in re.split(r'(?=<div class="item[ "])', seg)[1:]:
        mm = re.search(r'href="(magnet:[^"]+)"', block)
        if not mm:
            continue
        magnet = html.unescape(mm.group(1))
        name = re.search(r'<span class="name">([^<]*)</span>', block)
        name = html.unescape(name.group(1).strip()) if name else code
        size = re.search(r'data-size="(\d+)"', block)
        date = re.search(r'data-date="(\d{8})"', block)
        files = re.search(r'data-files="(\d+)"', block)
        tags = re.findall(r'<span class="tag[^"]*">([^<]+)</span>', block)
        ih = re.search(r"btih:([A-Za-z0-9]+)", magnet)
        out.append({"magnet": magnet, "name": name,
                    "size": int(size.group(1)) * 1048576 if size else 0,
                    "date": date.group(1) if date else "",
                    "files": int(files.group(1)) if files else 0,
                    "tags": [t.strip() for t in tags],
                    "hash": ih.group(1).lower() if ih else ""})
    return out


def lookup(code):
    """Returns (vid, magnets) using persistent result cache."""
    c = RESULTS.get(code)
    if c:
        ttl = HIT_TTL if c.get("magnets") else MISS_TTL
        if time.time() - c.get("ts", 0) < ttl:
            return c.get("vid", ""), c.get("magnets", [])
    vid, conclusive = find_id(code)
    if not vid and not conclusive:
        log("lookup inconclusive (upstream failure), not caching miss:", code)
        return "", []
    mags = parse_magnets(fetch("/v/" + vid), code) if vid else []
    with lock:
        RESULTS[code] = {"ts": time.time(), "vid": vid or "", "magnets": mags}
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
        mag = escape(m["magnet"])
        x.append(f'<item><title>{escape(title)}</title><guid>{escape(m["hash"] or m["magnet"])}</guid>'
                 f'<comments>{escape(BASE + "/v/" + vid)}</comments><description>{escape(title + tags)}</description>'
                 f'<link>{mag}</link><pubDate>{pub}</pubDate><size>{size}</size>'
                 f'<enclosure url="{mag}" length="{size}" type="application/x-bittorrent"/>'
                 f'<torznab:attr name="category" value="6000"/><torznab:attr name="size" value="{size}"/>'
                 f'<torznab:attr name="magneturl" value="{mag}"/><torznab:attr name="infohash" value="{m["hash"]}"/>'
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
        return cached_items()  # Prowlarr create-test sends empty q; empty result = judged faulty
    try:
        vid, mags = lookup(code)
    except Exception as e:
        log("search error", code, repr(e))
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
        except Exception as e:
            log("error", p.get("q"), repr(e))
            return self.send(200, rss(cached_items()))


if __name__ == "__main__":
    log("javdb-torznab on", PORT, "base", BASE, "cached ids", len(IDS),
        "cached results", len(RESULTS), "cookie", "yes" if user_cookie() else "no")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
