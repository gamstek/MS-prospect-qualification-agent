"""Preview selected rows for manual reading."""
import json
rows = json.load(open(r"E:\材料科学项目\audit\roster_rows.json", encoding="utf-8"))

def show(rec, keys=("row","name","age","birth","year","unit","field","title","unit_basis","note","status")):
    return " | ".join(f"{k}={rec.get(k)}" for k in keys if rec.get(k) not in (None, ""))

print("### 院士 last 25 rows")
for r in [r for r in rows if r["sheet"]=="材料领域院士"][-25:]:
    print(show(r))
print()
print("### 院士 rows having note")
n = 0
for r in rows:
    if r["sheet"]=="材料领域院士" and r.get("note"):
        print(show(r)); print("     P:", r["p_label"], r["p_label_url"]); print("     S:", r["s_label"], r["s_label_url"])
        n += 1
print("count with note:", n)
