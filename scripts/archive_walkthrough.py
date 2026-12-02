#!/usr/bin/env python3
"""留档走查脚本。

按“留档能挡住覆盖”这一挡法断言（ARCHIVE_POLICY = "挡"）：
满卡时，留档段不会被盖，改盖序号最小的未留档封口段；所有封口段
都留档时按停录停下，不产生任何已覆盖段。改成 "不挡" 时，脚本按
“仍盖序号最小的段，哪怕它留着档”来断言。所听的挡法与实现不一致
时脚本即报错停下。

走查覆盖：
1. 无留档满卡：仍盖序号最小的封口段。
2. 最小序号段留档：被盖的是下一段未留档的；留档段保持已封口、
   索引仍已提交；作废索引只指向真正被盖的那段；圆盘该槽改画新段，
   另一段保持原样。
3. 两段都留档：挡法下机位停录、没有已覆盖行；不挡则仍盖最小序号。
4. 留档段不是最旧：仍盖真正最旧的那段。
5. 分段册、卡面、索引、环规、圆盘互相对得上。
6. 挡电（掐断）后重启：留档标记还在，两段仍已封口。
7. 后挡的留档不保护前挡的段；后挡不满时前挡的留档不能让后挡停录，
   前挡也不能盖后挡的段。

用法：
    python3 scripts/archive_walkthrough.py

脚本自己拉一个临时库和一个临时 uvicorn 进程，不动 data/ 下的正式库。
"""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

# 配置默认库路径，避免 import 时在仓库里建 data/ 目录。
os.environ.setdefault("REELRING_DB", str(Path(tempfile.mkdtemp(prefix="reelring-boot-")) / "boot.db"))

from app.db import init_schema  # noqa: E402

# 所听的挡法："挡" 或 "不挡"；可用 --policy 不挡 临时切到另一条路做对照。
POLICIES = {
    "挡": {
        "archived_is_covered": False,
        "all_archived_stops": True,
        "all_archived_covers": False,
    },
    "不挡": {
        "archived_is_covered": True,
        "all_archived_stops": False,
        "all_archived_covers": True,
    },
}
ARCHIVE_POLICY = os.environ.get("REELRING_ARCHIVE_POLICY", "挡")
if ARCHIVE_POLICY not in POLICIES:
    raise SystemExit("挡法只能是 挡 或 不挡")
POLICY_ZH = POLICIES[ARCHIVE_POLICY]

failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ✓ {msg}")
    else:
        print(f"  ✗ {msg}")
        failures.append(msg)


def expect_eq(actual, expected, msg: str) -> None:
    check(actual == expected, f"{msg}（期望 {expected!r}，实际 {actual!r}）")


# ---------------------------------------------------------------------------
# 临时库与临时服务
# ---------------------------------------------------------------------------

def bootstrap(db_path: Path, front_slots: int, back_slots: int = 4, frames_per_seg: int = 2) -> None:
    """建库并种入前挡两段封口（序号 1、2），前卡槽数可调。"""
    conn = sqlite3.connect(db_path)
    try:
        init_schema(conn)
        conn.execute(
            "INSERT INTO ring_rules(id, frames_per_seg, full_policy) VALUES (1, ?, '覆盖最旧')",
            (frames_per_seg,),
        )
        conn.execute("INSERT INTO cameras(name, mount, rec_state) VALUES ('前挡','前风挡','停录')")
        conn.execute("INSERT INTO cameras(name, mount, rec_state) VALUES ('后挡','后风挡','停录')")
        conn.execute("INSERT INTO media_cards(camera_id, label, slot_count) VALUES (1,'前卡',?)", (front_slots,))
        conn.execute("INSERT INTO media_cards(camera_id, label, slot_count) VALUES (2,'后卡',?)", (back_slots,))
        for seq, slot, at in ((1, 0, "2026-12-01T01:00:00Z"), (2, 1, "2026-12-01T01:04:00Z")):
            if slot >= front_slots:
                continue
            cur = conn.execute(
                """INSERT INTO segments(camera_id, slot_no, seq, state, frames, index_state, opened_at, sealed_at)
                   VALUES (1,?,?, '已封口', ?, '已提交', ?, ?)""",
                (slot, seq, frames_per_seg, at, at),
            )
            conn.execute("INSERT INTO index_lines(segment_id, state, at) VALUES (?,'已提交',?)", (cur.lastrowid, at))
        conn.commit()
    finally:
        conn.close()


