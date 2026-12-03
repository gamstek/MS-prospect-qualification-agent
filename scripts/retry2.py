"""Fetch remaining failures: canonicalise fragmented/non-ASCII URLs."""
import hashlib, json, os, re, ssl, time, urllib.parse, urllib.request
from lxml import html as LH

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE


def key_of(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]


def html_to_text(body):
    try:
        doc = LH.fromstring(body)
    except Exception:
        return re.sub(r"<[^>]+>", " ", body)
    for bad in doc.xpath("//script|//style|//noscript"):
        bad.getparent().remove(bad)
    t = doc.xpath("//title/text()")
    title = " ".join(t).strip() if t else ""
    txt = doc.text_content()
    txt = re.sub(r"[ \t\r\f\v\u00a0]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return (title + "\n" + txt).strip()


def decode(raw, headers):
    m = re.search(rb'charset=["\']?([\w\-]+)', raw[:4000], re.I)
    encs = [m.group(1).decode("ascii", "ignore")] if m else []
    ct = (headers.get("Content-Type") or "").lower()
    if "charset=" in ct:
        encs.append(ct.split("charset=")[-1].strip())
    for e in encs + ["utf-8", "gb18030"]:
        try:
            return raw.decode(e)
        except Exception:
            pass
    return raw.decode("utf-8", "ignore")


rows = json.load(open(os.path.join(BASE, "roster_rows.json"), encoding="utf-8"))
urls = []
seen = set()
for r in rows:
    for k in ("p_label_url", "s_label_url"):
        u = r.get(k)
        if u and u not in seen:
            seen.add(u); urls.append(u)

targets = [u for u in urls if u not in seen or True]
remaining = []
for u in urls:
    k = key_of(u)
    mp = os.path.join(CACHE, k + ".json")
    ok = False
    if os.path.exists(mp):
        m = json.load(open(mp, encoding="utf-8"))
        ok = m.get("status") == 200 and not m.get("error")
    if not ok:
        remaining.append(u)

print("remaining:", len(remaining), flush=True)
for u in remaining:
    fetch = u.split("#")[0]
    fetch = urllib.parse.quote(fetch, safe=":/?&=#%[]@!$'()*+,;~")
    try:
        req = urllib.request.Request(fetch, headers=UA)
        with urllib.request.urlopen(req, timeout=40, context=ctx) as resp:
            raw = resp.read()
            text = html_to_text(decode(raw, resp.headers)) if raw[:4] != b"%PDF" else ""
            if text:
                k = key_of(u)
                open(os.path.join(CACHE, k + ".txt"), "w", encoding="utf-8").write(text)
                json.dump({"url": u, "status": resp.status, "error": None,
                           "type": "text/html", "bytes": len(raw),
                           "final_url": resp.geturl(), "title": text[:200]},
                          open(os.path.join(CACHE, k + ".json"), "w", encoding="utf-8"),
                          ensure_ascii=False)
                print("OK", resp.status, len(text), u[:80], flush=True)
            else:
                print("EMPTY/PDF", resp.status, u[:80], flush=True)
    except Exception as e:
        print("FAIL", type(e).__name__, str(e)[:50], u[:80], flush=True)
    time.sleep(0.3)
