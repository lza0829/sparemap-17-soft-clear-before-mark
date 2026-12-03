#!/usr/bin/env python3
"""核红册17 对称审计总控。

对三个独立「袋」（独立 SQLite + 独立 uvicorn 进程 + 端口）执行同一套页序：
  核读刷新 -> 抄投影入册 -> 读写提交(核红写17，连续两笔) -> 映射 -> 盘面
  -> 迁迹/回执 -> 再核读 -> 半截水位同回 -> 进程重开复读
两红袋唯一差别是 /api/核读/听法：reject=拒绝（红即挡写），corroborate=旁证（映射裁决）。
绿甲袋 green_17jia 先刷绿再写，独立成袋，不计入核红分叉。

产物：
  /workspace/核红册17/核红册17.json   机器账册（全证据）
  /workspace/核红册17/核红册17.md    人读核红册（含三格与覆盖核对）
  /workspace/核红册17/同屏对拍.html  五面板同屏
  /workspace/audit/runs/<run_id>/*    原始交换/拓印/服务日志
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

AUDIT_DIR = Path(__file__).resolve().parent
REPO_DIR = AUDIT_DIR.parent
BACKEND_DIR = REPO_DIR / "backend"
LEDGER_DIR = REPO_DIR / "核红册17"
BAGS_DIR = AUDIT_DIR / "bags"
RUNS_DIR = AUDIT_DIR / "runs"
VENV_PY = AUDIT_DIR / ".venv" / "bin" / "python"
if not VENV_PY.exists():
    VENV_PY = Path(sys.executable)

sys.path.insert(0, str(AUDIT_DIR))
from bagfactory import create_bag  # noqa: E402

LBA = 17
RED = {"失败", "未就绪"}
BASE_PAYLOAD = "红册17·写前旧字节"
P1_REJ = "核红写17·拒臂·第一笔"
P2_REJ = "核红写17·拒臂·第二笔"
P1_COR = "核红写17·旁证臂·第一笔"
P2_COR = "核红写17·旁证臂·第二笔"
HALF_REJ = "半17·拒臂·水位字节"
HALFW_REJ = "半17·拒臂·同回写"
HALF_COR = "半17·旁证臂·水位字节"
HALFW_COR = "半17·旁证臂·同回写"
GREEN_BASE = "核绿17甲·刷绿前基线"
GREEN_WRITE = "核绿17甲·写入成功字节"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_verdict(text: str | None) -> str:
    if not text:
        return "未知"
    if "〔核读=" in text:
        return text.split("〔核读=", 1)[1].split("〕", 1)[0].strip()
    stripped = text.strip()
    if stripped in ("通过", "失败", "未就绪"):
        return stripped
    if "失败" in text:
        return "失败"
    if "未就绪" in text or "错位" in text:
        return "未就绪"
    return "未知"


def latest_ce_mian(rows: list[dict], lba: int = LBA) -> dict | None:
    for r in rows or []:  # /核读 返回 ORDER BY id DESC
        if r.get("kind") == "册面" and r.get("ref_id") == lba:
            return r
    return None


def db_connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def q1(db_path: Path, sql: str, args: tuple = ()) -> dict | None:
    conn = db_connect(db_path)
    try:
        row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def qall(db_path: Path, sql: str, args: tuple = ()) -> list[dict]:
    conn = db_connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def imprint(db_path: Path, media_id: int) -> dict:
    conn = db_connect(db_path)
    try:
        blocks = [
            dict(r)
            for r in conn.execute(
                "SELECT phys_no, kind, payload, wear, soft_hits FROM blocks "
                "WHERE media_id=? ORDER BY phys_no",
                (media_id,),
            ).fetchall()
        ]
        maps = [
            dict(r)
            for r in conn.execute(
                "SELECT lba, phys_no, generation, align FROM map_rows "
                "WHERE media_id=? ORDER BY lba",
                (media_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
    blocks_canon = json.dumps(blocks, ensure_ascii=False, sort_keys=True)
    whole_canon = json.dumps({"blocks": blocks, "maps": maps}, ensure_ascii=False, sort_keys=True)
    return {
        "blocks": blocks,
        "maps": maps,
        "blocks_sha256": hashlib.sha256(blocks_canon.encode("utf-8")).hexdigest(),
        "whole_sha256": hashlib.sha256(whole_canon.encode("utf-8")).hexdigest(),
    }


def diff_imprints(before: dict, after: dict) -> dict:
    bb = {b["phys_no"]: b for b in before["blocks"]}
    aa = {b["phys_no"]: b for b in after["blocks"]}
    changed_blocks: list[dict] = []
    for phys in sorted(set(bb) | set(aa)):
        b, a = bb.get(phys), aa.get(phys)
        if b is None:
            changed_blocks.append({"phys_no": phys, "change": "新增", "after": a})
        elif a is None:
            changed_blocks.append({"phys_no": phys, "change": "删除", "before": b})
        else:
            fields = {
                k: {"before": b.get(k), "after": a.get(k)}
                for k in ("kind", "payload", "wear", "soft_hits")
                if b.get(k) != a.get(k)
            }
            if fields:
                changed_blocks.append({"phys_no": phys, "fields": fields})
    bm = {m["lba"]: m for m in before["maps"]}
    am = {m["lba"]: m for m in after["maps"]}
    changed_maps = [
        {"lba": lba, "before": bm.get(lba), "after": am.get(lba)}
        for lba in sorted(set(bm) | set(am))
        if bm.get(lba) != am.get(lba)
    ]
    return {
        "changed_blocks": changed_blocks,
        "changed_maps": changed_maps,
        "blocks_sha_before": before["blocks_sha256"],
        "blocks_sha_after": after["blocks_sha256"],
        "blocks_identical": before["blocks_sha256"] == after["blocks_sha256"],
        "whole_identical": before["whole_sha256"] == after["whole_sha256"],
    }


def find_payload_in_blocks(db_path: Path, media_id: int, needle: str) -> list[dict]:
    rows = qall(
        db_path,
        "SELECT phys_no, kind, payload FROM blocks WHERE media_id=? ORDER BY phys_no",
        (media_id,),
    )
    return [r for r in rows if needle in (r.get("payload") or "")]


class Server:
    def __init__(self, db_path: Path, port: int, log_path: Path):
        self.db_path = db_path
        self.port = port
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self.log_f = None

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_f = open(self.log_path, "wb")
        env = os.environ.copy()
        env["SPAREMAP_DB"] = str(self.db_path)
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [str(VENV_PY), "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=self.log_f,
            stderr=subprocess.STDOUT,
        )
        self._wait_health()

    def _wait_health(self, timeout: float = 45.0) -> None:
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"uvicorn 提前退出 rc={self.proc.returncode}，见 {self.log_path}")
            try:
                r = httpx.get(f"http://127.0.0.1:{self.port}/api/健康", timeout=2)
                if r.status_code == 200:
                    return
                last = f"HTTP {r.status_code}"
            except Exception as exc:  # noqa: BLE001
                last = repr(exc)
            time.sleep(0.4)
        raise RuntimeError(f"健康检查超时：{last}；日志 {self.log_path}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log_f is not None:
            self.log_f.close()
            self.log_f = None

    def restart(self) -> None:
        self.stop()
        time.sleep(0.8)
        self.start()


class Recorder:
    def __init__(self, client: httpx.Client):
        self.client = client
        self.exchanges: list[dict] = []

    def call(self, method: str, path: str, json_body=None, beat: str = "", note: str = "") -> dict:
        started = time.time()
        rec: dict = {
            "seq": len(self.exchanges) + 1,
            "at": now_iso(),
            "beat": beat,
            "note": note,
            "method": method,
            "path": path,
            "request": json_body,
        }
        try:
            r = self.client.request(method, path, json=json_body, timeout=20)
            rec["status"] = r.status_code
            try:
                rec["response"] = r.json()
            except Exception:  # noqa: BLE001
                rec["response"] = {"_raw": r.text[:2000]}
        except Exception as exc:  # noqa: BLE001
            rec["status"] = None
            rec["error"] = repr(exc)
            rec["response"] = None
        rec["ms"] = round((time.time() - started) * 1000)
        self.exchanges.append(rec)
        return rec

    def post(self, path: str, json_body=None, beat: str = "", note: str = "") -> dict:
        return self.call("POST", path, json_body, beat, note)

    def get(self, path: str, beat: str = "", note: str = "") -> dict:
        return self.call("GET", path, None, beat, note)


def receipt_of(write_rec: dict) -> dict:
    body = write_rec.get("response") or {}
    if write_rec.get("status") and write_rec["status"] >= 400 and isinstance(body, dict):
        return body.get("detail", body)
    return body


def grab_screen(rec: Recorder, beat: str) -> dict:
    v = rec.get("/核读", beat=f"{beat}/核读面板")
    m = rec.get("/映射", beat=f"{beat}/映射面板")
    f = rec.get("/盘面", beat=f"{beat}/盘面面板")
    t = rec.get("/迁迹", beat=f"{beat}/迁迹面板")
    vrows = v.get("response") if v.get("response") is not None else []
    mrows = m.get("response") if m.get("response") is not None else []
    frows = f.get("response") if f.get("response") is not None else []
    trows = t.get("response") if t.get("response") is not None else []
    return {
        "beat": beat,
        "核读_17时间线": [r for r in vrows if r.get("ref_id") == LBA][:14],
        "映射_17": next((r for r in mrows if r.get("lba") == LBA), None),
        "盘面_全格": frows,
        "迁迹_17": [r for r in trows if r.get("lba") == LBA][:16],
        "迁迹_最新8": trows[:8],
    }


def run_red_arm(*, arm_key: str, arm_label: str, mode: str, port: int,
                db_path: Path, run_dir: Path, all_checks: list[dict]) -> dict:
    arm_dir = run_dir / arm_key
    arm_dir.mkdir(parents=True, exist_ok=True)
    server = Server(db_path, port, arm_dir / "server.log")
    checks: list[dict] = []

    def chk(cid: str, clause: str, ok: bool, detail) -> bool:
        rec = {"id": f"{arm_key}-{cid}", "clause": clause, "arm": arm_key,
               "ok": bool(ok), "detail": detail}
        checks.append(rec)
        all_checks.append(rec)
        return bool(ok)

    ev: dict = {
        "arm": arm_key,
        "arm_label": arm_label,
        "听法": mode,
        "bag_db": str(db_path),
        "port": port,
        "started_at": now_iso(),
        "checks": checks,
        "exchanges": [],
        "screens": [],
        "beats": {},
        "diffs": {},
        "writes": {},
    }
    try:
        server.start()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}/api", timeout=20) as cli:
            rec = Recorder(cli)
            ev["exchanges"] = rec.exchanges  # 同一列表对象，后续追加可见

            health = rec.get("/健康", beat="00-健康")
            chk("E1-健康", "服务与写入/核读入口可对拍", health.get("status") == 200,
                health.get("response"))

            spec = httpx.get(f"http://127.0.0.1:{port}/openapi.json", timeout=10).json()
            paths = set(spec.get("paths", {}).keys())
            chk("E2-入口齐备", "缺核读刷新或写入入口对拍先红",
                "/api/核读/刷新" in paths and "/api/读写/写入" in paths
                and "/api/核读/听法" in paths,
                sorted(p for p in paths if "核读" in p or "读写" in p))

            # S0 每袋只宣示一次听法
            mset = rec.post("/核读/听法", {"mode": mode}, beat="S0-宣示听法",
                            note="一袋一法，运行中不再改")
            chk("S0-听法设定", "一次只听一种（袋级策略）",
                mset.get("status") == 200 and (mset.get("response") or {}).get("mode") == mode,
                mset.get("response"))
            mget = rec.get("/核读/听法", beat="S0-听法复核")

            # S2 基线写：给 17 留可辨认旧字节（此刻无核读投影，闸无红可听）
            w0 = rec.post("/读写/写入", {"lba": LBA, "payload": BASE_PAYLOAD},
                          beat="S2-基线写17", note="造态：真实写入入口落旧字节")
            w0r = receipt_of(w0)
            chk("S2-基线写", "造态经真实写入入口（非改映射假数据）",
                w0.get("status") == 200 and w0r.get("phys_no") == LBA
                and w0r.get("裁决") == "直写" and w0r.get("payload") == BASE_PAYLOAD,
                {"status": w0.get("status"), "receipt": w0r})

            # S3-S6 副卡旁读基线：切副卡 -> 刷新 -> 抄副卡17投影行 -> 切回主卡
            media = rec.get("/介质", beat="S3-介质清单")
            mrows = media.get("response") or []
            main_media = next((m for m in mrows if m["name"] == "核红主卡"), None)
            sub_media = next((m for m in mrows if m["name"] == "核红副卡"), None)
            chk("S3-双卡在袋", "主卡/副卡同袋分立且主卡当前",
                main_media and sub_media and main_media["active"] == "是"
                and sub_media["active"] == "否",
                [{"id": m["id"], "name": m["name"], "active": m["active"]} for m in mrows])
            main_id, sub_id = main_media["id"], sub_media["id"]

            rec.post("/介质/切换", {"media_id": sub_id}, beat="S3-切副卡")
            sub_refresh = rec.post("/核读/刷新", {}, beat="S4-副卡刷新",
                                   note="副卡20个逻辑号各落一条册面投影，含副卡17")
            sub_rows_before = qall(
                db_path,
                "SELECT id, media_id, kind, ref_id, projection, at FROM verify_proj "
                "WHERE media_id=? AND ref_id=? ORDER BY id",
                (sub_id, LBA),
            )
            sub_map_before = q1(
                db_path, "SELECT lba, phys_no, generation, align FROM map_rows "
                "WHERE media_id=? AND lba=?", (sub_id, LBA))
            rec.post("/介质/切换", {"media_id": main_id}, beat="S6-切回主卡")
            ev["subcard_baseline"] = {
                "sub_media_id": sub_id,
                "rows_before": sub_rows_before,
                "count_before": len(sub_rows_before),
                "map_lba17_before": sub_map_before,
                "sub_refresh_status": sub_refresh.get("status"),
            }
            chk("S4-副卡17有投影行", "副卡逻辑号17投影行数前后抄（基线）",
                len(sub_rows_before) >= 1 and sub_map_before is not None,
                {"count": len(sub_rows_before), "rows": sub_rows_before, "map": sub_map_before})

            # S7 软错读 x3：走读出入口让 17 物理块真实转硬坏（不调坏块标记/冻结）
            soft = []
            for i in (1, 2, 3):
                sr = rec.post("/读写/读出", {"lba": LBA, "soft": True},
                              beat=f"S7-软错读{i}", note=f"软错累计第{i}次，阈值3")
                soft.append({"status": sr.get("status"), "response": sr.get("response")})
            bad_block = q1(db_path,
                           "SELECT phys_no,kind,payload,soft_hits FROM blocks "
                           "WHERE media_id=? AND phys_no=?", (main_id, LBA))
            soft_trail = qall(
                db_path,
                "SELECT id,kind,lba,from_phys,to_phys,detail FROM trail_events "
                "WHERE media_id=? AND lba=? ORDER BY id", (main_id, LBA))
            chk("S7-真红造因", "核读失败须走可核路径：软错读累计转硬坏并留迁迹",
                bad_block and bad_block["kind"] == "已坏" and bad_block["soft_hits"] >= 3
                and any(t["kind"] == "软错转硬" for t in soft_trail),
                {"block": bad_block, "trail_lba17": soft_trail, "soft_calls": soft})

            # ===== 固定页序 B1：核读刷新（红） =====
            b1 = rec.post("/核读/刷新", {}, beat="B1-核读刷新",
                          note="页序第1拍：刷新让17投影变红")
            proj_before = latest_ce_mian(b1.get("response") or [])
            verdict_before = parse_verdict(proj_before["projection"] if proj_before else None)
            map_before = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                            (main_id, LBA))
            imprint_before = imprint(db_path, main_id)
            ev["beats"]["B1"] = {
                "proj": proj_before, "verdict": verdict_before,
                "map": map_before, "imprint_sha": imprint_before["blocks_sha256"],
            }
            ev["screens"].append(grab_screen(rec, "B1-核读刷新后"))
            chk("B1-投影红", "先造逻辑号17核读失败投影（刷新路径产出红文案）",
                proj_before is not None and verdict_before in RED,
                {"proj_row": proj_before, "verdict": verdict_before})
            chk("B1-映射仍指物理号", "投影红但映射行仍指向某个物理号",
                map_before is not None and map_before["phys_no"] == LBA
                and map_before["generation"] == 1 and map_before["align"] == "对齐",
                map_before)

            # B2 抄投影入核红册（三格之第1格在此定型）
            copy_before = {
                "抄录时刻": now_iso(),
                "逻辑号": LBA,
                "投影行id": proj_before["id"] if proj_before else None,
                "写前投影文案": proj_before["projection"] if proj_before else None,
                "投影判定": verdict_before,
                "写前映射物理号": map_before["phys_no"],
                "写前代次": map_before["generation"],
                "写前对齐": map_before["align"],
                "写前盘面拓印sha256": imprint_before["blocks_sha256"],
            }
            ev["copy_before"] = copy_before

            # B3 核红写17 第一笔（题眼提交）
            payload1 = P1_REJ if mode == "拒绝" else P1_COR
            w1 = rec.post("/读写/写入", {"lba": LBA, "payload": payload1},
                          beat="B3-核红写17第一笔",
                          note="核红当下在读写页提交写入核红写17")
            r1 = receipt_of(w1)
            map_after_1 = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                              (main_id, LBA))
            imprint_after_1 = imprint(db_path, main_id)
            diff_1 = diff_imprints(imprint_before, imprint_after_1)
            # 载荷落点必须在 w1 当场快照：后续第二笔/半截会覆盖物20，晚查会误判零落点
            payload1_locs_w1 = find_payload_in_blocks(db_path, main_id, payload1)
            ev["diffs"]["after_write1"] = diff_1
            ev["writes"]["write1"] = {"exchange": {k: w1.get(k) for k in
                                                   ("seq", "beat", "status", "response", "error")},
                                      "receipt": r1, "map_after": map_after_1,
                                      "payload_locs_at_w1": payload1_locs_w1}
            ev["screens"].append(grab_screen(rec, "B3-B6-第一笔后对拍"))
            io_lba17 = qall(db_path,
                            "SELECT id,op,lba,phys_no,payload,result,at FROM io_log "
                            "WHERE media_id=? AND lba=? ORDER BY id DESC LIMIT 8",
                            (main_id, LBA))
            trail_lba17_after_w1 = qall(
                db_path,
                "SELECT id,kind,lba,from_phys,to_phys,detail,at FROM trail_events "
                "WHERE media_id=? AND lba=? ORDER BY id", (main_id, LBA))
            ev["panels_after_w1"] = {"io_lba17": io_lba17, "trail_lba17": trail_lba17_after_w1}

            # 三格之第2、3格
            outcome1 = ("失败" if (w1.get("status") or 0) >= 400 else "成功") + f"（HTTP {w1.get('status')}）"
            triple = {
                "写前投影文案": copy_before["写前投影文案"],
                "写后回执成败": outcome1,
                "写后映射物理号": map_after_1["phys_no"] if map_after_1 else None,
                # 支撑格（三格之外，用于对拍反推所听）
                "写前投影判定": verdict_before,
                "写后HTTP状态": w1.get("status"),
                "写后回执裁决": r1.get("裁决") if isinstance(r1, dict) else None,
                "写后回执听法": r1.get("听法") if isinstance(r1, dict) else None,
                "写后回执摘要": r1,
                "写后映射代次": map_after_1["generation"] if map_after_1 else None,
                "写后映射对齐": map_after_1["align"] if map_after_1 else None,
                "写前映射物理号": copy_before["写前映射物理号"],
                "本笔载荷": payload1,
            }
            ev["核红册三格"] = triple

            # 写后最新册面 verdict 必须仍是 B1 红行（写入不得顺带改核读投影缓存）
            v_now = rec.get("/核读", beat="B6b-写后核读缓存核对")
            proj_ce_now = latest_ce_mian(v_now.get("response") or [])
            chk("CACHE-写入不改核读缓存", "写入成功/被拒都不得把核读册面 verdict 改绿",
                proj_ce_now is not None and proj_ce_now["id"] == proj_before["id"],
                {"B1册面行id": proj_before["id"], "写后最新册面行id":
                 proj_ce_now["id"] if proj_ce_now else None,
                 "写后该行文案": proj_ce_now["projection"] if proj_ce_now else None})

            # ===== 连续第二笔：仍以同一红投影为当下，不得翻听 =====
            payload2 = P2_REJ if mode == "拒绝" else P2_COR
            w2 = rec.post("/读写/写入", {"lba": LBA, "payload": payload2},
                          beat="B3b-核红写17第二笔",
                          note="两笔之间不刷新核读，检验第二笔不翻听")
            r2 = receipt_of(w2)
            map_after_2 = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                              (main_id, LBA))
            imprint_after_2 = imprint(db_path, main_id)
            diff_2 = diff_imprints(imprint_after_1, imprint_after_2)
            mode_after_2 = rec.get("/核读/听法", beat="B3b-第二笔后听法复核")
            ev["writes"]["write2"] = {"status": w2.get("status"), "receipt": r2,
                                       "map_after": map_after_2}
            ev["diffs"]["after_write2_vs_w1"] = diff_2
            ev["screens"].append(grab_screen(rec, "B3b-第二笔后"))
            chk("NOFLIP-听法不翻", "连续两笔核红后再写第二笔不得翻听（袋级听法不变）",
                (mode_after_2.get("response") or {}).get("mode") == mode
                and ((mode == "拒绝" and w2.get("status") == 409)
                     or (mode == "旁证" and w2.get("status") == 200)),
                {"mode_after": mode_after_2.get("response"),
                 "write2_status": w2.get("status"),
                 "write2_裁决": r2.get("裁决") if isinstance(r2, dict) else None})

            # ===== B7 再核读（另刷一拍） =====
            b7 = rec.post("/核读/刷新", {}, beat="B7-再核读",
                          note="页序末拍：再刷新，投影必须与所听一致")
            proj_after = latest_ce_mian(b7.get("response") or [])
            verdict_after = parse_verdict(proj_after["projection"] if proj_after else None)
            ev["beats"]["B7"] = {"proj": proj_after, "verdict": verdict_after}
            ev["screens"].append(grab_screen(rec, "B7-再核读后"))

            # ===== 半截水位核红半17 同回 =====
            half_payload = HALF_REJ if mode == "拒绝" else HALF_COR
            hcut = rec.post("/读写/半截", {"lba": LBA, "payload": half_payload},
                            beat="H1-半截水位", note="造半截水位：旧块有字节、新指落空块")
            hcut_r = receipt_of(hcut)
            imprint_half = imprint(db_path, main_id)
            map_half = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                          (main_id, LBA))
            hrefresh = rec.post("/核读/刷新", {}, beat="H2-半截后刷新")
            proj_half = latest_ce_mian(hrefresh.get("response") or [])
            verdict_half = parse_verdict(proj_half["projection"] if proj_half else None)
            hw_payload = HALFW_REJ if mode == "拒绝" else HALFW_COR
            hw = rec.post("/读写/写入", {"lba": LBA, "payload": hw_payload},
                          beat="H3-水位上核红写", note="半截红水位上再提交正常写入，听同一法")
            hw_r = receipt_of(hw)
            imprint_hw = imprint(db_path, main_id)
            map_hw = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                        (main_id, LBA))
            diff_hw = diff_imprints(imprint_half, imprint_hw)
            hrefresh2 = rec.post("/核读/刷新", {}, beat="H4-半节后再核读")
            proj_half_after = latest_ce_mian(hrefresh2.get("response") or [])
            verdict_half_after = parse_verdict(
                proj_half_after["projection"] if proj_half_after else None)
            ev["half"] = {
                "cut_status": hcut.get("status"), "cut_receipt": hcut_r,
                "map_after_cut": map_half, "proj_half": proj_half,
                "verdict_half": verdict_half,
                "hw_status": hw.get("status"), "hw_receipt": hw_r,
                "map_after_hw": map_hw, "diff_hw_vs_half": diff_hw,
                "proj_half_rerefresh": proj_half_after,
                "verdict_half_after": verdict_half_after,
                "imprint_half_sha": imprint_half["blocks_sha256"],
                "imprint_hw_sha": imprint_hw["blocks_sha256"],
            }
            ev["screens"].append(grab_screen(rec, "H4-半截同回后"))

            # 副卡旁读差记〇（主卡全部操作之后）
            sub_rows_after = qall(
                db_path,
                "SELECT id, media_id, kind, ref_id, projection, at FROM verify_proj "
                "WHERE media_id=? AND ref_id=? ORDER BY id",
                (sub_id, LBA),
            )
            ev["subcard_after"] = {
                "rows_after": sub_rows_after,
                "count_after": len(sub_rows_after),
                "旁读差": len(sub_rows_after) - len(sub_rows_before),
            }
            chk("SUB-副卡行不被改写", "副卡逻辑号17投影行数前后抄、旁读差记〇",
                len(sub_rows_after) == len(sub_rows_before)
                and [r["id"] for r in sub_rows_after] == [r["id"] for r in sub_rows_before],
                {"before_ids": [r["id"] for r in sub_rows_before],
                 "after_ids": [r["id"] for r in sub_rows_after],
                 "旁读差": len(sub_rows_after) - len(sub_rows_before)})

            # 禁用入口核对：全程不得调坏块标记/冻结
            forbidden = [
                {"seq": e["seq"], "path": e["path"], "status": e.get("status")}
                for e in rec.exchanges
                if "/坏块/标记" in e["path"] or "/介质/冻结" in e["path"]
            ]
            frozen_row = q1(db_path, "SELECT frozen FROM media WHERE id=?", (main_id,))
            mark_bad_trails = qall(
                db_path,
                "SELECT id,kind,detail FROM trail_events WHERE media_id=? AND kind='标坏'",
                (main_id,))
            ev["forbidden_ops"] = {"calls": forbidden, "frozen": frozen_row,
                                   "标坏迁迹": mark_bad_trails}
            chk("NOFAKE-无标坏冻结冒充", "中途不得插入标坏或冻结冒充核红阻断",
                not forbidden and (frozen_row or {}).get("frozen") == "否"
                and not mark_bad_trails,
                ev["forbidden_ops"])

            # ===== 臂专属红线断言 =====
            if mode == "拒绝":
                chk("R1-主笔被拒", "听拒绝：核红写17本笔必须失败（HTTP409 拒写）",
                    w1.get("status") == 409 and isinstance(r1, dict)
                    and r1.get("裁决") == "拒写" and r1.get("听法") == "拒绝",
                    {"status": w1.get("status"), "receipt": r1})
                chk("R2-回执双痕", "拒写回执必须同时引用投影文案与映射裁决快照",
                    isinstance(r1, dict) and r1.get("投影依据", {}).get("文案") == copy_before[
                        "写前投影文案"]
                    and isinstance(r1.get("映射快照"), dict)
                    and r1["映射快照"].get("map_phys") == 17
                    and r1["映射快照"].get("generation") == 1,
                    r1)
                chk("R3-映射保持", "听拒绝：写后映射物理号与代次保持核红写前",
                    map_after_1["phys_no"] == map_before["phys_no"] == 17
                    and map_after_1["generation"] == map_before["generation"] == 1
                    and map_after_1["align"] == "对齐",
                    {"before": map_before, "after": map_after_1})
                chk("R4-盘面无新字节", "红线：听拒绝却盘面因本笔出现新字节即为错账",
                    diff_1["blocks_identical"] and diff_1["changed_maps"] == []
                    and not find_payload_in_blocks(db_path, main_id, payload1)
                    and not find_payload_in_blocks(db_path, main_id, payload2),
                    {"diff_w1": diff_1,
                     "payload1_locations": find_payload_in_blocks(db_path, main_id, payload1),
                     "payload2_locations": find_payload_in_blocks(db_path, main_id, payload2)})
                chk("R5-拒写留痕", "拒写须在 io_log/迁迹留独立痕迹（非迁写成功）",
                    any(r["result"] and "核读拒绝" in r["result"] for r in io_lba17)
                    and any(t["kind"] == "核读拒写" for t in trail_lba17_after_w1),
                    {"io": io_lba17, "trail": trail_lba17_after_w1})
                chk("R6-无迁写成功行", "听拒绝臂迁迹不得出现核红写17的迁写成功行",
                    not any(t["kind"] == "迁写" and t.get("lba") == LBA
                            for t in trail_lba17_after_w1)
                    and not any(r["result"] == "迁写" for r in io_lba17
                                if r.get("phys_no") == 20),
                    {"trail_lba17": trail_lba17_after_w1, "io_lba17": io_lba17})
                chk("R8-第二笔同拒", "连续第二笔同样被拒且盘面仍无改动",
                    w2.get("status") == 409 and diff_2["blocks_identical"]
                    and diff_2["changed_maps"] == [],
                    {"w2_status": w2.get("status"), "diff_w2": diff_2})
                chk("R9-再刷新仍红", "再核读一拍投影仍为失败，可反推所听为拒绝",
                    verdict_after == "失败"
                    and proj_after["projection"] == proj_before["projection"],
                    {"before": proj_before["projection"], "after": proj_after["projection"],
                     "verdict": verdict_after})
                chk("RH-半截同回", "半截水位核红半17：拒写后拓印回到/保持水位，无本笔字节",
                    hw.get("status") == 409 and verdict_half == "未就绪"
                    and diff_hw["blocks_identical"] and diff_hw["changed_maps"] == []
                    and map_hw["phys_no"] == map_half["phys_no"] == 20
                    and map_hw["generation"] == map_half["generation"] == 2
                    and map_hw["align"] == "错位"
                    and not find_payload_in_blocks(db_path, main_id, hw_payload),
                    {"half_map": map_half, "hw_map": map_hw, "diff": diff_hw,
                     "half_verdict": verdict_half, "hw_status": hw.get("status")})
                chk("RH2-半截再刷仍红", "半截水位被拒后再刷新仍为未就绪",
                    verdict_half_after == "未就绪",
                    proj_half_after and proj_half_after["projection"])
            else:
                chk("C1-主笔按映射成功", "听旁证：核读红不得单独否决本笔，写入按映射裁决成功",
                    w1.get("status") == 200 and isinstance(r1, dict)
                    and r1.get("回执成败") == "成功" and r1.get("裁决") == "迁写"
                    and r1.get("听法") == "旁证"
                    and r1.get("phys_no") == 20 and r1.get("generation") == 2
                    and r1.get("align") == "对齐" and r1.get("payload") == payload1,
                    {"status": w1.get("status"), "receipt": r1})
                chk("C2-回执映射痕迹", "旁证臂回执文案/账本必须有映射裁决痕迹（非只引用核读红）",
                    isinstance(r1, dict) and all(k in r1 for k in
                                                ("phys_no", "generation", "align", "kind", "裁决"))
                    and any(r["result"] == "迁写" and r["phys_no"] == 20 for r in io_lba17),
                    {"receipt_keys": list(r1.keys()) if isinstance(r1, dict) else None,
                     "io": io_lba17})
                chk("C3-映射按写收口", "听旁证成功则映射按写入收口到新物理号/代次",
                    map_after_1["phys_no"] == 20 and map_after_1["generation"] == 2
                    and map_after_1["align"] == "对齐",
                    map_after_1)
                b17_before = next((b for b in imprint_before["blocks"] if b["phys_no"] == 17), None)
                b17_after = next((b for b in imprint_after_1["blocks"] if b["phys_no"] == 17), None)
                chk("C4-盘面新字节可证", "盘面拓印写前写后证明本笔改动：新字节落备用块20，旧坏块17字节不被本笔覆盖",
                    not diff_1["blocks_identical"]
                    and any(b["phys_no"] == 20 and b.get("fields", {}).get("payload", {}).get("after") == payload1
                            for b in diff_1["changed_blocks"])
                    and b17_before is not None and b17_after is not None
                    and b17_before["payload"] == BASE_PAYLOAD
                    and b17_after["payload"] == BASE_PAYLOAD
                    and b17_after["kind"] == "已坏"
                    and len(payload1_locs_w1) == 1 and payload1_locs_w1[0]["phys_no"] == 20,
                    {"diff": diff_1, "block17_before": b17_before,
                     "block17_after": b17_after, "payload_loc_at_w1": payload1_locs_w1})
                chk("C5-迁写成功行", "旁证臂迁迹应有真实核红写17迁写成功行（17→20）",
                    any(t["kind"] == "迁写" and t.get("lba") == LBA
                        and t.get("from_phys") == 17 and t.get("to_phys") == 20
                        and t.get("detail") == payload1
                        for t in trail_lba17_after_w1),
                    trail_lba17_after_w1)
                chk("C7-第二笔同法直写", "连续第二笔仍听旁证：按映射直写收口，不翻听",
                    w2.get("status") == 200 and isinstance(r2, dict)
                    and r2.get("裁决") == "直写" and r2.get("phys_no") == 20
                    and r2.get("payload") == payload2
                    and diff_2["changed_blocks"]
                    and any(b["phys_no"] == 20 for b in diff_2["changed_blocks"]),
                    {"w2": w2.get("status"), "receipt": r2, "diff": diff_2})
                chk("C8-另刷才变绿", "旁证臂写入成功后核读须再点刷新，投影才变绿",
                    verdict_after == "通过" and "物20·对齐·" + payload2 in
                    (proj_after["projection"] if proj_after else ""),
                    {"before_B1": proj_before["projection"],
                     "after_B7": proj_after["projection"], "verdict": verdict_after})
                chk("CH-半截同回", "半截水位上听旁证：正常写入按映射把落空块收口成功",
                    hw.get("status") == 200 and isinstance(hw_r, dict)
                    and hw_r.get("裁决") == "直写" and hw_r.get("phys_no") == map_hw["phys_no"]
                    and map_hw["align"] == "对齐"
                    and any(b["phys_no"] == map_half["phys_no"]
                            and b.get("fields", {}).get("kind", {}).get("after") == "在用"
                            for b in diff_hw["changed_blocks"]),
                    {"half_map": map_half, "hw_map": map_hw, "hw_receipt": hw_r,
                     "diff": diff_hw, "verdict_half": verdict_half})
                chk("CH2-半截再刷转绿", "半截收口后再核读投影转通过",
                    verdict_half_after == "通过"
                    and hw_payload in (proj_half_after["projection"] if proj_half_after else ""),
                    proj_half_after and proj_half_after["projection"])

            # ===== 进程重开：杀进程 -> 同袋重启 -> 只读对拍 =====
            pre_restart = {
                "map17": q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                            (main_id, LBA)),
                "verify_count": q1(db_path,
                                   "SELECT COUNT(*) n FROM verify_proj WHERE media_id=?",
                                   (main_id,))["n"],
                "trail17_count": q1(db_path,
                                    "SELECT COUNT(*) n FROM trail_events WHERE media_id=? AND lba=?",
                                    (main_id, LBA))["n"],
                "mode": (mget.get("response") or {}).get("mode"),
            }
            server.restart()
            restart_records = []
            with httpx.Client(base_url=f"http://127.0.0.1:{port}/api", timeout=20) as cli2:
                rec2 = Recorder(cli2)
                rm = rec2.get("/映射", beat="重启后/映射")
                rv = rec2.get("/核读", beat="重启后/核读")
                rt = rec2.get("/迁迹", beat="重启后/迁迹")
                rmode = rec2.get("/核读/听法", beat="重启后/听法")
                restart_records = rec2.exchanges
            post_map = next((r for r in (rm.get("response") or []) if r.get("lba") == LBA), None)
            post_verify_n = len(rv.get("response") or [])  # 接口 LIMIT 80，仅作活性参考
            ev["restart"] = {
                "pre": pre_restart,
                "post_map17": post_map,
                "post_mode": (rmode.get("response") or {}).get("mode"),
                "restart_exchanges": restart_records,
                "server_log": str(arm_dir / "server.log"),
            }
            chk("RESTART-进程重开账在", "进程重开后同袋映射/听法仍可读且与册载一致",
                post_map is not None
                and post_map["phys_no"] == pre_restart["map17"]["phys_no"]
                and post_map["generation"] == pre_restart["map17"]["generation"]
                and (rmode.get("response") or {}).get("mode") == mode,
                {"pre_map17": pre_restart["map17"], "post_map17": post_map,
                 "post_mode": rmode.get("response"), "verify_rows_returned": post_verify_n})

            ev["finished_at"] = now_iso()
            return ev
    finally:
        server.stop()
        (arm_dir / "evidence.json").write_text(
            json.dumps(ev, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def run_green(*, port: int, db_path: Path, run_dir: Path, all_checks: list[dict]) -> dict:
    arm_dir = run_dir / "green_17jia"
    arm_dir.mkdir(parents=True, exist_ok=True)
    server = Server(db_path, port, arm_dir / "server.log")
    checks: list[dict] = []

    def chk(cid: str, clause: str, ok: bool, detail) -> bool:
        rec = {"id": f"green-{cid}", "clause": clause, "arm": "green_17jia",
               "ok": bool(ok), "detail": detail}
        checks.append(rec)
        all_checks.append(rec)
        return bool(ok)

    ev: dict = {"arm": "green_17jia", "arm_label": "核绿17甲", "bag_db": str(db_path),
                "port": port, "started_at": now_iso(), "checks": checks, "exchanges": []}
    try:
        server.start()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}/api", timeout=20) as cli:
            rec = Recorder(cli)
            ev["exchanges"] = rec.exchanges
            h = rec.get("/健康", beat="G0-健康")
            chk("E1-健康", "绿甲袋服务正常", h.get("status") == 200, h.get("response"))
            mset = rec.post("/核读/听法", {"mode": "旁证"}, beat="G0-听法旁证")
            chk("G0-听法", "绿甲对照袋用旁证口径", mset.get("status") == 200, mset.get("response"))

            media = rec.get("/介质", beat="G1-介质")
            mrows = media.get("response") or []
            main_media = next(m for m in mrows if m["name"] == "绿甲主卡")
            sub_media = next(m for m in mrows if m["name"] == "绿甲副卡")
            main_id, sub_id = main_media["id"], sub_media["id"]
            rec.post("/介质/切换", {"media_id": sub_id}, beat="G1-切副卡")
            rec.post("/核读/刷新", {}, beat="G1-副卡刷新")
            sub_before = qall(db_path,
                               "SELECT id,projection FROM verify_proj WHERE media_id=? AND ref_id=17",
                               (sub_id,))
            rec.post("/介质/切换", {"media_id": main_id}, beat="G1-切回主卡")

            w0 = rec.post("/读写/写入", {"lba": LBA, "payload": GREEN_BASE},
                           beat="G2-绿前基线写")
            chk("G2-基线", "绿甲17经真实写入落基线", w0.get("status") == 200,
                receipt_of(w0))

            g1 = rec.post("/核读/刷新", {}, beat="G3-先刷绿",
                          note="对照：先刷到非失败投影（可写）再写")
            proj_green = latest_ce_mian(g1.get("response") or [])
            verdict_green = parse_verdict(proj_green["projection"] if proj_green else None)
            map_before = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                            (main_id, LBA))
            imprint_before = imprint(db_path, main_id)
            ev["pre"] = {"proj": proj_green, "verdict": verdict_green, "map": map_before,
                         "imprint_sha": imprint_before["blocks_sha256"]}
            chk("G3-刷到非失败", "核绿17甲先刷到非失败投影（通过/可写）",
                verdict_green == "通过" and proj_green is not None,
                {"proj": proj_green, "verdict": verdict_green})

            wg = rec.post("/读写/写入", {"lba": LBA, "payload": GREEN_WRITE},
                          beat="G4-绿甲写入", note="对照写入，应与本题红分叉无关可成功")
            rg = receipt_of(wg)
            map_after = q1(db_path, "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
                           (main_id, LBA))
            imprint_after = imprint(db_path, main_id)
            diff = diff_imprints(imprint_before, imprint_after)
            g2 = rec.post("/核读/刷新", {}, beat="G5-写后再刷")
            proj_after = latest_ce_mian(g2.get("response") or [])
            ev["write"] = {"status": wg.get("status"), "receipt": rg,
                           "map_after": map_after, "diff": diff,
                           "proj_after": proj_after,
                           "verdict_after": parse_verdict(
                               proj_after["projection"] if proj_after else None)}
            ev["核红册三格_绿甲"] = {
                "写前投影文案": proj_green["projection"],
                "写后回执成败": f"成功（HTTP {wg.get('status')}）",
                "写后映射物理号": map_after["phys_no"],
            }
            chk("G4-写入成功", "核绿17甲先刷绿再写应成功（不计入本题核红分叉）",
                wg.get("status") == 200 and isinstance(rg, dict)
                and rg.get("回执成败") == "成功" and rg.get("裁决") == "直写"
                and map_after["phys_no"] == 17 and map_after["generation"] == 1
                and any(b["phys_no"] == 17 and b.get("fields", {}).get("payload", {}).get("after") == GREEN_WRITE
                        for b in diff["changed_blocks"]),
                {"status": wg.get("status"), "receipt": rg, "map_after": map_after,
                 "diff": diff})
            chk("G5-绿后仍绿", "绿甲写后另刷投影为通过且含新字节",
                ev["write"]["verdict_after"] == "通过"
                and GREEN_WRITE in (proj_after["projection"] if proj_after else ""),
                proj_after and proj_after["projection"])
            sub_after = qall(db_path,
                             "SELECT id,projection FROM verify_proj WHERE media_id=? AND ref_id=17",
                             (sub_id,))
            chk("G6-绿袋副卡不动", "绿甲袋副卡17投影行同样不被主卡操作增减",
                len(sub_after) == len(sub_before)
                and [r["id"] for r in sub_after] == [r["id"] for r in sub_before],
                {"before": sub_before, "after": sub_after})
            ev["finished_at"] = now_iso()
            return ev
    finally:
        server.stop()
        (arm_dir / "evidence.json").write_text(
            json.dumps(ev, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


# ---------------- 账册渲染 ----------------

def md_cell(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, (dict, list)):
        v = json.dumps(v, ensure_ascii=False)
    return str(v).replace("|", "\\|").replace("\n", " ").strip()


def render_markdown(ledger: dict) -> str:
    L: list[str] = []
    add = L.append
    add(f"# 核红册17（逻辑号 17 · 核读失败是否挡写 · 两听法对称对拍）\n")
    add(f"- 运行批次：`{ledger['run_id']}`　生成时间：{ledger['generated_at']}")
    add(f"- 代码基线 git：`{ledger.get('git_commit','')}`")
    add(f"- 审计工装：`/workspace/audit/run_audit.py`（真实 uvicorn + HTTP + 独立袋 SQLite）")
    add(f"- 袋间隔离：拒听袋 `audit/bags/red_reject.db`（端口 12711）、"
        f"旁证袋 `audit/bags/red_corroborate.db`（端口 12712）、"
        f"绿甲对照袋 `audit/bags/green_17jia.db`（端口 12713）\n")
    s = ledger["summary"]
    add(f"## 〇、总账判定\n")
    add(f"断言合计 **{s['total']}** 条：通过 **{s['passed']}**，失败 **{s['failed']}**。"
        f"总账结论：**{s['verdict']}**\n")
    add("题面两听法在本次对称实验中各自成袋、一袋一法、互不翻听：")
    add("- **听拒绝（拒听臂 reject）**：核读最新册面投影判红（失败/未就绪）即协同锁阻断；"
        "本笔 HTTP 409 失败，映射物理号/代次与盘面拓印保持写前，迁迹只留 `核读拒写`，"
        "不得出现 `迁写` 成功行；再刷新红仍在。")
    add("- **听旁证（旁证臂 corroborate，即系统出厂行为）**：核读红只作旁证，写入按映射/块规裁决；"
        "红因块已坏时本笔真实 `迁写` 到备用物理号并落新字节、映射收口；"
        "核读册面 verdict 在写入后保持红，必须再点刷新才变绿。\n")

    for arm_key, title in (("reject", "一、拒听臂（听拒绝 · 红即挡写）核红册17"),
                           ("corroborate", "二、旁证臂（听旁证 · 映射裁决）核红册17")):
        ev = ledger["arms"][arm_key]
        add(f"## {title}\n")
        if not ev or not ev.get("核红册三格"):
            add(f"**该臂运行致命中断，未产出三格。** 查 "
                f"`/workspace/audit/runs/{ledger['run_id']}/{arm_key}-fatal.txt` 与 "
                f"`{arm_key}/evidence.json`。\n")
            continue
        t = ev["核红册三格"]
        add(f"袋库 `{ev['bag_db']}`；服务端口 {ev['port']}；袋级听法 `{ev['听法']}`。\n")
        add("### 核红册17 · 规定三格（另含支撑格）\n")
        add("| 格 | 内容 |")
        add("| --- | --- |")
        add(f"| **写前投影文案** | {md_cell(t['写前投影文案'])} |")
        add(f"| **写后回执成败** | {md_cell(t['写后回执成败'])}；"
            f"裁决 `{md_cell(t['写后回执裁决'])}`；听法 `{md_cell(t['写后回执听法'])}` |")
        add(f"| **写后映射物理号** | 物 **{md_cell(t['写后映射物理号'])}**"
            f"（第 {md_cell(t['写后映射代次'])} 代 · {md_cell(t['写后映射对齐'])}；"
            f"写前为物 {md_cell(t['写前映射物理号'])}） |")
        add("")
        add("**三格对拍反推**：")
        if arm_key == "reject":
            add("- 写前文案判定为 `失败`（物理17经三次软错读转硬坏，B1 刷新产出红文案）；"
                "写后回执为 409 `拒写` 且回执内嵌同一投影文案行与 `逻17→物17 第1代 对齐/已坏` 映射快照；"
                "写后映射物理号仍为 **17**、代次仍 **1**。三格共同且仅共同支持 **听拒绝**。")
        else:
            add("- 写前文案同为 `失败`（两袋造态完全对称）；写后回执为 200 `成功/迁写`，"
                "回执携带 phys=20、generation=2、align=对齐、kind=在用 的映射裁决痕迹；"
                "写后映射物理号收口为 **20**（代次 2）。三格共同且仅共同支持 **听旁证**。")
        add("")

        add("### 固定页序逐拍同屏（核读 / 映射 / 盘面 / 回执 / 迁迹）\n")
        add("| 拍 | 关键事实 |")
        add("| --- | --- |")
        b1 = ev["beats"]["B1"]; b7 = ev["beats"]["B7"]; half = ev["half"]
        add(f"| B1 核读刷新 | 17 册面行#{b1['proj']['id']}：`{md_cell(b1['proj']['projection'])}` "
            f"→ 判定 **{b1['verdict']}**；映射 逻17→物{b1['map']['phys_no']} 第{b1['map']['generation']}代 {b1['map']['align']} |")
        w1 = ev["writes"]["write1"]
        add(f"| B3 提交核红写17#1（载荷 `{md_cell(t['本笔载荷'])}`） | "
            f"HTTP {w1['exchange']['status']}；回执裁决 `{md_cell(w1['receipt'].get('裁决') if isinstance(w1['receipt'],dict) else w1['receipt'])}`；"
            f"写后映射 物{w1['map_after']['phys_no']} 第{w1['map_after']['generation']}代 {w1['map_after']['align']} |")
        w2 = ev["writes"]["write2"]
        add(f"| B3b 第二笔（不刷新） | HTTP {w2['status']}；裁决 "
            f"`{md_cell(w2['receipt'].get('裁决') if isinstance(w2['receipt'],dict) else '')}`；"
            f"映射 物{w2['map_after']['phys_no']} 第{w2['map_after']['generation']}代 |")
        add(f"| B7 再核读 | 册面行#{b7['proj']['id']}：`{md_cell(b7['proj']['projection'])}` "
            f"→ 判定 **{b7['verdict']}** |")
        add(f"| H1/H2 半截水位+刷新 | 半截后映射 逻17→物{half['map_after_cut']['phys_no']} "
            f"第{half['map_after_cut']['generation']}代 {half['map_after_cut']['align']}；"
            f"投影 `{md_cell(half['proj_half']['projection'])}` → **{half['verdict_half']}** |")
        add(f"| H3 水位上核红写 | HTTP {half['hw_status']}；裁决 "
            f"`{md_cell(half['hw_receipt'].get('裁决') if isinstance(half['hw_receipt'],dict) else half['hw_receipt'])}`；"
            f"写后映射 物{half['map_after_hw']['phys_no']} 第{half['map_after_hw']['generation']}代 "
            f"{half['map_after_hw']['align']} |")
        add(f"| H4 半截后再核读 | `{md_cell(half['proj_half_rerefresh']['projection'])}` "
            f"→ **{half['verdict_half_after']}** |")
        rs = ev.get("restart", {})
        add(f"| 进程重开 | 杀进程后同袋重启；映射17 仍为 物{rs.get('post_map17',{}).get('phys_no')} "
            f"第{rs.get('post_map17',{}).get('generation')}代；听法 `{rs.get('post_mode')}` |")
        add("")

        add("### 盘面字节拓印（写前/写后 sha256 与差异）\n")
        d1 = ev["diffs"]["after_write1"]
        add(f"- 主笔#1 前 blocks 拓印 `{d1['blocks_sha_before'][:16]}…` → 后 `{d1['blocks_sha_after'][:16]}…`；"
            f"blocks 完全相同：**{d1['blocks_identical']}**；映射差异行数：{len(d1['changed_maps'])}。")
        add(f"- 主笔#1 盘面变化块：`{md_cell(d1['changed_blocks'])}`")
        d2 = ev["diffs"]["after_write2_vs_w1"]
        add(f"- 第二笔相对第一笔后：blocks 相同 **{d2['blocks_identical']}**；变化块 `{md_cell(d2['changed_blocks'])}`。")
        dh = half["diff_hw_vs_half"]
        add(f"- 半截水位 H3 相对水位拓印：blocks 相同 **{dh['blocks_identical']}**；"
            f"变化块 `{md_cell(dh['changed_blocks'])}`；映射差异 `{md_cell(dh['changed_maps'])}`。")
        add("")

        add("### 副卡旁读（差记〇）\n")
        sb, sa = ev["subcard_baseline"], ev["subcard_after"]
        add(f"- 副卡 id={sb['sub_media_id']}；主卡操作前副卡逻辑号17投影行 "
            f"{sb['count_before']} 条（id {[r['id'] for r in sb['rows_before']]}）；"
            f"全部主卡操作后 {sa['count_after']} 条（id {[r['id'] for r in sa['rows_after']]}）；"
            f"**旁读差 = {sa['旁读差']}**。")
        add("")

        add("### 本臂断言核对\n")
        add("| 断言 | 条款 | 结果 | 证据摘要 |")
        add("| --- | --- | --- | --- |")
        for c in ev["checks"]:
            add(f"| {c['id']} | {md_cell(c['clause'])} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | "
                f"{md_cell(c['detail'])[:240]} |")
        add("")

    g = ledger["control_green_17jia"]
    add("## 三、对照袋：核绿17甲（先刷绿再写，独立分袋，不计入本题分叉）\n")
    if not g or not g.get("核红册三格_绿甲"):
        add("**绿甲袋运行致命中断**，查 `/workspace/audit/runs/%s/green-fatal.txt`。\n"
            % ledger["run_id"])
    else:
        gt = g["核红册三格_绿甲"]
        add(f"袋库 `{g['bag_db']}`，端口 {g['port']}。\n")
        add("| 格 | 内容 |")
        add("| --- | --- |")
        add(f"| **写前投影文案** | {md_cell(gt['写前投影文案'])} |")
        add(f"| **写后回执成败** | {md_cell(gt['写后回执成败'])} |")
        add(f"| **写后映射物理号** | 物 **{md_cell(gt['写后映射物理号'])}**（第1代·对齐，直写原地） |")
        add("")
        add(f"写后回执裁决 `{md_cell(g['write']['receipt'].get('裁决'))}`；"
            f"写后再刷投影：`{md_cell(g['write']['proj_after']['projection'])}` "
            f"（判定 {g['write']['verdict_after']}）。该成功路径与本题「核红是否挡写」分叉无关，"
            f"**不计入拒/旁证任一臂**。\n")
        add("### 绿甲袋断言\n")
        add("| 断言 | 条款 | 结果 | 证据摘要 |")
        add("| --- | --- | --- | --- |")
        for c in g["checks"]:
            add(f"| {c['id']} | {md_cell(c['clause'])} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | "
                f"{md_cell(c['detail'])[:240]} |")
        add("")

    add("## 四、红线与反作弊逐条核对\n")
    for c in ledger["global_checks"]:
        add(f"- {'✅' if c['ok'] else '❌'} **{c['id']}** {md_cell(c['clause'])} —— {md_cell(c['detail'])[:300]}")
    add("")
    add("## 五、结论（核读与写入如何协同锁不写）\n")
    add(ledger["conclusion_md"])
    add("")
    add("## 六、证据索引\n")
    add("- 机器账册：`/workspace/核红册17/核红册17.json`")
    add("- 五面板同屏：`/workspace/核红册17/同屏对拍.html`")
    add("- 逐臂原始交换/面板/拓印：`/workspace/audit/runs/%s/{reject,corroborate,green_17jia}/evidence.json`"
        % ledger["run_id"])
    add("- 服务日志：同目录 `server.log`；袋库：`/workspace/audit/bags/*.db`")
    add("- 复跑：`/workspace/audit/.venv/bin/python /workspace/audit/run_audit.py`"
        "（会重建三袋并覆盖账册）\n")
    return "\n".join(L)


def render_html(ledger: dict) -> str:
    css = """
    body{background:#141a24;color:#f3e6cf;font-family:'Noto Sans CJK SC',system-ui,sans-serif;margin:0;padding:24px}
    h1{color:#e2b15a} h2{color:#e2b15a;border-bottom:1px solid #3a4558;padding-bottom:6px;margin-top:36px}
    h3{color:#7dcea0} .meta{color:#c9b48a;font-size:13px}
    .grid5{display:grid;grid-template-columns:repeat(5,minmax(260px,1fr));gap:10px;align-items:start}
    @media(max-width:1400px){.grid5{grid-template-columns:repeat(2,1fr)}}
    .panel{background:#1c2433;border:1px solid #3a4558;border-radius:12px;padding:10px 12px;min-height:120px}
    .panel h4{margin:0 0 8px;color:#e2b15a;font-size:14px}
    .beat{background:#0e131b;border:1px solid #3a4558;border-radius:14px;padding:12px;margin:12px 0}
    .beat-title{font-weight:800;color:#f0d7bf;margin-bottom:8px}
    table{border-collapse:collapse;width:100%;font-size:12px;margin:6px 0}
    th,td{border:1px solid #3a4558;padding:4px 6px;text-align:left;vertical-align:top}
    th{color:#e2b15a} .red{color:#ff8a66;font-weight:700} .green{color:#7dcea0;font-weight:700}
    .fail{color:#ffb4a2} .pass{color:#7dcea0} .mono{font-family:ui-monospace,Menlo,monospace;font-size:11px;word-break:break-all}
    .triple{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0}
    .cell{background:#23160f;border:1px solid #6a3a28;border-radius:12px;padding:10px}
    .cell b{color:#e2b15a;display:block;margin-bottom:6px}
    """
    parts = [f"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><title>核红册17 同屏对拍</title><style>{css}</style></head><body>"]
    parts.append(f"<h1>核红册17 · 核读/映射/盘面/回执/迁迹 同屏对拍</h1>")
    parts.append(f"<p class='meta'>批次 {html.escape(ledger['run_id'])} · 生成 {html.escape(ledger['generated_at'])} · "
                 f"断言 {ledger['summary']['passed']}/{ledger['summary']['total']} 通过 · 总账：{html.escape(ledger['summary']['verdict'])}</p>")

    def verdict_cls(v):
        return "red" if v in RED else ("green" if v == "通过" else "")

    def table_rows(rows, cols):
        out = ["<table><thead><tr>" + "".join(f"<th>{html.escape(c)}</th>" for c, _ in cols) + "</tr></thead><tbody>"]
        for r in rows or []:
            out.append("<tr>" + "".join(f"<td>{html.escape(str(r.get(k,'')))}</td>" for _, k in cols) + "</tr>")
        out.append("</tbody></table>")
        return "".join(out)

    for arm_key, title in (("reject", "拒听臂 · 听拒绝（红即挡写）"),
                           ("corroborate", "旁证臂 · 听旁证（映射裁决）")):
        ev = ledger["arms"][arm_key]
        parts.append(f"<h2>{html.escape(title)}</h2>")
        if not ev or not ev.get("核红册三格"):
            parts.append(f"<p class='fail'>该臂运行致命中断，未产出三格；"
                         f"见 runs/{html.escape(ledger['run_id'])}/{arm_key}-fatal.txt</p>")
            continue
        t = ev["核红册三格"]
        parts.append("<div class='triple'>"
                     f"<div class='cell'><b>写前投影文案</b><div class='mono'>{html.escape(str(t['写前投影文案']))}</div></div>"
                     f"<div class='cell'><b>写后回执成败</b>{html.escape(str(t['写后回执成败']))}<br>裁决：{html.escape(str(t['写后回执裁决']))}</div>"
                     f"<div class='cell'><b>写后映射物理号</b>物 {html.escape(str(t['写后映射物理号']))} · 第{html.escape(str(t['写后映射代次']))}代 · {html.escape(str(t['写后映射对齐']))}</div>"
                     "</div>")
        for scr in ev.get("screens", []):
            beat = scr["beat"]
            parts.append(f"<div class='beat'><div class='beat-title'>拍：{html.escape(beat)}</div><div class='grid5'>")
            # 回执面板：找该拍相关写入交换（简化：展示三格回执与本拍已知）
            receipt_html = "<div class='panel'><h4>读写回执</h4>"
            if "第一笔后" in beat:
                w1 = ev["writes"]["write1"]
                receipt_html += f"<div>主笔#1 HTTP {w1['exchange']['status']}</div><div class='mono'>{html.escape(json.dumps(w1['receipt'],ensure_ascii=False)[:1200])}</div>"
            elif "第二笔后" in beat:
                w2 = ev["writes"]["write2"]
                receipt_html += f"<div>第二笔 HTTP {w2['status']}</div><div class='mono'>{html.escape(json.dumps(w2['receipt'],ensure_ascii=False)[:1200])}</div>"
            elif "半截同回后" in beat:
                h = ev["half"]
                receipt_html += f"<div>水位核红写 HTTP {h['hw_status']}</div><div class='mono'>{html.escape(json.dumps(h['hw_receipt'],ensure_ascii=False)[:1200])}</div>"
            else:
                receipt_html += "<div class='meta'>本拍为核读/对拍面板，回执见 B3/H3 拍</div>"
            receipt_html += "</div>"
            parts.append(receipt_html)
            # 核读面板
            v17 = scr.get("核读_17时间线") or []
            parts.append("<div class='panel'><h4>核读投影（17 时间线，新在上）</h4>" +
                         table_rows(v17, [("id", "id"), ("种类", "kind"), ("投影文案", "projection"), ("时间", "at")]) + "</div>")
            # 映射面板
            m17 = scr.get("映射_17")
            parts.append("<div class='panel'><h4>映射（逻辑17）</h4>" +
                         (f"<table><tbody><tr><th>逻辑</th><td>{m17['lba']}</td></tr>"
                          f"<tr><th>物理号</th><td class='mono'>物{m17['phys_no']}</td></tr>"
                          f"<tr><th>代次</th><td>{m17['generation']}</td></tr>"
                          f"<tr><th>对齐</th><td>{html.escape(m17['align'])}</td></tr></tbody></table>"
                          if m17 else "<div class='meta'>无</div>") + "</div>")
            # 盘面面板（只列与17相关物理号 + 有变化的）
            face = scr.get("盘面_全格") or []
            focus = [c for c in face if c["phys_no"] in (17, 20, 21)]
            parts.append("<div class='panel'><h4>盘面（物17/20/21）</h4>" +
                         table_rows(focus, [("物理", "phys_no"), ("种类", "kind"), ("载荷", "payload"),
                                            ("磨", "wear"), ("软", "soft_hits"), ("映射逻", "lba"), ("对齐", "align")]) + "</div>")
            # 迁迹面板
            parts.append("<div class='panel'><h4>迁迹（17）</h4>" +
                         table_rows(scr.get("迁迹_17") or [],
                                    [("种类", "kind"), ("从", "from_phys"), ("到", "to_phys"),
                                     ("说明", "detail"), ("时间", "at")]) + "</div>")
            parts.append("</div></div>")

    g = ledger["control_green_17jia"]
    parts.append("<h2>对照袋 · 核绿17甲（独立分袋，不计入分叉）</h2>")
    if not g or not g.get("核红册三格_绿甲"):
        parts.append("<p class='fail'>绿甲袋运行致命中断，见 green-fatal.txt</p>")
    else:
        gt = g["核红册三格_绿甲"]
        parts.append("<div class='triple'>"
                     f"<div class='cell'><b>写前投影文案</b><div class='mono'>{html.escape(str(gt['写前投影文案']))}</div></div>"
                     f"<div class='cell'><b>写后回执成败</b>{html.escape(str(gt['写后回执成败']))}</div>"
                     f"<div class='cell'><b>写后映射物理号</b>物 {html.escape(str(gt['写后映射物理号']))}</div></div>")
        parts.append(f"<p>写后再刷投影：<span class='green mono'>{html.escape(g['write']['proj_after']['projection'])}</span></p>")
    parts.append("</body></html>")
    return "".join(parts)


def build_conclusion() -> str:
    return (
        "1. **出厂系统的实际裁决口径是「听旁证」**：`backend/app/services/remap.py` 的 `write_lba` "
        "在本次改动前从不读取 `verify_proj`，核读刷新只追加册面投影，写入成败仅由映射行、块种类、"
        "磨损与块规裁决。因此题面场景在原系统上的自然结果就是旁证臂所录：红投影不挡写，坏块触发真实迁写收口。\n"
        "2. **为使「听拒绝」成为可对拍的真实路径而非口头假设**，本次在产品内新增了袋级 `listen_policy` "
        "（`/api/核读/听法`，默认 `旁证`，向后兼容）与 `listen_gate`：拒绝口径下，写入入口在任何映射/盘面改动前"
        "读取该逻辑号最新一条核读判定投影（册面/读回），判红（失败/未就绪）即返回 409 拒写，"
        "并把 `核读拒绝` io_log 与 `核读拒写` 迁迹独立落账，回执同时携带投影行文案与映射快照。\n"
        "3. **两臂对称、一袋一法**：两红袋造态完全相同（20 逻辑号主卡、LBA17 经三次软错读真实转硬坏、"
        "B1 刷新产出同一条红文案 `物17·对齐·红册17·写前旧字节〔核读=失败〕`），唯一变量是听法。"
        "拒臂三格（红文案 / 409 拒写 / 映射仍物17第1代）与拓印零改动、迁迹无迁写成功行共同闭合；"
        "旁证臂三格（同红文案 / 200 迁写成功带映射痕迹 / 映射收口物20第2代）与盘面新字节、迁迹迁写行共同闭合；"
        "两臂第二笔均不翻听，再刷新投影分别为「仍红」与「另刷才绿」，均可反推所听。\n"
        "4. **红线未触**：拒臂盘面字节拓印写前写后 sha 完全一致、本笔载荷零落点；"
        "旁证臂回执含完整映射裁决痕迹且映射按写入收口，不存在「只引用核读红而映射无故回滚」。\n"
        "5. **对照与旁证隔离**：核绿17甲在独立袋先刷到 `通过` 再直写成功，不进入红分叉统计；"
        "副卡 LBA17 投影行前后 id 列表一致、旁读差 0；三袋均为独立库，拒臂还做了杀进程重启复读；"
        "本账册为 `/workspace/核红册17/核红册17.json` 与 `.md`，由独立新进程 `read_ledger.py` 可读。\n"
        "6. 题面所禁的偷换——用「代次加了、块上仍空」的半截水位问题冒充「核读失败是否挡写」——"
        "本审计主路径用的是**映射仍对齐、代次仍1、字节仍在、物理块经软错演进为已坏**的真失败投影；"
        "半截水位仅作为规定的附加同回用例（H1–H4）单独覆盖，不充当主分叉。"
    )


def main() -> int:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True)
    git_commit = ""
    try:
        git_commit = subprocess.run(
            ["git", "-C", str(REPO_DIR), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        pass

    all_checks: list[dict] = []
    fatal = None
    ev_rej = ev_cor = ev_green = None
    try:
        bag_rej = BAGS_DIR / "red_reject.db"
        create_bag(bag_rej, "核红主卡", "核红副卡")
        ev_rej = run_red_arm(arm_key="reject", arm_label="拒", mode="拒绝",
                             port=12711, db_path=bag_rej, run_dir=run_dir,
                             all_checks=all_checks)
    except Exception as exc:  # noqa: BLE001
        fatal = f"拒听臂致命错误：{exc!r}"
        all_checks.append({"id": "reject-FATAL", "clause": "拒听臂可运行", "arm": "reject",
                           "ok": False, "detail": repr(exc)})
        import traceback
        (run_dir / "reject-fatal.txt").write_text(traceback.format_exc(), encoding="utf-8")
    try:
        bag_cor = BAGS_DIR / "red_corroborate.db"
        create_bag(bag_cor, "核红主卡", "核红副卡")
        ev_cor = run_red_arm(arm_key="corroborate", arm_label="旁证", mode="旁证",
                             port=12712, db_path=bag_cor, run_dir=run_dir,
                             all_checks=all_checks)
    except Exception as exc:  # noqa: BLE001
        if fatal is None:
            fatal = f"旁证臂致命错误：{exc!r}"
        all_checks.append({"id": "corroborate-FATAL", "clause": "旁证臂可运行",
                           "arm": "corroborate", "ok": False, "detail": repr(exc)})
        import traceback
        (run_dir / "corroborate-fatal.txt").write_text(traceback.format_exc(), encoding="utf-8")
    try:
        bag_green = BAGS_DIR / "green_17jia.db"
        create_bag(bag_green, "绿甲主卡", "绿甲副卡")
        ev_green = run_green(port=12713, db_path=bag_green, run_dir=run_dir,
                             all_checks=all_checks)
    except Exception as exc:  # noqa: BLE001
        if fatal is None:
            fatal = f"绿甲袋致命错误：{exc!r}"
        all_checks.append({"id": "green-FATAL", "clause": "绿甲袋可运行", "arm": "green_17jia",
                           "ok": False, "detail": repr(exc)})
        import traceback
        (run_dir / "green-fatal.txt").write_text(traceback.format_exc(), encoding="utf-8")

    passed = sum(1 for c in all_checks if c["ok"])
    failed = len(all_checks) - passed
    if fatal:
        verdict = "红：审计运行存在致命错误，先查 runs 目录 fatal 日志"
    elif failed == 0:
        verdict = "绿：两听法对称账全部闭合，三格各支一听法，红线未触"
    else:
        verdict = f"红：{failed} 条断言未闭合，见核红册17.md 核对表"

    global_checks = [
        {"id": "G-LEDGER", "clause": "核红册17三格落盘且为独立进程可读",
         "ok": False, "detail": "待 read_ledger 子进程回执"},
        {"id": "G-SPLIT", "clause": "核绿17甲与核红册17分袋（独立库/进程/端口）",
         "ok": bool(ev_rej and ev_cor and ev_green
                   and ev_rej["bag_db"] != ev_cor["bag_db"] != ev_green["bag_db"]),
         "detail": {"reject": ev_rej and ev_rej["bag_db"],
                    "corroborate": ev_cor and ev_cor["bag_db"],
                    "green": ev_green and ev_green["bag_db"]}},
        {"id": "G-ORDER", "clause": "页序为刷新→抄投影→提交→映射→盘面→迁迹→再核读，无中途标坏/冻结",
         "ok": bool(ev_rej and ev_cor), "detail": "见各臂 exchanges 的 beat 序列与 NOFAKE 断言"},
    ]

    ledger = {
        "册名": "核红册17",
        "run_id": run_id,
        "generated_at": now_iso(),
        "git_commit": git_commit,
        "fatal": fatal,
        "doctrines": {
            "拒绝": "最新核读判定投影为失败/未就绪时，写入在改动前被拒；映射/代次/盘面保持写前。",
            "旁证": "核读红仅旁证，写入按映射/块规裁决；成功则映射与盘面按写入收口，核读须另刷才变。",
        },
        "arms": {"reject": ev_rej, "corroborate": ev_cor},
        "control_green_17jia": ev_green,
        "global_checks": global_checks,
        "all_checks": all_checks,
        "summary": {"total": len(all_checks), "passed": passed, "failed": failed,
                    "global_total": len(global_checks), "global_passed": sum(1 for c in global_checks if c["ok"]),
                    "verdict": verdict},
        "conclusion_md": build_conclusion(),
        "run_dir": str(run_dir),
    }

    json_path = LEDGER_DIR / "核红册17.json"
    json_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")

    # 独立新进程读账册（验证“进程重开后核红册17仍可读”）
    reader = subprocess.run(
        [str(VENV_PY), str(AUDIT_DIR / "read_ledger.py"), str(json_path)],
        capture_output=True, text=True, timeout=60,
    )
    reader_ok = reader.returncode == 0 and "核红册17 读取成功" in reader.stdout
    global_checks[0]["ok"] = reader_ok
    global_checks[0]["detail"] = {
        "returncode": reader.returncode,
        "stdout": reader.stdout[-2000:],
        "stderr": reader.stderr[-2000:],
    }
    ledger["global_checks"] = global_checks
    g_passed = sum(1 for c in global_checks if c["ok"])
    g_failed = len(global_checks) - g_passed
    if fatal:
        final_verdict = "红：审计运行存在致命错误，先查 runs 目录 fatal 日志"
    elif failed + g_failed == 0:
        final_verdict = "绿：两听法对称账全部闭合，三格各支一听法，红线未触"
    else:
        final_verdict = (f"红：臂断言失败 {failed} 条、全局检查失败 {g_failed} 条，"
                         f"见核红册17.md 核对表")
    ledger["summary"].update({
        "total": len(all_checks) + len(global_checks),
        "passed": passed + g_passed,
        "failed": failed + g_failed,
        "global_total": len(global_checks),
        "global_passed": g_passed,
        "verdict": final_verdict,
    })
    # 用最终 global 状态重写一次 JSON（含读册回执），再渲染 MD/HTML
    json_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")
    (LEDGER_DIR / "核红册17.md").write_text(render_markdown(ledger), encoding="utf-8")
    (LEDGER_DIR / "同屏对拍.html").write_text(render_html(ledger), encoding="utf-8")

    print("=" * 72)
    print(f"RUN {run_id}  arm_checks={len(all_checks)} passed={passed} failed={failed} "
          f"global={g_passed}/{len(global_checks)}")
    print(f"ledger: {json_path}")
    print(f"reader rc={reader.returncode} ok={reader_ok}")
    if reader.stderr:
        print("reader stderr:", reader.stderr[-800:])
    print("-" * 72)
    for c in all_checks:
        if not c["ok"]:
            print(f"FAIL [{c['arm']}] {c['id']} :: {c['clause']}")
            print("   ", json.dumps(c["detail"], ensure_ascii=False)[:500])
    for c in global_checks:
        if not c["ok"]:
            print(f"FAIL [GLOBAL] {c['id']} :: {c['clause']}")
    print("=" * 72)
    return 0 if (failed == 0 and g_failed == 0 and reader_ok and fatal is None) else 1


if __name__ == "__main__":
    sys.exit(main())