def free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class Server:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.port = free_port()
        self.proc: subprocess.Popen | None = None
        self.client: httpx.Client | None = None

    def start(self) -> None:
        env = {**os.environ, "REELRING_DB": str(self.db_path), "PYTHONPATH": str(BACKEND)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(BACKEND),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        base = f"http://127.0.0.1:{self.port}"
        for _ in range(100):
            if self.proc.poll() is not None:
                err = self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else ""
                raise RuntimeError(f"服务没起来：\n{err}")
            try:
                r = httpx.get(base + "/api/健康", timeout=0.5)
                if r.status_code == 200:
                    self.client = httpx.Client(base_url=base + "/api", timeout=10)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        raise RuntimeError("服务启动超时")

    def kill(self) -> None:
        if self.client:
            self.client.close()
            self.client = None
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def restart(self) -> None:
        self.kill()
        self.start()


@contextmanager
def scenario(name: str, **boot):
    print(f"\n[{name}]")
    tmp = Path(tempfile.mkdtemp(prefix="reelring-留档-"))
    db = tmp / "reelring.db"
    bootstrap(db, **boot)
    srv = Server(db)
    srv.start()
    try:
        yield srv
    finally:
        srv.kill()


# ---------------------------------------------------------------------------
# 便捷操作
# ---------------------------------------------------------------------------

def jget(srv: Server, path: str):
    r = srv.client.get(path)
    if r.status_code != 200:
        raise RuntimeError(f"GET {path} -> {r.status_code} {r.text}")
    return r.json()


def jpost(srv: Server, path: str, body=None):
    r = srv.client.post(path, json=body)
    return r


def segments(srv: Server, camera_name: str | None = None) -> list[dict]:
    rows = jget(srv, "/片段")
    return [r for r in rows if camera_name is None or r["camera_name"] == camera_name]


def seg_by_seq(srv: Server, seq: int, camera_name: str = "前挡") -> dict | None:
    for r in segments(srv, camera_name):
        if r["seq"] == seq:
            return r
    return None


def face(srv: Server, camera_id: int = 1) -> dict:
    return jget(srv, f"/环面?camera_id={camera_id}")


def archive(srv: Server, segment_id: int, archived: bool = True):
    return jpost(srv, f"/片段/{segment_id}/留档", {"archived": archived})


def start_and_push(srv: Server, camera_id: int, frames: int = 1) -> None:
    r = jpost(srv, f"/机位/{camera_id}/开录")
    if r.status_code != 200:
        raise RuntimeError(f"开录失败：{r.status_code} {r.text}")
    for _ in range(frames):
        r = jpost(srv, "/采集/送帧", {"camera_id": camera_id})
        if r.status_code != 200:
            raise RuntimeError(f"送帧失败：{r.status_code} {r.text}")


def fill_card(srv: Server, camera_id: int, frames_per_seg: int) -> None:
    """把还空着的槽全部填上封口段。"""
    r = jpost(srv, f"/机位/{camera_id}/开录")
    if r.status_code != 200:
        raise RuntimeError(f"开录失败：{r.status_code} {r.text}")
    while True:
        f = face(srv, camera_id)
        free = [s for s in f["slots"] if s["state"] == "空"]
        if not free:
            return
        for _ in range(frames_per_seg):
            r = jpost(srv, "/采集/送帧", {"camera_id": camera_id})
            if r.status_code != 200:
                raise RuntimeError(f"填卡失败：{r.status_code} {r.text}")


def index_line_for(srv: Server, seq: int) -> list[dict]:
    return [r for r in jget(srv, "/索引") if r["seq"] == seq]


# ---------------------------------------------------------------------------
# 走查
# ---------------------------------------------------------------------------

def walk_no_archive() -> None:
    with scenario("1. 无留档满卡：仍盖序号最小的段", front_slots=2) as srv:
        check(all(not s["archived"] for s in segments(srv, "前挡")), "满卡初始没有任何留档")
        start_and_push(srv, 1)
        s1, s2 = seg_by_seq(srv, 1), seg_by_seq(srv, 2)
        expect_eq(s1["state"], "已覆盖", "序号 1（最小）被盖")
        expect_eq(s1["index_state"], "作废", "序号 1 索引作废")
        expect_eq(s2["state"], "已封口", "序号 2 保持已封口")
        expect_eq(face(srv, 1)["slots"][0]["seq"], 3, "圆盘槽 0 改画新段 3")
        expect_eq(face(srv, 1)["slots"][1]["seq"], 2, "圆盘槽 1 仍画序号 2")


def walk_archived_oldest() -> None:
    with scenario("2. 最小序号段留档：改盖下一段未留档的", front_slots=2) as srv:
        s1 = seg_by_seq(srv, 1)
        r = archive(srv, s1["id"])
        expect_eq(r.status_code, 200, "序号 1 标成留档")
        expect_eq(r.json()["archived"], True, "留档标记写在段上")
        # 标记只翻一位：段仍已封口、索引仍已提交、槽位不变。
        s1 = seg_by_seq(srv, 1)
        expect_eq(s1["state"], "已封口", "留档后序号 1 仍已封口")
        expect_eq(s1["index_state"], "已提交", "留档后序号 1 索引仍已提交")

        start_and_push(srv, 1)
        s1, s2 = seg_by_seq(srv, 1), seg_by_seq(srv, 2)
        covered = [s for s in segments(srv, "前挡") if s["state"] == "已覆盖"]
        covered_seqs = [s["seq"] for s in covered]

        if ARCHIVE_POLICY == "挡":
            expect_eq(s1["state"], "已封口", "留档段序号 1 没有被盖，仍已封口")
            expect_eq(s1["index_state"], "已提交", "留档段序号 1 索引仍已提交")
            expect_eq(covered_seqs, [2], "被盖的是下一段未留档的序号 2")
        else:
            expect_eq(covered_seqs, [1], "不挡时仍盖序号最小的留档段 1")

        for seq in covered_seqs:
            lines = index_line_for(srv, seq)
            expect_eq([ln["state"] for ln in lines], ["作废"], f"作废索引只指向真正被盖的序号 {seq}")
        untouched_seqs = [2] if ARCHIVE_POLICY == "不挡" else [1]
        for seq in untouched_seqs:
            lines = index_line_for(srv, seq)
            expect_eq([ln["state"] for ln in lines], ["已提交"], f"没被盖的序号 {seq} 索引没被作废")

        f = face(srv, 1)
        if ARCHIVE_POLICY == "挡":
            expect_eq(f["slots"][0]["seq"], 1, "圆盘槽 0 仍是留档段序号 1")
            expect_eq(f["slots"][0]["archived"], True, "圆盘槽 0 看得见留档")
            expect_eq(f["slots"][1]["seq"], 3, "圆盘被盖的槽改画新段 3")
        else:
            expect_eq(f["slots"][0]["seq"], 3, "不挡时圆盘槽 0（原留档段）改画新段 3")
            expect_eq(f["slots"][1]["seq"], 2, "圆盘槽 1 保持原样，仍是序号 2")
        expect_eq(f["slots"][1]["archived"], False, "另一段没有留档")

        # 片段册、卡面、环规对得上。
        cards = jget(srv, "/卡面")
        front_card = [c for c in cards if c["camera_name"] == "前挡"][0]
        expected_archived_count = 1 if ARCHIVE_POLICY == "挡" else 0
        expect_eq(front_card["archived"], expected_archived_count, "卡面留档计数与被盖情况一致")
        sealed_seqs = [s["seq"] for s in segments(srv, "前挡") if s["state"] == "已封口"]
        expect_eq(front_card["sealed"], len(sealed_seqs), "卡面已封口计数与片段册一致")
        expect_eq(jget(srv, "/环规")["full_policy"], "覆盖最旧", "环规仍是覆盖最旧")


def walk_all_archived() -> None:
    with scenario("3. 两段都留档：挡法停录，不挡仍盖最小", front_slots=2) as srv:
        for seq in (1, 2):
            archive(srv, seg_by_seq(srv, seq)["id"])
        before_covered = len([s for s in segments(srv, "前挡") if s["state"] == "已覆盖"])
        expect_eq(before_covered, 0, "走查开始时没有已覆盖段")

        jpost(srv, "/机位/1/开录")
        r = jpost(srv, "/采集/送帧", {"camera_id": 1})
        cam = [c for c in jget(srv, "/机位") if c["id"] == 1][0]
        covered = [s for s in segments(srv, "前挡") if s["state"] == "已覆盖"]

        if ARCHIVE_POLICY == "挡":
            expect_eq(r.status_code, 409, "卡满且全留档，送帧被拦下")
            expect_eq(cam["rec_state"], "停录", "卡满且全留档，机位按停录停下")
            expect_eq(covered, [], "没有任何一段变成已覆盖")
            for seq in (1, 2):
                expect_eq(seg_by_seq(srv, seq)["state"], "已封口", f"序号 {seq} 仍已封口")
        else:
            expect_eq([s["seq"] for s in covered], [1], "不挡时仍盖序号最小的段 1")
            expect_eq(cam["rec_state"], "录制中", "不挡时继续录制")


def walk_archive_not_oldest() -> None:
    with scenario("4. 留档段不是最旧：仍盖真正最旧的那段", front_slots=4) as srv:
        fill_card(srv, 1, frames_per_seg=2)
        reps = jget(srv, "/环规")
        newest = [s for s in segments(srv, "前挡") if s["state"] == "已封口" and s["archived"] == 0]
        newest = max(newest, key=lambda s: s["seq"])
        archive(srv, newest["id"])
        start_and_push(srv, 1)
        s1 = seg_by_seq(srv, 1)
        expect_eq(s1["state"], "已覆盖", "最旧段序号 1 仍被盖")
        expect_eq(seg_by_seq(srv, newest["seq"])["state"], "已封口", f"留档段序号 {newest['seq']} 仍已封口")
        expect_eq(reps["frames_per_seg"], 2, "每段帧数仍是 2")


def walk_cross_camera() -> None:
    with scenario("5. 后挡留档不保护前挡；前挡不拖累后挡", front_slots=2, back_slots=4) as srv:
        # 后挡先封一段并留档。
        start_and_push(srv, 2, frames=2)
        back_seg = [s for s in segments(srv, "后挡")][0]
        expect_eq(back_seg["state"], "已封口", "后挡封下一段")
        archive(srv, back_seg["id"])

        # 前挡无留档满卡：仍盖最旧，后挡的留档不影响。
        start_and_push(srv, 1)
        expect_eq(seg_by_seq(srv, 1)["state"], "已覆盖", "后挡留档不保护前挡的序号 1")

        # 前挡再封一段，随后把前挡所有封口段都留档。
        r = jpost(srv, "/采集/送帧", {"camera_id": 1})
        expect_eq(r.status_code, 200, "前挡新段封口")
        for s in segments(srv, "前挡"):
            if s["state"] == "已封口" and not s["archived"]:
                archive(srv, s["id"])

        # 前挡满卡全留档：按停录停下；后挡不满，照常送帧，没被前挡拖停。
        r = jpost(srv, "/采集/送帧", {"camera_id": 1})
        cams = {c["id"]: c for c in jget(srv, "/机位")}
        all_archived = all(s["archived"] for s in segments(srv, "前挡") if s["state"] == "已封口")
        expect_eq(all_archived, True, "前挡所有封口段都已留档")
        if ARCHIVE_POLICY == "挡":
            expect_eq(r.status_code, 409, "前挡卡满全留档被拦下")
            expect_eq(cams[1]["rec_state"], "停录", "前挡停下")
        else:
            expect_eq(r.status_code, 200, "不挡时前挡仍能盖最旧段继续写")
            expect_eq(cams[1]["rec_state"], "录制中", "不挡时前挡继续录制")
        expect_eq(cams[2]["rec_state"], "录制中", "后挡仍录制中，没有被前挡拖停")
        r = jpost(srv, "/采集/送帧", {"camera_id": 2})
        expect_eq(r.status_code, 200, "后挡不满，照常写入")
        expect_eq(seg_by_seq(srv, back_seg["seq"], "后挡")["state"], "已封口", "前挡没有盖后挡的段")
        expect_eq(seg_by_seq(srv, back_seg["seq"], "后挡")["camera_id"], 2, "后挡段仍属于后挡")
        face2 = face(srv, 2)
        expect_eq(face2["camera"]["rec_state"], "录制中", "后挡圆盘仍显示录制中")
        back_card = [c for c in jget(srv, "/卡面") if c["camera_name"] == "后挡"][0]
        expect_eq(back_card["archived"], 1, "后挡卡面的留档计数只算后挡自己的段")


def walk_restart() -> None:
    with scenario("6. 留档标记写上、覆盖前掐断：重启后标记还在", front_slots=2) as srv:
        s1 = seg_by_seq(srv, 1)
        archive(srv, s1["id"])
        srv.kill()  # 标记已提交，覆盖还没发生就掐断
        srv.start()
        s1, s2 = seg_by_seq(srv, 1), seg_by_seq(srv, 2)
        expect_eq(s1["archived"], True, "重启后序号 1 的留档标记还在")
        expect_eq(s1["state"], "已封口", "掐断时序号 1 仍是已封口")
        expect_eq(s2["state"], "已封口", "掐断时序号 2 仍是已封口")
        expect_eq(s2["archived"], False, "序号 2 没有留档")
        expect_eq(len([s for s in segments(srv, "前挡") if s["state"] == "已覆盖"]), 0, "重启后没有已覆盖段")

        start_and_push(srv, 1)
        s1, s2 = seg_by_seq(srv, 1), seg_by_seq(srv, 2)
        if ARCHIVE_POLICY == "挡":
            expect_eq(s1["state"], "已封口", "重启后按所听挡法，留档段仍不被盖")
            expect_eq(s2["state"], "已覆盖", "重启后改盖下一段未留档的序号 2")
        else:
            expect_eq(s1["state"], "已覆盖", "不挡时重启后仍盖序号最小的留档段 1")
            expect_eq(s2["state"], "已封口", "不挡时序号 2 保持已封口")


def main() -> int:
    global ARCHIVE_POLICY, POLICY_ZH
    if "--policy" in sys.argv:
        ARCHIVE_POLICY = sys.argv[sys.argv.index("--policy") + 1]
        if ARCHIVE_POLICY not in POLICIES:
            print("挡法只能是 挡 或 不挡")
            return 2
        POLICY_ZH = POLICIES[ARCHIVE_POLICY]
    print(f"留档走查（所听挡法：{ARCHIVE_POLICY}）")
    for fn in (
        walk_no_archive,
        walk_archived_oldest,
        walk_all_archived,
        walk_archive_not_oldest,
        walk_cross_camera,
        walk_restart,
    ):
        try:
            fn()
        except Exception:
            failures.append(f"{fn.__name__} 抛出异常")
            print(traceback.format_exc())
    print()
    if failures:
        print(f"走查失败 {len(failures)} 处：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("留档走查全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
