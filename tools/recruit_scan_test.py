"""回归：两张公招截图都要认出全部标签。"""

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from arkmaster import recruit_scan as rs  # noqa: E402

CASES = [
    ("tools/fixtures/recruit_sample.png", ["近卫", "重装", "术师", "费用回复", "新手"]),
    ("tools/fixtures/recruit_sample_gold.png", ["先锋", "高级资深干员", "支援", "减速", "支援机械"]),
]

ok = True
for rel, expect in CASES:
    path = os.path.join(ROOT, rel)
    started = time.time()
    got = rs.read_tags(path)
    cost = time.time() - started
    missing = [tag for tag in expect if tag not in got]
    extra = [tag for tag in got if tag not in expect]
    flag = "OK " if not missing else "BAD"
    if missing:
        ok = False
    print(f"[{flag}] {rel} {cost*1000:.0f}ms got={got}")
    if missing:
        print(f"      missing={missing}")
    if extra:
        print(f"      extra={extra}")

# 缩放下也要稳
from PIL import Image  # noqa: E402

for rel, expect in CASES:
    base = Image.open(os.path.join(ROOT, rel)).convert("RGB")
    for width in (960, 1280, 1920):
        ratio = width / base.width
        img = base.resize((width, max(1, int(base.height * ratio))), Image.LANCZOS)
        got = rs.read_tags(img)
        missing = [tag for tag in expect if tag not in got]
        print(f"   {rel} @{width}px -> {len(got)} tags {'' if not missing else 'missing=' + str(missing)}")
        if missing:
            ok = False

# 负样本
for rel in ("tools/card_逻各斯.png", "assets/icon.png"):
    path = os.path.join(ROOT, rel)
    if os.path.exists(path):
        print(f"   negative {rel} -> has_ui={rs.has_recruit_ui(path)}")

print("RESULT:", "PASS" if ok else "FAIL")
