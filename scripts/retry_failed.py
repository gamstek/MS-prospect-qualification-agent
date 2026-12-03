"""Retry failed cache entries with warm-up and longer timeouts."""
import json, os, glob, time, ssl, re
import urllib.request
import urllib.error
import http.cookiejar
from lxml import html as LH

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE


def html_to_text(body):
    try:
        doc = LH.fromstring(body)
    except Exception:
        return re.sub(r"<[^>]+>", " ", body)
    for bad in doc.xpath("//script|//style|//noscript"):
        bad.getparent().remove(bad)
    t = doc.xpath("//title/text()")
    title = " ".join(t).strip() if t else ""
    text = doc.text_content()
    text = re.sub(r"[ \t\r\f\v\u00a0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return (title + "\n" + text).strip()


def decode(raw, headers):
    m = re.search(rb'charset=["\']?([\w\-]+)', raw[:4000], re.I)
    encs = [m.group(1).decode("ascii", "ignore")] if m else []
    ctype = (headers.get("Content-Type") or "").lower()
    if "charset=" in ctype:
        encs.append(ctype.split("charset=")[-1].strip())
    for e in encs + ["utf-8", "gb18030"]:
        try:
            return raw.decode(e)
        except Exception:
            pass
    return raw.decode("utf-8", "ignore")


bad = []
for f in glob.glob(os.path.join(CACHE, "*.json")):
    m = json.load(open(f, encoding="utf-8"))
    if m.get("error") or m.get("status") not in (200,):
        bad.append(m)
print("retry targets:", len(bad), flush=True)

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(jar),
    urllib.request.HTTPSHandler(context=ctx),
)
opener.addheaders = [("User-Agent", UA),
                     ("Accept", "text/html,application/xhtml+xml,*/*;q=0.8"),
                     ("Accept-Language", "zh-CN,zh;q=0.9")]

warmed = set()
for m in bad:
    url = m["url"]
    k = os.path.basename(glob.glob(os.path.join(CACHE, "*.json"))[0])  # unused
    import hashlib
    h = hashlib.sha1(url.encode()).hexdigest()[:20]
    host = re.sub(r"^https?://([^/]+).*", r"\1", url)
    try:
        if host not in warmed:
            try:
                opener.open(f"https://{host}/", timeout=20)
            except Exception:
                pass
            warmed.add(host)
        with opener.open(url, timeout=40) as resp:
            raw = resp.read()
            m["status"] = resp.status
            m["final_url"] = resp.geturl()
            m["bytes"] = len(raw)
            m["type"] = (resp.headers.get("Content-Type") or "").split(";")[0]
            if raw[:4] == b"%PDF":
                m["type"] = "application/pdf"; text = ""
            else:
                text = html_to_text(decode(raw, resp.headers))
            m["title"] = text.split("\n")[0][:200] if text else ""
            m["error"] = None
            open(os.path.join(CACHE, h + ".txt"), "w", encoding="utf-8").write(text)
            print("OK", resp.status, len(text), url[:90], flush=True)
    except Exception as e:
        m["error"] = f"{type(e).__name__}: {e}"
        print("FAIL", m["error"][:60], url[:90], flush=True)
    time.sleep(0.6)
    json.dump(m, open(os.path.join(CACHE, h + ".json"), "w", encoding="utf-8"), ensure_ascii=False)

still = [m["url"] for m in bad if m.get("error") or m.get("status") != 200]
print("still bad:", len(still))
for u in still:
    print("  ", u)
