"""开发用：抓一个干员并渲染成卡片，用于目视检查版式。"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from arkmaster.assets import get_store
from arkmaster.prts import Prts
from arkmaster.render import render_operator

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_cache")


def main(names):
    prts = Prts(os.path.join(CACHE, "prts"))
    store = get_store(os.path.join(CACHE, "assets"))
    for name in names:
        t0 = time.time()
        op = prts.operator(name)
        t1 = time.time()
        store.prefetch_operator(op)
        t2 = time.time()
        img = render_operator(op, assets=store)
        t3 = time.time()
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"card_{op.name}.png")
        img.save(out)
        print(f"{op.name}: 解析 {t1-t0:.2f}s / 取图 {t2-t1:.2f}s / 渲染 {t3-t2:.2f}s -> {img.size} {out}")


if __name__ == "__main__":
    main(sys.argv[1:] or ["逻各斯"])
