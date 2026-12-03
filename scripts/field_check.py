"""Field (research area) cross-check for academy members using bio sentences."""
import hashlib, json, os, re

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
d = json.load(open(os.path.join(BASE, "audit_final.json"), encoding="utf-8"))


def load(url):
    if not url:
        return ""
    k = hashlib.sha1(url.encode()).hexdigest()[:20]
    p = os.path.join(CACHE, k + ".txt")
    return open(p, encoding="utf-8").read() if os.path.exists(p) else ""


def bigrams(s):
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z]", "", s or "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


FIELD_RE = re.compile(r"(?:主要从事|长期从事|致力于|专注于)(.{2,60}?)(?:研究|工作|的研|等)")

out = []
for x in d:
    if x["工作表"] != "材料领域院士":
        continue
    txt = load(x["主来源"])
    m = FIELD_RE.search(txt)
    phrase = m.group(1) if m else ""
    f = bigrams(x["研究领域"])
    p = bigrams(phrase)
    score = len(f & p) / max(1, len(f))
    out.append((x["行号"], x["姓名"], x["研究领域"], phrase, round(score, 2)))

out_sorted = sorted(out, key=lambda t: t[4])
print("低重合（<0.2）前 25：")
for row in out_sorted[:25]:
    print(f"  R{row[0]} {row[1]} | 表:{row[2]} | 来源:{row[3]} | {row[4]}")
print("\n有来源领域表述的比例:", sum(1 for r in out if r[3]), "/", len(out))
json.dump(out, open(os.path.join(BASE, "field_check.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
