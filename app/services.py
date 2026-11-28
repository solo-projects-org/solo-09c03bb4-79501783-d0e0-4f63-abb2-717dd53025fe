"""核心业务：CSV 导入、接卷单提交/更正、覆盖与来源快照计算、未检区间查询、补检单。

事务约定：本模块所有函数都不提交事务，由调用方（路由或测试）用
BEGIN IMMEDIATE / COMMIT / ROLLBACK 包住，保证整单原子性。
"""
import csv
import io
import os
from datetime import datetime, timezone


class OrderRejected(Exception):
    """接卷单校验失败：整单退回，调用方应回滚，查询沿用原数据。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class ImportRejected(Exception):
    """CSV 导入校验失败：整批退回。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class QueryError(Exception):
    pass


class ReinspectRejected(Exception):
    """补检开单/确认校验失败：开单不落库，或确认整单退回（已检数据照旧）。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


# ---------------------------------------------------------------- CSV 解析

def parse_parent_rolls_csv(text):
    """表头 roll_id,length_mm；返回 (rows, errors)，rows 为 [(roll_id, length_mm)]。"""
    rows, errors, seen = [], [], set()
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        return [], ["母卷 CSV 为空"]
    if [h.strip().lower() for h in header] != ["roll_id", "length_mm"]:
        return [], ["母卷 CSV 表头必须是 roll_id,length_mm"]
    for ln, row in enumerate(reader, 2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != 2:
            errors.append(f"母卷 CSV 第{ln}行：应为 2 列")
            continue
        rid = row[0].strip()
        if not rid:
            errors.append(f"母卷 CSV 第{ln}行：卷号为空")
            continue
        if rid in seen:
            errors.append(f"母卷 CSV 第{ln}行：卷号 {rid} 重复")
            continue
        try:
            length = int(row[1].strip())
            if length <= 0:
                raise ValueError
        except ValueError:
            errors.append(f"母卷 CSV 第{ln}行：长度必须是正整数毫米")
            continue
        seen.add(rid)
        rows.append((rid, length))
    return rows, errors


def parse_inspections_csv(text):
    """表头 roll_id,start_mm,end_mm；返回 (rows, errors)，rows 为 [(roll_id, s, e)]。"""
    rows, errors = [], []
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        return [], ["已检区间 CSV 为空"]
    if [h.strip().lower() for h in header] != ["roll_id", "start_mm", "end_mm"]:
        return [], ["已检区间 CSV 表头必须是 roll_id,start_mm,end_mm"]
    for ln, row in enumerate(reader, 2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != 3:
            errors.append(f"已检区间 CSV 第{ln}行：应为 3 列")
            continue
        rid = row[0].strip()
        if not rid:
            errors.append(f"已检区间 CSV 第{ln}行：卷号为空")
            continue
        try:
            s, e = int(row[1].strip()), int(row[2].strip())
        except ValueError:
            errors.append(f"已检区间 CSV 第{ln}行：起止必须是整数毫米")
            continue
        if not (0 <= s < e):
            errors.append(f"已检区间 CSV 第{ln}行：区间 [{s},{e}) 不合法（需 0≤起点<终点）")
            continue
        rows.append((rid, s, e))
    return rows, errors


# ---------------------------------------------------------------- CSV 导入

def import_csvs(conn, parent_rows, insp_rows):
    """母卷 upsert；已检区间按文件中出现的卷整卷替换；随后重算全部成品卷覆盖。

    若更新后的母卷长度使任何已提交裁段越界，或已检区间超出卷长，整批退回。
    """
    for rid, length in parent_rows:
        conn.execute(
            "INSERT INTO parent_rolls(roll_id, length_mm) VALUES(?, ?) "
            "ON CONFLICT(roll_id) DO UPDATE SET length_mm = excluded.length_mm",
            (rid, length),
        )

    errors = []
    bad = conn.execute(
        "SELECT s.roll_id AS roll_id, s.seq AS seq, s.source_ref AS ref, "
        "       s.end_mm AS end_mm, p.length_mm AS len "
        "FROM segments s JOIN parent_rolls p ON p.roll_id = s.source_ref "
        "WHERE s.source_type = 'parent' AND s.end_mm > p.length_mm "
        "ORDER BY s.roll_id, s.seq"
    ).fetchall()
    for r in bad:
        errors.append(
            f"导入后母卷 {r['ref']} 长度 {r['len']} 小于接卷单 {r['roll_id']} "
            f"第{r['seq'] + 1}段终点 {r['end_mm']}（越界），整批导入退回"
        )

    affected, seen = [], set()
    for rid, s, e in insp_rows:
        p = conn.execute(
            "SELECT length_mm FROM parent_rolls WHERE roll_id = ?", (rid,)
        ).fetchone()
        if p is None:
            errors.append(f"已检区间引用了不存在的母卷 {rid}")
        elif e > p["length_mm"]:
            errors.append(
                f"母卷 {rid} 的已检区间 [{s},{e}) 超出卷长 {p['length_mm']}"
            )
        if rid not in seen:
            seen.add(rid)
            affected.append(rid)
    if errors:
        raise ImportRejected(errors)

    for rid in affected:
        conn.execute("DELETE FROM inspected_intervals WHERE roll_id = ?", (rid,))
    for rid, s, e in insp_rows:
        conn.execute(
            "INSERT INTO inspected_intervals(roll_id, start_mm, end_mm) VALUES(?, ?, ?)",
            (rid, s, e),
        )
    recompute_all_coverage(conn)


# ---------------------------------------------------------------- 接卷单

def commit_order(conn, roll_id, raw_segments):
    """新建或整张更正接卷单。任一裁段非法/越界或形成循环引用则整单退回。

    成功时只重算本卷覆盖，跳过引用本卷的下游卷（其覆盖保持提交时快照）。
    raw_segments: [{source_type, source_ref, start_raw, end_raw, reversed}]
    """
    errors = []
    roll_id = (roll_id or "").strip()
    if not roll_id:
        errors.append("成品卷号不能为空")
    if not raw_segments:
        errors.append("接卷单至少需要一段")

    segs = []
    for i, raw in enumerate(raw_segments, 1):
        st = (raw.get("source_type") or "").strip()
        ref = (raw.get("source_ref") or "").strip()
        rev = 1 if raw.get("reversed") else 0
        if st not in ("parent", "roll"):
            errors.append(f"第{i}段：来源类型必须是母卷或成品卷")
            continue
        if not ref:
            errors.append(f"第{i}段：来源卷号不能为空")
            continue
        try:
            s = int(str(raw.get("start_raw")).strip())
        except (TypeError, ValueError):
            errors.append(f"第{i}段：起点必须是整数毫米")
            continue
        try:
            e = int(str(raw.get("end_raw")).strip())
        except (TypeError, ValueError):
            errors.append(f"第{i}段：终点必须是整数毫米")
            continue
        if not (0 <= s < e):
            errors.append(f"第{i}段：区间 [{s},{e}) 不合法（需 0≤起点<终点）")
            continue
        segs.append(dict(seq=len(segs), source_type=st, source_ref=ref,
                         start_mm=s, end_mm=e, reversed=rev))
    if errors:
        raise OrderRejected(errors)

    for seg in segs:
        i = seg["seq"] + 1
        if seg["source_type"] == "parent":
            p = conn.execute(
                "SELECT length_mm FROM parent_rolls WHERE roll_id = ?",
                (seg["source_ref"],),
            ).fetchone()
            if p is None:
                errors.append(f"第{i}段：母卷 {seg['source_ref']} 不存在")
            elif seg["end_mm"] > p["length_mm"]:
                errors.append(
                    f"第{i}段：终点 {seg['end_mm']} 超出母卷 {seg['source_ref']} "
                    f"长度 {p['length_mm']}（越界）"
                )
        else:
            o = conn.execute(
                "SELECT total_length_mm FROM splice_orders WHERE roll_id = ?",
                (seg["source_ref"],),
            ).fetchone()
            if o is None:
                errors.append(f"第{i}段：引用的成品卷 {seg['source_ref']} 尚未接成")
            elif seg["end_mm"] > o["total_length_mm"]:
                errors.append(
                    f"第{i}段：终点 {seg['end_mm']} 超出成品卷 {seg['source_ref']} "
                    f"总长 {o['total_length_mm']}（越界）"
                )
    if errors:
        raise OrderRejected(errors)

    refs = {s["source_ref"] for s in segs if s["source_type"] == "roll"}
    if _would_create_cycle(conn, roll_id, refs):
        raise OrderRejected(
            [f"接卷单 {roll_id} 的引用关系会形成循环引用，整单退回"]
        )

    total = sum(s["end_mm"] - s["start_mm"] for s in segs)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old = conn.execute(
        "SELECT version FROM splice_orders WHERE roll_id = ?", (roll_id,)
    ).fetchone()
    version = (old["version"] + 1) if old else 1

    conn.execute("DELETE FROM segments WHERE roll_id = ?", (roll_id,))
    conn.execute("DELETE FROM coverage WHERE roll_id = ?", (roll_id,))
    if old:
        conn.execute(
            "UPDATE splice_orders SET version = ?, total_length_mm = ?, updated_at = ? "
            "WHERE roll_id = ?",
            (version, total, now, roll_id),
        )
    else:
        conn.execute(
            "INSERT INTO splice_orders(roll_id, version, total_length_mm, created_at, updated_at) "
            "VALUES(?, 1, ?, ?, ?)",
            (roll_id, total, now, now),
        )
    for s in segs:
        conn.execute(
            "INSERT INTO segments(roll_id, seq, source_type, source_ref, start_mm, end_mm, reversed) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (roll_id, s["seq"], s["source_type"], s["source_ref"],
             s["start_mm"], s["end_mm"], s["reversed"]),
        )
    compute_coverage(conn, roll_id)
    compute_source_map(conn, roll_id)
    return dict(roll_id=roll_id, version=version, total_length_mm=total)


def _would_create_cycle(conn, roll_id, new_refs):
    """以“新单替换旧单”后的图判断：从 roll_id 出发能否再回到 roll_id。"""
    graph = {}
    for row in conn.execute(
        "SELECT DISTINCT roll_id, source_ref FROM segments "
        "WHERE source_type = 'roll' AND roll_id != ?",
        (roll_id,),
    ):
        graph.setdefault(row["roll_id"], set()).add(row["source_ref"])
    graph[roll_id] = set(new_refs)
    frontier, seen = list(new_refs), set()
    while frontier:
        node = frontier.pop()
        if node == roll_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        frontier.extend(graph.get(node, ()))
    return False


# ---------------------------------------------------------------- 覆盖计算

def _uninspected_on_parent(conn, parent_id, s, e):
    """母卷 [s,e) 内未被已检区间覆盖的部分（已检区间先裁剪再合并）。"""
    rows = conn.execute(
        "SELECT start_mm, end_mm FROM inspected_intervals "
        "WHERE roll_id = ? AND start_mm < ? AND end_mm > ? ORDER BY start_mm",
        (parent_id, e, s),
    ).fetchall()
    gaps, cur = [], s
    for r in rows:
        a, b = max(r["start_mm"], s), min(r["end_mm"], e)
        if a > cur:
            gaps.append((cur, a))
        cur = max(cur, b)
    if cur < e:
        gaps.append((cur, e))
    return gaps


def _insert_coverage(conn, roll_id, fs, fe, parent_id, ps, pe, orientation):
    conn.execute(
        "INSERT INTO coverage(roll_id, start_mm, end_mm, parent_roll_id, "
        "parent_start_mm, parent_end_mm, orientation) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (roll_id, fs, fe, parent_id, ps, pe, orientation),
    )


def compute_coverage(conn, roll_id):
    """重算单卷未检覆盖。引用成品卷时读取其已提交覆盖快照，不递归重算。"""
    conn.execute("DELETE FROM coverage WHERE roll_id = ?", (roll_id,))
    segs = conn.execute(
        "SELECT * FROM segments WHERE roll_id = ? ORDER BY seq", (roll_id,)
    ).fetchall()
    off = 0
    for seg in segs:
        s, e = seg["start_mm"], seg["end_mm"]
        rev = seg["reversed"]
        if seg["source_type"] == "parent":
            for u1, u2 in _uninspected_on_parent(conn, seg["source_ref"], s, e):
                if rev:
                    fs, fe = off + (e - u2), off + (e - u1)
                else:
                    fs, fe = off + (u1 - s), off + (u2 - s)
                _insert_coverage(conn, roll_id, fs, fe, seg["source_ref"], u1, u2, rev)
        else:
            rows = conn.execute(
                "SELECT * FROM coverage WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
                "ORDER BY start_mm",
                (seg["source_ref"], e, s),
            ).fetchall()
            for row in rows:
                c1, c2 = max(row["start_mm"], s), min(row["end_mm"], e)
                if c1 >= c2:
                    continue
                if row["orientation"] == 0:
                    ps = row["parent_start_mm"] + (c1 - row["start_mm"])
                    pe = row["parent_start_mm"] + (c2 - row["start_mm"])
                else:
                    ps = row["parent_end_mm"] - (c2 - row["start_mm"])
                    pe = row["parent_end_mm"] - (c1 - row["start_mm"])
                if rev:
                    fs, fe = off + (e - c2), off + (e - c1)
                else:
                    fs, fe = off + (c1 - s), off + (c2 - s)
                _insert_coverage(conn, roll_id, fs, fe, row["parent_roll_id"],
                                 ps, pe, row["orientation"] ^ rev)
        off += e - s


def compute_source_map(conn, roll_id):
    """重算单卷完整来源映射（不论是否已检）。与 coverage 同一快照语义：
    引用成品卷时读取其已提交来源快照换算，不递归重算。"""
    conn.execute("DELETE FROM source_map WHERE roll_id = ?", (roll_id,))
    segs = conn.execute(
        "SELECT * FROM segments WHERE roll_id = ? ORDER BY seq", (roll_id,)
    ).fetchall()
    off = 0
    for seg in segs:
        s, e = seg["start_mm"], seg["end_mm"]
        rev = seg["reversed"]
        if seg["source_type"] == "parent":
            conn.execute(
                "INSERT INTO source_map(roll_id, start_mm, end_mm, parent_roll_id, "
                "parent_start_mm, parent_end_mm, orientation) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (roll_id, off, off + (e - s), seg["source_ref"], s, e, rev),
            )
        else:
            rows = conn.execute(
                "SELECT * FROM source_map WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
                "ORDER BY start_mm",
                (seg["source_ref"], e, s),
            ).fetchall()
            for row in rows:
                c1, c2 = max(row["start_mm"], s), min(row["end_mm"], e)
                if c1 >= c2:
                    continue
                if row["orientation"] == 0:
                    ps = row["parent_start_mm"] + (c1 - row["start_mm"])
                    pe = row["parent_start_mm"] + (c2 - row["start_mm"])
                else:
                    ps = row["parent_end_mm"] - (c2 - row["start_mm"])
                    pe = row["parent_end_mm"] - (c1 - row["start_mm"])
                if rev:
                    fs, fe = off + (e - c2), off + (e - c1)
                else:
                    fs, fe = off + (c1 - s), off + (c2 - s)
                conn.execute(
                    "INSERT INTO source_map(roll_id, start_mm, end_mm, parent_roll_id, "
                    "parent_start_mm, parent_end_mm, orientation) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (roll_id, fs, fe, row["parent_roll_id"], ps, pe,
                     row["orientation"] ^ rev),
                )
        off += e - s


def _topo_order(conn):
    """按依赖先后返回全部成品卷（被引用的在前）。已提交图保证无环。"""
    all_rolls = [r["roll_id"] for r in conn.execute("SELECT roll_id FROM splice_orders")]
    roll_set = set(all_rolls)
    refs = {}
    for row in conn.execute(
        "SELECT DISTINCT roll_id, source_ref FROM segments WHERE source_type = 'roll'"
    ):
        refs.setdefault(row["roll_id"], set()).add(row["source_ref"])
    state, order = {}, []

    def visit(r):
        st = state.get(r)
        if st == 2:
            return
        if st == 1:
            raise RuntimeError(f"引用图中出现环：{r}")
        state[r] = 1
        for dep in refs.get(r, ()):
            if dep in roll_set:
                visit(dep)
        state[r] = 2
        order.append(r)

    for r in all_rolls:
        visit(r)
    return order


def recompute_all_coverage(conn):
    """CSV 导入后按拓扑序重算全部成品卷覆盖与来源映射。"""
    for rid in _topo_order(conn):
        compute_coverage(conn, rid)
        compute_source_map(conn, rid)


def backfill_source_maps(conn):
    """老库升级：已有裁段但来源映射为空时，按拓扑序补建（只补 source_map，
    不动既有覆盖快照）。返回是否执行了补建。"""
    n_seg = conn.execute("SELECT COUNT(*) AS c FROM segments").fetchone()["c"]
    n_src = conn.execute("SELECT COUNT(*) AS c FROM source_map").fetchone()["c"]
    if not n_seg or n_src:
        return False
    for rid in _topo_order(conn):
        compute_source_map(conn, rid)
    return True


# ---------------------------------------------------------------- 查询

def _deduct_reinspect(conn, parent_id, ps, pe):
    """母卷区间 [ps,pe) 扣除已确认补检覆盖后的剩余部分（升序、不重叠）。"""
    rows = conn.execute(
        "SELECT start_mm, end_mm FROM reinspect_coverage "
        "WHERE parent_roll_id = ? AND start_mm < ? AND end_mm > ? ORDER BY start_mm",
        (parent_id, pe, ps),
    ).fetchall()
    gaps, cur = [], ps
    for r in rows:
        a, b = max(r["start_mm"], ps), min(r["end_mm"], pe)
        if a > cur:
            gaps.append((cur, a))
        cur = max(cur, b)
    if cur < pe:
        gaps.append((cur, pe))
    return gaps


def query_uninspected(conn, roll_id, a, b):
    """列出成品卷 [a,b) 内的未检区间及对应母卷区间。

    未检区间取自该卷已提交的覆盖快照（沿用已有接卷快照），再按母卷坐标
    扣除已确认补检覆盖的部分。只读取与查询范围重叠的行（只追溯用到的
    裁段）；调用方应在单个读事务内调用，使整次查询使用同一已提交状态。
    """
    order = conn.execute(
        "SELECT * FROM splice_orders WHERE roll_id = ?", (roll_id,)
    ).fetchone()
    if order is None:
        raise QueryError(f"成品卷 {roll_id} 不存在")
    total = order["total_length_mm"]
    if not (0 <= a < b <= total):
        raise QueryError(
            f"查询范围 [{a},{b}) 不合法：需 0≤起点<终点≤卷长 {total}"
        )
    rows = conn.execute(
        "SELECT * FROM coverage WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
        "ORDER BY start_mm",
        (roll_id, b, a),
    ).fetchall()
    intervals, deducted = [], []
    for row in rows:
        c1, c2 = max(row["start_mm"], a), min(row["end_mm"], b)
        # 裁剪段对应的母卷区间（补检扣除在母卷坐标空间进行）
        if row["orientation"] == 0:
            cps = row["parent_start_mm"] + (c1 - row["start_mm"])
            cpe = row["parent_start_mm"] + (c2 - row["start_mm"])
        else:
            cps = row["parent_end_mm"] - (c2 - row["start_mm"])
            cpe = row["parent_end_mm"] - (c1 - row["start_mm"])
        gaps = _deduct_reinspect(conn, row["parent_roll_id"], cps, cpe)

        def to_finished(g1, g2):
            if row["orientation"] == 0:
                return c1 + (g1 - cps), c1 + (g2 - cps)
            return c1 + (cpe - g2), c1 + (cpe - g1)

        prev = cps
        for g1, g2 in gaps:
            if g1 > prev:  # 被补检覆盖而扣除的部分（仅用于页面提示）
                f1, f2 = to_finished(prev, g1)
                deducted.append(dict(start=f1, end=f2, parent=row["parent_roll_id"],
                                     pstart=prev, pend=g1))
            f1, f2 = to_finished(g1, g2)
            intervals.append(dict(start=f1, end=f2, parent=row["parent_roll_id"],
                                  pstart=g1, pend=g2))
            prev = g2
        if prev < cpe:
            f1, f2 = to_finished(prev, cpe)
            deducted.append(dict(start=f1, end=f2, parent=row["parent_roll_id"],
                                 pstart=prev, pend=cpe))
    intervals.sort(key=lambda i: i["start"])
    deducted.sort(key=lambda i: i["start"])
    return dict(order=order, a=a, b=b, intervals=intervals, deducted=deducted)


# ---------------------------------------------------------------- 补检单

def _normalize_pieces(pieces):
    """合并相邻且对应关系连续的段，使比较不受分段方式影响：
    只改分段（实际对应关系没变）时规范化结果不变。"""
    out = []
    for p in sorted(pieces, key=lambda x: (x["fstart"], x["fend"])):
        if out:
            q = out[-1]
            if (q["parent"] == p["parent"]
                    and q["orientation"] == p["orientation"]
                    and q["fend"] == p["fstart"]
                    and ((q["orientation"] == 0 and q["pend"] == p["pstart"])
                         or (q["orientation"] == 1 and q["pstart"] == p["pend"]))):
                q["fend"] = p["fend"]
                if q["orientation"] == 0:
                    q["pend"] = p["pend"]
                else:
                    q["pstart"] = p["pstart"]
                continue
        out.append(dict(p))
    return out


def resolve_range(conn, roll_id, a, b):
    """按当前已提交来源快照，把成品卷 [a,b) 解析为母卷位置段。

    返回 (pieces, missing)：pieces 为规范化后的段（含母卷号、母卷区间、
    方向位，跨裁段/间接引用/倒卷均已展开）；missing 为 [a,b) 内在当前
    接卷单下找不到来源的成品卷区间。
    """
    rows = conn.execute(
        "SELECT * FROM source_map WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
        "ORDER BY start_mm",
        (roll_id, b, a),
    ).fetchall()
    pieces, missing, cur = [], [], a
    for row in rows:
        c1, c2 = max(row["start_mm"], a), min(row["end_mm"], b)
        if c1 >= c2:
            continue
        if c1 > cur:
            missing.append((cur, c1))
        cur = max(cur, c2)
        if row["orientation"] == 0:
            ps = row["parent_start_mm"] + (c1 - row["start_mm"])
            pe = row["parent_start_mm"] + (c2 - row["start_mm"])
        else:
            ps = row["parent_end_mm"] - (c2 - row["start_mm"])
            pe = row["parent_end_mm"] - (c1 - row["start_mm"])
        pieces.append(dict(fstart=c1, fend=c2, parent=row["parent_roll_id"],
                           pstart=ps, pend=pe, orientation=row["orientation"]))
    if cur < b:
        missing.append((cur, b))
    return _normalize_pieces(pieces), missing


def _piece_key(p):
    return (p["fstart"], p["fend"], p["parent"], p["pstart"], p["pend"],
            p["orientation"])


def _fmt_piece(p):
    d = "反向" if p["orientation"] else "同向"
    return (f"成品卷 [{p['fstart']},{p['fend']}) ← 母卷 {p['parent']} "
            f"[{p['pstart']},{p['pend']})（{d}）")


def create_reinspect_order(conn, roll_id, a, b):
    """开补检单：按当前来源快照记下 [a,b) 对应的母卷位置。非法则整单退回（不落库）。"""
    errors = []
    roll_id = (roll_id or "").strip()
    order = None
    if not roll_id:
        errors.append("成品卷号不能为空")
    else:
        order = conn.execute(
            "SELECT * FROM splice_orders WHERE roll_id = ?", (roll_id,)
        ).fetchone()
        if order is None:
            errors.append(f"成品卷 {roll_id} 不存在")
    if order is not None and not (0 <= a < b <= order["total_length_mm"]):
        errors.append(
            f"补检范围 [{a},{b}) 不合法：需 0≤起点<终点≤卷长 {order['total_length_mm']}"
        )
    if errors:
        raise ReinspectRejected(errors)
    pieces, missing = resolve_range(conn, roll_id, a, b)
    if missing:
        raise ReinspectRejected(
            [f"成品卷 [{s},{e}) 在当前接卷单下找不到来源" for s, e in missing]
        )
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO reinspect_orders(roll_id, start_mm, end_mm, status, "
        "order_version, created_at) VALUES(?, ?, ?, 'open', ?, ?)",
        (roll_id, a, b, order["version"], now),
    )
    oid = cur.lastrowid
    for i, p in enumerate(pieces):
        conn.execute(
            "INSERT INTO reinspect_items(order_id, seq, fstart_mm, fend_mm, "
            "parent_roll_id, parent_start_mm, parent_end_mm, orientation) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (oid, i, p["fstart"], p["fend"], p["parent"], p["pstart"], p["pend"],
             p["orientation"]),
        )
    return oid


def confirm_reinspect(conn, order_id):
    """确认补检单：按开单时记下的对应关系核对当前来源快照。

    - 范围内有一处找不到来源，或母卷/坐标/方向有变 → 整单退回，已检数据照旧；
    - 只改了分段或别处裁段、实际对应关系没变 → 仍可确认；
    - 重复确认（已确认/已退回）→ 原样返回首次结果，不产生副作用。
    返回 dict(status, messages, repeated)。
    """
    order = conn.execute(
        "SELECT * FROM reinspect_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise ReinspectRejected([f"补检单 #{order_id} 不存在"])
    if order["status"] != "open":
        return dict(status=order["status"],
                    messages=order["result"].split("\n"), repeated=True)

    items = [dict(fstart=r["fstart_mm"], fend=r["fend_mm"],
                  parent=r["parent_roll_id"], pstart=r["parent_start_mm"],
                  pend=r["parent_end_mm"], orientation=r["orientation"])
             for r in conn.execute(
                 "SELECT * FROM reinspect_items WHERE order_id = ? ORDER BY seq",
                 (order_id,)).fetchall()]
    pieces, missing = resolve_range(conn, order["roll_id"],
                                    order["start_mm"], order["end_mm"])
    errors = []
    if missing:
        for s, e in missing:
            errors.append(f"成品卷 [{s},{e}) 在当前接卷单下找不到来源")
    elif [_piece_key(p) for p in pieces] != [_piece_key(p) for p in items]:
        errors.append("对应关系与开单时不一致（母卷、坐标或方向有变）：")
        for i in range(max(len(pieces), len(items))):
            new = pieces[i] if i < len(pieces) else None
            old = items[i] if i < len(items) else None
            if new is not None and old is not None \
                    and _piece_key(new) == _piece_key(old):
                continue
            errors.append(f"  开单时：{_fmt_piece(old) if old else '（无）'}")
            errors.append(f"  现  为：{_fmt_piece(new) if new else '（无）'}")
            break

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if errors:
        errors.append("整单退回，已检数据照旧")
        conn.execute(
            "UPDATE reinspect_orders SET status = 'rejected', closed_at = ?, "
            "result = ? WHERE id = ?",
            (now, "\n".join(errors), order_id),
        )
        return dict(status="rejected", messages=errors, repeated=False)

    for p in items:
        conn.execute(
            "INSERT INTO reinspect_coverage(order_id, parent_roll_id, start_mm, end_mm) "
            "VALUES(?, ?, ?, ?)",
            (order_id, p["parent"], p["pstart"], p["pend"]),
        )
    msg = (f"补检单 #{order_id} 已确认：{len(items)} 段母卷区间记入补检覆盖，"
           "各卷未检查询将按母卷坐标扣除")
    conn.execute(
        "UPDATE reinspect_orders SET status = 'confirmed', closed_at = ?, "
        "result = ? WHERE id = ?",
        (now, msg, order_id),
    )
    return dict(status="confirmed", messages=[msg], repeated=False)


# ---------------------------------------------------------------- 样例数据

SAMPLE_ORDERS = [
    ("F001", [
        dict(source_type="parent", source_ref="P1001", start_raw="4000",
             end_raw="9000", reversed=0),
        dict(source_type="parent", source_ref="P1002", start_raw="0",
             end_raw="4000", reversed=1),
    ]),
    ("F002", [
        dict(source_type="roll", source_ref="F001", start_raw="1000",
             end_raw="5000", reversed=0),
        dict(source_type="parent", source_ref="P1003", start_raw="2000",
             end_raw="6000", reversed=0),
    ]),
]

# 样例补检单：跨裁段（F002 两段）且经 F001 间接引用到 P1001。
SAMPLE_REINSPECT = ("F002", 1500, 6500)


def load_sample(conn, samples_dir):
    """导入样例 CSV，并对尚不存在的样例卷建单、开立样例补检单（幂等）。
    返回已执行的操作说明。"""
    msgs = []
    with open(os.path.join(samples_dir, "parent_rolls.csv"), encoding="utf-8-sig") as f:
        prows, perr = parse_parent_rolls_csv(f.read())
    with open(os.path.join(samples_dir, "inspections.csv"), encoding="utf-8-sig") as f:
        irows, ierr = parse_inspections_csv(f.read())
    if perr or ierr:
        raise ImportRejected(perr + ierr)
    import_csvs(conn, prows, irows)
    msgs.append(f"已导入样例母卷 {len(prows)} 卷、已检区间 {len(irows)} 段")
    for roll_id, segs in SAMPLE_ORDERS:
        exists = conn.execute(
            "SELECT 1 FROM splice_orders WHERE roll_id = ?", (roll_id,)
        ).fetchone()
        if exists:
            msgs.append(f"成品卷 {roll_id} 已存在，跳过建单（保留现有数据）")
            continue
        commit_order(conn, roll_id, segs)
        msgs.append(f"已创建样例接卷单 {roll_id}")
    rid, a, b = SAMPLE_REINSPECT
    exists = conn.execute(
        "SELECT 1 FROM reinspect_orders WHERE roll_id = ? AND start_mm = ? AND end_mm = ?",
        (rid, a, b),
    ).fetchone()
    if exists:
        msgs.append(f"样例补检单（{rid} [{a},{b})）已存在，跳过")
    else:
        try:
            oid = create_reinspect_order(conn, rid, a, b)
            msgs.append(f"已开立样例补检单 #{oid}（{rid} [{a},{b})，待确认）")
        except ReinspectRejected as ex:
            msgs.append(f"样例补检单跳过：{'; '.join(ex.errors)}")
    return msgs
