"""Crawl all source URLs referenced by the roster and cache readable text.

Usage: python crawl_sources.py [max_workers]
Resumable: existing cache entries are skipped.
"""
import hashlib
import json
import os
import re
import ssl
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

import urllib.request
import urllib.error
from lxml import html as LH

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
os.makedirs(CACHE, exist_ok=True)
INDEX = os.path.join(BASE, "cache_index.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE


def key_of(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]


def decode_body(raw, headers):
    ctype = (headers.get("Content-Type") or "").lower()
    if raw[:4] == b"%PDF":
        return None
    m = re.search(rb'charset=["\']?([\w\-]+)', raw[:4000], re.I)
    encs = []
    if m:
        encs.append(m.group(1).decode("ascii", "ignore"))
    if "charset=" in ctype:
        encs.append(ctype.split("charset=")[-1].strip())
    encs += ["utf-8", "gb18030", "big5"]
    for e in encs:
        try:
            return raw.decode(e)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


def html_to_text(body):
    try:
        doc = LH.fromstring(body)
    except Exception:
        return re.sub(r"<[^>]+>", " ", body)
    for bad in doc.xpath("//script|//style|//noscript"):
        bad.getparent().remove(bad)
    title = ""
    t = doc.xpath("//title/text()")
    if t:
        title = " ".join(t).strip()
    text = doc.text_content()
    text = re.sub(r"[ \t\r\f\v\u00a0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return (title + "\n" + text).strip()


def fetch(url):
    k = key_of(url)
    txt_path = os.path.join(CACHE, k + ".txt")
    meta_path = os.path.join(CACHE, k + ".json")
    if os.path.exists(meta_path) and os.path.exists(txt_path):
        return
    meta = {"url": url, "status": None, "error": None, "type": None,
            "bytes": 0, "final_url": None, "title": ""}
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    last_err = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
                raw = resp.read()
                meta["status"] = resp.status
                meta["final_url"] = resp.geturl()
                meta["bytes"] = len(raw)
                ct = resp.headers.get("Content-Type") or ""
                meta["type"] = ct.split(";")[0]
                if raw[:4] == b"%PDF":
                    meta["type"] = "application/pdf"
                    text = ""
                else:
                    body = decode_body(raw, resp.headers)
                    text = html_to_text(body) if body else ""
                meta["title"] = text.split("\n")[0][:200] if text else ""
                with open(txt_path, "w", encoding="utf-8") as f:
                    f.write(text)
                last_err = None
                break
        except urllib.error.HTTPError as e:
            meta["status"] = e.code
            last_err = f"HTTP {e.code}"
            try:
                body = e.read().decode("utf-8", "ignore")
                with open(txt_path, "w", encoding="utf-8") as f:
                    f.write(html_to_text(body) if body else "")
            except Exception:
                open(txt_path, "w").close()
            break
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(1.5 * (attempt + 1))
    if last_err:
        meta["error"] = last_err
        if not os.path.exists(txt_path):
            open(txt_path, "w").close()
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)


def main():
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 8
    rows = json.load(open(os.path.join(BASE, "roster_rows.json"), encoding="utf-8"))
    urls = []
    seen = set()
    for r in rows:
        for k in ("p_label_url", "s_label_url"):
            u = r.get(k)
            if u and u not in seen:
                seen.add(u)
                urls.append(u)
    print("targets:", len(urls), flush=True)
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for _ in ex.map(fetch, urls):
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(urls)} {time.time()-t0:.0f}s", flush=True)
    print("done in", round(time.time() - t0, 1), "s", flush=True)


if __name__ == "__main__":
    main()
