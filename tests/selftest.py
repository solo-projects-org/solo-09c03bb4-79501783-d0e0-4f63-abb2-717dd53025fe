#!/usr/bin/env python3
"""交付前自测：对照需求逐项验证。运行：python3 tests/selftest.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import db as dbmod          # noqa: E402
from app import services as svc      # noqa: E402

CHECKS = 0


def ok(name):
    global CHECKS
    CHECKS += 1
    print(f"ok {CHECKS:2d} - {name}")


def fresh_conn():
    path = os.path.join(tempfile.mkdtemp(prefix="foiltest-"), "t.db")
    dbmod.init_db(path)
    return dbmod.connect(path)


def seg(st, ref, s, e, rev=0):
    return dict(source_type=st, source_ref=ref, start_raw=str(s), end_raw=str(e), reversed=rev)


def commit_ok(conn, roll_id, segs):
    conn.execute("BEGIN IMMEDIATE")
    try:
        r = svc.commit_order(conn, roll_id, segs)
        conn.execute("COMMIT")
        return r
    except Exception:
        conn.execute("ROLLBACK")
        raise


def commit_err(conn, roll_id, segs):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.commit_order(conn, roll_id, segs)
    except svc.OrderRejected as ex:
        conn.execute("ROLLBACK")
        return ex.errors
    conn.execute("ROLLBACK")
    raise AssertionError(f"应整单退回却成功了：{roll_id}")


def import_ok(conn, prows, irows):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.import_csvs(conn, prows, irows)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def import_err(conn, prows, irows):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.import_csvs(conn, prows, irows)
    except svc.ImportRejected as ex:
        conn.execute("ROLLBACK")
        return ex.errors
    conn.execute("ROLLBACK")
    raise AssertionError("应整批退回却成功了")


def query(conn, rid, a, b):
    conn.execute("BEGIN")
    try:
        r = svc.query_uninspected(conn, rid, a, b)
        conn.execute("COMMIT")
        return r
    except Exception:
        conn.execute("ROLLBACK")
        raise


def src_rows(conn, rid):
    return [tuple(r) for r in conn.execute(
        "SELECT start_mm, end_mm, parent_roll_id, parent_start_mm, parent_end_mm, orientation "
        "FROM source_map WHERE roll_id = ? ORDER BY start_mm", (rid,)).fetchall()]


def reinspect_create_ok(conn, rid, a, b):
    conn.execute("BEGIN IMMEDIATE")
    try:
        oid = svc.create_reinspect_order(conn, rid, a, b)
        conn.execute("COMMIT")
        return oid
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reinspect_create_err(conn, rid, a, b):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.create_reinspect_order(conn, rid, a, b)
    except svc.ReinspectRejected as ex:
        conn.execute("ROLLBACK")
        return ex.errors
    conn.execute("ROLLBACK")
    raise AssertionError(f"补检开单应退回却成功了：{rid} [{a},{b})")


def reinspect_confirm(conn, oid):
    conn.execute("BEGIN IMMEDIATE")
    try:
        r = svc.confirm_reinspect(conn, oid)
        conn.execute("COMMIT")
        return r
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reinspect_items(conn, oid):
    return [tuple(r) for r in conn.execute(
        "SELECT fstart_mm, fend_mm, parent_roll_id, parent_start_mm, parent_end_mm, orientation "
        "FROM reinspect_items WHERE order_id = ? ORDER BY seq", (oid,)).fetchall()]


def reinspect_cov_count(conn, oid):
    return conn.execute(
        "SELECT COUNT(*) c FROM reinspect_coverage WHERE order_id = ?", (oid,)
    ).fetchone()["c"]


def cov_rows(conn, rid):
    return [tuple(r) for r in conn.execute(
        "SELECT start_mm, end_mm, parent_roll_id, parent_start_mm, parent_end_mm, orientation "
        "FROM coverage WHERE roll_id = ? ORDER BY start_mm", (rid,)).fetchall()]


def ivtuples(result):
    return [(i["start"], i["end"], i["parent"], i["pstart"], i["pend"])
            for i in result["intervals"]]


SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "samples")

# ---------------------------------------------------------------- CSV 解析
rows, errs = svc.parse_parent_rolls_csv("roll_id,length_mm\nP1,1000\nP2, 2000\n")
assert rows == [("P1", 1000), ("P2", 2000)] and not errs
ok("母卷 CSV 正常解析（含空白容忍）")

_, errs = svc.parse_parent_rolls_csv("id,len\nP1,1000\n")
assert errs
ok("母卷 CSV 表头错误被拒")

_, errs = svc.parse_parent_rolls_csv("roll_id,length_mm\nP1,abc\nP2,100\nP2,200\nP3,-5\n")
assert len(errs) == 3
ok("母卷 CSV 非整数/重复/非正长度均被拒")

rows, errs = svc.parse_inspections_csv("roll_id,start_mm,end_mm\nP1,0,500\n")
assert rows == [("P1", 0, 500)] and not errs
_, errs = svc.parse_inspections_csv("roll_id,start_mm,end_mm\nP1,500,500\nP1,-1,5\n")
assert len(errs) == 2
ok("已检区间 CSV 解析与区间合法性校验")

# ---------------------------------------------------------------- 主场景
conn = fresh_conn()
with open(os.path.join(SAMPLES, "parent_rolls.csv"), encoding="utf-8-sig") as f:
    prows, perr = svc.parse_parent_rolls_csv(f.read())
with open(os.path.join(SAMPLES, "inspections.csv"), encoding="utf-8-sig") as f:
    irows, ierr = svc.parse_inspections_csv(f.read())
assert not perr and not ierr
import_ok(conn, prows, irows)
n = conn.execute("SELECT COUNT(*) c FROM parent_rolls").fetchone()["c"]
assert n == 3
ok("样例 CSV 导入：3 卷母卷入库")

r = commit_ok(conn, "F001", [seg("parent", "P1001", 4000, 9000),
                             seg("parent", "P1002", 0, 4000, rev=1)])
assert r["version"] == 1 and r["total_length_mm"] == 9000
assert cov_rows(conn, "F001") == [
    (1000, 3000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
ok("F001 建单：总长 9000，倒卷段未检区间映射正确（含方向位）")

r = commit_ok(conn, "F002", [seg("roll", "F001", 1000, 5000),
                             seg("parent", "P1003", 2000, 6000)])
assert r["total_length_mm"] == 8000
assert cov_rows(conn, "F002") == [
    (0, 2000, "P1001", 5000, 7000, 0),
    (5000, 8000, "P1003", 3000, 6000, 0),
]
ok("F002 引用已接成的 F001：经中间卷追溯到母卷区间")

res = query(conn, "F002", 0, 8000)
assert ivtuples(res) == [(0, 2000, "P1001", 5000, 7000),
                         (5000, 8000, "P1003", 3000, 6000)]
ok("整卷查询：未检区间 + 母卷号 + 母卷区间")

res = query(conn, "F002", 1500, 6000)
assert ivtuples(res) == [(1500, 2000, "P1001", 6500, 7000),
                         (5000, 6000, "P1003", 3000, 4000)]
ok("短段查询：按 [1500,6000) 裁剪，母卷区间同步换算")

res = query(conn, "F001", 8500, 9000)
assert ivtuples(res) == [(8500, 9000, "P1002", 0, 500)]
ok("倒卷段查询：成品卷 [8500,9000) 对应母卷反向区间 [0,500)")

# 双重倒卷复合：R1 倒接 P1002，R2 再倒接 R1
commit_ok(conn, "R1", [seg("parent", "P1002", 0, 2000, rev=1)])
commit_ok(conn, "R2", [seg("roll", "R1", 0, 2000, rev=1)])
assert cov_rows(conn, "R2") == [(0, 1000, "P1002", 0, 1000, 0)]
ok("双重倒卷：方向位异或复合，区间映射还原为同向")

# ---------------------------------------------------------------- 整单退回
errs = commit_err(conn, "F001", [seg("roll", "F001", 0, 100)])
assert any("循环" in e for e in errs)
ok("自引用 → 循环引用整单退回")

errs = commit_err(conn, "F001", [seg("roll", "F002", 0, 100)])
assert any("循环" in e for e in errs)
ok("间接循环（F001←F002←F001）整单退回")

errs = commit_err(conn, "F003", [seg("parent", "P1001", 0, 99999)])
assert any("越界" in e for e in errs)
ok("母卷裁段越界整单退回")

errs = commit_err(conn, "F003", [seg("roll", "F001", 0, 99999)])
assert any("越界" in e for e in errs)
ok("引用成品卷裁段越界整单退回")

errs = commit_err(conn, "F003", [seg("parent", "NOPE", 0, 100),
                                 seg("roll", "ALSO_NOPE", 0, 100)])
assert len(errs) == 2
ok("来源不存在的裁段整单退回（错误逐段列出）")

errs = commit_err(conn, "F003", [])
assert errs
ok("空接卷单退回")

errs = commit_err(conn, "F003", [seg("parent", "P1001", 500, 500)])
assert errs
ok("起点≥终点退回")

assert cov_rows(conn, "F001") == [
    (1000, 3000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
assert query(conn, "F001", 0, 9000)["order"]["version"] == 1
ok("多次退回后 F001 数据与查询结果保持原样（查询沿用原数据）")

# ---------------------------------------------------------------- 更正与下游跳过
r = commit_ok(conn, "F001", [seg("parent", "P1001", 3000, 8000),
                             seg("parent", "P1002", 0, 4000, rev=1)])
assert r["version"] == 2
assert cov_rows(conn, "F001") == [
    (2000, 4000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
ok("整张更正 F001：版本升至 v2，新覆盖立即生效")

res = query(conn, "F001", 0, 9000)
assert ivtuples(res) == [(2000, 4000, "P1001", 5000, 7000),
                         (8000, 9000, "P1002", 0, 1000)]
ok("更正后查询立即按新单供数")

res = query(conn, "F002", 0, 8000)
assert ivtuples(res) == [(0, 2000, "P1001", 5000, 7000),
                         (5000, 8000, "P1003", 3000, 6000)]
ok("下游卷 F002 覆盖未重算（按需求跳过），仍为其提交时快照")

# ---------------------------------------------------------------- 导入守卫
errs = import_err(conn, [("P1001", 100)], [])
assert any("越界" in e for e in errs)
length = conn.execute("SELECT length_mm FROM parent_rolls WHERE roll_id='P1001'").fetchone()[0]
assert length == 12000
ok("导入使已提交裁段越界 → 整批退回，原长度不变")

before = conn.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"]
errs = import_err(conn, [], [("P1002", 0, 99999)])
after = conn.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"]
assert errs and before == after
ok("已检区间超出卷长 → 整批退回，原数据不变")

import_ok(conn, [], [("P1002", 0, 8000)])
res = query(conn, "F001", 8000, 9000)
assert ivtuples(res) == []
ok("重导已检区间后全量重算：F001 倒卷段变为全检")

import_ok(conn, [], [("P1002", 1000, 8000)])  # 还原样例

# ---------------------------------------------------------------- 查询快照隔离
conn2 = dbmod.connect(conn.execute("PRAGMA database_list").fetchone()[2])
conn.execute("BEGIN")
snap1 = svc.query_uninspected(conn, "F001", 0, 9000)
commit_ok(conn2, "F001", [seg("parent", "P1001", 0, 5000)])  # v3，全检无未检
snap2 = svc.query_uninspected(conn, "F001", 0, 9000)
assert ivtuples(snap1) == ivtuples(snap2) and snap2["order"]["version"] == 2
conn.execute("COMMIT")
ok("一次查询（读事务）内不受并发改单影响：同一已提交状态")

res = query(conn, "F001", 0, 5000)
assert res["order"]["version"] == 3 and res["intervals"] == []
ok("新事务立即看到 v3 新单数据（更正成功后立即供数）")
conn2.close()

# ---------------------------------------------------------------- 查询校验
try:
    query(conn, "NOPE", 0, 1)
    raise AssertionError("应报卷不存在")
except svc.QueryError:
    ok("查询不存在的成品卷报错")

try:
    query(conn, "F001", 0, 99999)
    raise AssertionError("应报范围越界")
except svc.QueryError:
    ok("查询范围超出卷长报错")

# ---------------------------------------------------------------- 样例幂等
conn3 = fresh_conn()
conn3.execute("BEGIN IMMEDIATE")
msgs1 = svc.load_sample(conn3, SAMPLES)
conn3.execute("COMMIT")
conn3.execute("BEGIN IMMEDIATE")
msgs2 = svc.load_sample(conn3, SAMPLES)
conn3.execute("COMMIT")
v = conn3.execute("SELECT version FROM splice_orders WHERE roll_id='F001'").fetchone()[0]
assert v == 1 and any("跳过" in m for m in msgs2)
assert cov_rows(conn3, "F002") == [
    (0, 2000, "P1001", 5000, 7000, 0),
    (5000, 8000, "P1003", 3000, 6000, 0),
]
ok("load_sample 幂等：重复载入不覆盖已有接卷单")

conn.close()
conn3.close()

# ================================================================ 补检单
rc = fresh_conn()
import_ok(rc, prows, irows)
commit_ok(rc, "F001", [seg("parent", "P1001", 4000, 9000),
                       seg("parent", "P1002", 0, 4000, rev=1)])
commit_ok(rc, "F002", [seg("roll", "F001", 1000, 5000),
                       seg("parent", "P1003", 2000, 6000)])
commit_ok(rc, "R1", [seg("parent", "P1002", 0, 2000, rev=1)])
commit_ok(rc, "R2", [seg("roll", "R1", 0, 2000, rev=1)])
commit_ok(rc, "F003", [seg("parent", "P1001", 0, 2000),
                       seg("parent", "P1001", 2000, 4000)])

assert src_rows(rc, "F001") == [(0, 5000, "P1001", 4000, 9000, 0),
                                (5000, 9000, "P1002", 0, 4000, 1)]
assert src_rows(rc, "F002") == [(0, 4000, "P1001", 5000, 9000, 0),
                                (4000, 8000, "P1003", 2000, 6000, 0)]
ok("来源快照：建单时预计算，间接引用展开到母卷（含倒卷方向位）")

o1 = reinspect_create_ok(rc, "F002", 1500, 6500)
assert reinspect_items(rc, o1) == [(1500, 4000, "P1001", 6500, 9000, 0),
                                   (4000, 6500, "P1003", 2000, 4500, 0)]
ok("补检开单：跨裁段、经 F001 间接引用，母卷位置按当时接卷单记下")

o2 = reinspect_create_ok(rc, "F001", 4500, 5500)
assert reinspect_items(rc, o2) == [(4500, 5000, "P1001", 8500, 9000, 0),
                                   (5000, 5500, "P1002", 3500, 4000, 1)]
ok("补检开单：跨裁段含倒卷段，反向区间与方向位正确")

o3 = reinspect_create_ok(rc, "R2", 0, 2000)
assert reinspect_items(rc, o3) == [(0, 2000, "P1002", 0, 2000, 0)]
ok("补检开单：双重倒卷方向位异或复合，还原为同向")

o4 = reinspect_create_ok(rc, "F003", 500, 3500)
assert reinspect_items(rc, o4) == [(500, 3500, "P1001", 500, 3500, 0)]
ok("补检开单：同母卷相邻分段规范化合并为一段")

commit_ok(rc, "F005", [seg("parent", "P1002", 2000, 4000, rev=1),
                       seg("parent", "P1002", 0, 2000, rev=1)])
o12 = reinspect_create_ok(rc, "F005", 500, 3500)
assert reinspect_items(rc, o12) == [(500, 3500, "P1002", 500, 3500, 1)]
ok("补检开单：相邻倒卷段按反向连续性规范化合并")

r1 = reinspect_confirm(rc, o1)
assert r1["status"] == "confirmed" and not r1["repeated"]
assert reinspect_cov_count(rc, o1) == 2
res = query(rc, "F002", 0, 8000)
assert ivtuples(res) == [(0, 1500, "P1001", 5000, 6500),
                         (6500, 8000, "P1003", 4500, 6000)]
assert [(d["start"], d["end"], d["parent"], d["pstart"], d["pend"])
        for d in res["deducted"]] == [(1500, 2000, "P1001", 6500, 7000),
                                      (5000, 6500, "P1003", 3000, 4500)]
res = query(rc, "F001", 0, 9000)
assert ivtuples(res) == [(1000, 2500, "P1001", 5000, 6500),
                         (8000, 9000, "P1002", 0, 1000)]
ok("确认成功：各卷未检查询沿用接卷快照，按母卷坐标扣除补检覆盖")

o5 = reinspect_create_ok(rc, "F001", 8500, 9000)
assert reinspect_items(rc, o5) == [(8500, 9000, "P1002", 0, 500, 1)]
reinspect_confirm(rc, o5)
res = query(rc, "F001", 8000, 9000)
assert ivtuples(res) == [(8000, 8500, "P1002", 500, 1000)]
ok("倒卷段补检：母卷坐标扣除后按反向映射回成品卷坐标")

r1b = reinspect_confirm(rc, o1)
assert r1b["status"] == "confirmed" and r1b["repeated"]
assert r1b["messages"] == r1["messages"]
assert reinspect_cov_count(rc, o1) == 2
ok("重复确认返回原结果：不重复写入补检覆盖")

import_ok(rc, [], [("P1001", 0, 5000), ("P1001", 7000, 12000)])
res = query(rc, "F002", 0, 8000)
assert ivtuples(res) == [(0, 1500, "P1001", 5000, 6500),
                         (6500, 8000, "P1003", 4500, 6000)]
ok("重导相同已检 CSV 后补检仍生效（扣除结果不变）")

import_ok(rc, [], [("P1003", 0, 6000)])
res = query(rc, "F002", 0, 8000)
assert ivtuples(res) == [(0, 1500, "P1001", 5000, 6500)]
ok("重导已检 CSV（P1003 全检）后：新 CSV 生效且补检扣除仍生效")

commit_ok(rc, "F003", [seg("parent", "P1001", 0, 4000)])  # 两段并一段，对应关系不变
r4 = reinspect_confirm(rc, o4)
assert r4["status"] == "confirmed"
ok("只改分段（两段并一段）、实际对应关系没变：仍可确认")

o6 = reinspect_create_ok(rc, "F001", 1000, 3000)
commit_ok(rc, "F001", [seg("parent", "P1001", 4000, 9000),
                       seg("parent", "P1002", 4000, 8000, rev=1)])  # 只动倒卷段
r6 = reinspect_confirm(rc, o6)
assert r6["status"] == "confirmed"
ok("只改别处裁段（补检范围外）、对应关系没变：仍可确认")

o7 = reinspect_create_ok(rc, "F001", 1000, 3000)
commit_ok(rc, "F001", [seg("parent", "P1001", 3000, 8000),
                       seg("parent", "P1002", 4000, 8000, rev=1)])  # 范围内坐标平移
n_insp = rc.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"]
res_before = ivtuples(query(rc, "F001", 0, 9000))
r7 = reinspect_confirm(rc, o7)
assert r7["status"] == "rejected" and any("不一致" in m for m in r7["messages"])
assert reinspect_cov_count(rc, o7) == 0
assert rc.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"] == n_insp
assert cov_rows(rc, "F001") == [(2000, 4000, "P1001", 5000, 7000, 0)]
assert ivtuples(query(rc, "F001", 0, 9000)) == res_before
ok("母卷坐标有变：整单退回，已检数据照旧（无补检覆盖、已检区间与查询结果不变）")

o8 = reinspect_create_ok(rc, "F001", 1000, 3000)
commit_ok(rc, "F001", [seg("parent", "P1001", 3000, 8000, rev=1),
                       seg("parent", "P1002", 4000, 8000, rev=1)])  # 方向翻转
r8 = reinspect_confirm(rc, o8)
assert r8["status"] == "rejected" and reinspect_cov_count(rc, o8) == 0
ok("方向有变（顺接改倒卷）：整单退回")

o10 = reinspect_create_ok(rc, "F003", 0, 4000)
commit_ok(rc, "F003", [seg("parent", "P1001", 0, 2000)])  # 总长缩短，尾部无来源
r10 = reinspect_confirm(rc, o10)
assert r10["status"] == "rejected" and any("找不到来源" in m for m in r10["messages"])
assert reinspect_cov_count(rc, o10) == 0
ok("范围内有一段找不到来源：整单退回")

r10b = reinspect_confirm(rc, o10)
assert r10b["status"] == "rejected" and r10b["repeated"]
assert r10b["messages"] == r10["messages"]
ok("退回后重复确认：返回原退回结果，状态不再变化")

errs = reinspect_create_err(rc, "NOPE", 0, 100)
assert any("不存在" in e for e in errs)
errs = reinspect_create_err(rc, "F001", 0, 99999)
assert any("不合法" in e for e in errs)
errs = reinspect_create_err(rc, "F001", 500, 500)
assert errs
ok("补检开单校验：卷不存在、范围越界、区间非法均退回且不落库")

o11 = reinspect_create_ok(rc, "F002", 0, 2000)  # F001 已改到 v4，F002 快照不变
assert reinspect_items(rc, o11) == [(0, 2000, "P1001", 5000, 7000, 0)]
r11 = reinspect_confirm(rc, o11)
assert r11["status"] == "confirmed"
ok("上游卷改单不影响下游卷快照：下游补检按其提交时对应关系确认")

rc.close()

# ================================================================ 网页（HTTP）自测
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="foilweb-")
from app.app import create_app  # noqa: E402

web = create_app()
web.testing = True
c = web.test_client()

r = c.post("/sample", follow_redirects=True)
assert r.status_code == 200 and "样例补检单" in r.get_data(as_text=True)
ok("网页：载入样例数据自动开立样例补检单")

r = c.get("/reinspect")
assert r.status_code == 200 and "F002" in r.get_data(as_text=True) \
    and "[1500, 6500)" in r.get_data(as_text=True)
ok("网页：补检单列表显示样例单")

r = c.get("/reinspect/1")
text = r.get_data(as_text=True)
assert r.status_code == 200 and "P1001" in text and "[6500, 9000)" in text \
    and "待确认" in text
ok("网页：补检单详情显示开单记下的母卷位置")

r = c.post("/reinspect/1/confirm", follow_redirects=True)
assert r.status_code == 200 and "已确认" in r.get_data(as_text=True)
ok("网页：确认补检单成功")

r = c.get("/query?roll_id=F002&start=1500&end=6500")
assert "全部已检" in r.get_data(as_text=True)
ok("网页：确认后该范围未检查询全部扣除")

r = c.get("/query?roll_id=F002&start=0&end=8000")
text = r.get_data(as_text=True)
assert "[0, 1500)" in text and "扣除已确认补检" in text
ok("网页：整卷查询显示扣除后的未检区间与扣除提示")

r = c.post("/reinspect/1/confirm", follow_redirects=True)
assert "重复确认" in r.get_data(as_text=True)
ok("网页：重复确认返回原结果提示")

r = c.post("/reinspect/new", data={"roll_id": "F002", "start": "0", "end": "99999"})
assert r.status_code == 400
ok("网页：补检开单范围越界返回 400")

r = c.get("/")
assert "补检单" in r.get_data(as_text=True)
ok("网页：总览显示补检单卡片")

print(f"\n全部 {CHECKS} 项自测通过")
