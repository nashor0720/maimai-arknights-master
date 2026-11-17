"""公开招募自检：解析池子 + 保底枚举 + 指定标签查询。"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from arkmaster.prts import Prts
from arkmaster.recruit import Recruit, TAGS

cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_cache")
prts = Prts(os.path.join(cache, "prts"))

t0 = time.time()
rec = Recruit(prts)
pool = rec.pool()
print(f"池子干员数 {len(pool)}  用时 {time.time() - t0:.1f}s")

rarity_count: dict[int, int] = {}
for op in pool.values():
    rarity_count[op.rarity] = rarity_count.get(op.rarity, 0) + 1
print("稀有度分布:", dict(sorted(rarity_count.items())))

missing = [op.name for op in pool.values() if not op.rarity]
print("未取到稀有度:", missing)

print("\n样本:")
for name in ("银灰", "玫兰莎", "安哲拉", "Lancet-2", "巫恋"):
    op = pool.get(name)
    print(" ", name, op.rarity, op.tags, op.locked)

print("\n--- 单标签 支援 →")
ev = rec.evaluate(["支援"])
print(ev.summary())

print("\n--- 双标签 减速+狙击 →")
print(rec.evaluate(["减速", "狙击"]).summary())

print("\n--- 高级资深干员+近卫+输出 →")
print(rec.evaluate(["高级资深干员", "近卫", "输出"]).summary())

print("\n--- 必出 4★ 及以上的组合（前 12 条）")
t1 = time.time()
combos = rec.guaranteed(min_rarity=4, max_tags=2)
print(f"共 {len(combos)} 条，用时 {time.time() - t1:.1f}s")
for combo, ops in combos[:12]:
    hi = min(o.rarity for o in ops)
    print("  ", "+".join(combo), "->", hi, "★", "、".join(o.name for o in ops))

print("\n--- 必出 5★ 的组合")
for combo, ops in combos:
    if min(o.rarity for o in ops) >= 5:
        print("  ", "+".join(combo), "->", "、".join(o.name for o in ops))
