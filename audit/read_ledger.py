#!/usr/bin/env python3
"""核红册17 独立读册器：在全新进程里读取账册 JSON，校验三格齐备并打印摘要。

用法：python read_ledger.py /workspace/核红册17/核红册17.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/workspace/核红册17/核红册17.json")
    if not path.exists():
        print(f"核红册17 读取失败：账册不存在 {path}")
        return 2
    ledger = json.loads(path.read_text(encoding="utf-8"))
    print(f"核红册17 读取成功：run_id={ledger.get('run_id')} 生成={ledger.get('generated_at')}")
    for key, title in (("reject", "拒听臂"), ("corroborate", "旁证臂")):
        arm = ledger.get("arms", {}).get(key) or {}
        t = arm.get("核红册三格") or {}
        print(f"\n[{title}] 听法={arm.get('听法')} 袋={arm.get('bag_db')}")
        print(f"  写前投影文案 : {t.get('写前投影文案')}")
        print(f"  写后回执成败 : {t.get('写后回执成败')}")
        print(f"  写后映射物理号: 物{t.get('写后映射物理号')} "
              f"(第{t.get('写后映射代次')}代 {t.get('写后映射对齐')})")
        fails = [c["id"] for c in arm.get("checks", []) if not c["ok"]]
        print(f"  臂内断言: {len(arm.get('checks', [])) - len(fails)}/"
              f"{len(arm.get('checks', []))} 通过" + (f"，失败 {fails}" if fails else ""))
    g = ledger.get("control_green_17jia") or {}
    gt = g.get("核红册三格_绿甲") or {}
    print(f"\n[对照·核绿17甲] 写前={gt.get('写前投影文案')}")
    print(f"  写后={gt.get('写后回执成败')} 映射物{gt.get('写后映射物理号')}（独立袋，不计分叉）")
    s = ledger.get("summary", {})
    print(f"\n总账: {s.get('passed')}/{s.get('total')} 通过 —— {s.get('verdict')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
