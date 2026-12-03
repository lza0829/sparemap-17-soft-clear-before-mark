#!/usr/bin/env python3
"""核红册17 审计 —— 袋工厂。

每个「袋」是一个独立 SQLite 库（SPAREMAP_DB 指向它），由应用自己的
init_schema / seed._fill_media 建表与播种，不手改映射假数据。
题面需要逻辑号 17，而出厂种子主卡只有 12 个数据块（LBA 0..11）、
副卡只有 8 个，所以专用袋把主/副卡都建到 20 个数据块（LBA 0..19）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

AUDIT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = AUDIT_DIR.parent / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.db import init_schema  # noqa: E402
from app.seed import _fill_media  # noqa: E402
from app.services.common import now_iso  # noqa: E402


def create_bag(
    db_path: Path,
    main_name: str,
    sub_name: str,
    main_data_count: int = 20,
    main_spare_count: int = 4,
    sub_data_count: int = 20,
    sub_spare_count: int = 3,
) -> dict:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        init_schema(conn)
        main_id = _fill_media(
            conn, main_name, main_data_count, main_spare_count, "是", None
        )
        sub_id = _fill_media(
            conn, sub_name, sub_data_count, sub_spare_count, "否", None
        )
        # 与出厂 seed 一致的块规：软错阈值 3（第 3 次软错读转硬坏）、入队擦。
        conn.execute(
            "INSERT INTO block_rules(pick, exhausted, soft_limit, scrub, wear_limit) "
            "VALUES ('最小空闲号','拒写',3,'入队擦',5)"
        )
        conn.execute(
            "INSERT INTO listen_policy(id, mode, updated_at) VALUES (1, '旁证', ?)",
            (now_iso(),),
        )
        conn.commit()
        return {
            "db": str(db_path),
            "main_media_id": main_id,
            "main_name": main_name,
            "sub_media_id": sub_id,
            "sub_name": sub_name,
            "main_lba17_phys": 17,
            "sub_lba17_phys": 17,
        }
    finally:
        conn.close()


if __name__ == "__main__":
    import json

    info = create_bag(AUDIT_DIR / "bags" / "selftest.db", "自检主卡", "自检副卡")
    print(json.dumps(info, ensure_ascii=False, indent=2))
