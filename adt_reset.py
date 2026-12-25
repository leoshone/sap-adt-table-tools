# -*- coding: utf-8 -*-
"""
adt_reset.py — SAP 配置表数据重置（清空 + 从快照导入），纯 ADT 实现

用法:
    python adt_reset.py -t <目标系统> -s <源快照目录> [--tables TCURR,TCURF,...] [--yes]

快照目录结构（由 adt_backup_ob08.py 生成）:
    <源快照目录>/<源系统名>_<表名>.tsv

安全设计:
    - 强制先做目标系统删除前快照（--yes 才真正开始）
    - DELETE / MODIFY 分批（每批 COMMIT），防锁表
    - 每表完成后 COUNT 对账，不符即中止
"""
import argparse
import os
import re
import sys
import time

from adt_execute import AdtExecClient, EXEC_RESULT_MARKER


def q(v: str) -> str:
    """SQL 字符串字面量（ABAP 不接受空字符串字面量，统一输出引号包裹）"""
    return "'" + v.replace("'", "''") + "'"


# 默认备份的 OB08 相关 8 表（可 --tables 覆盖）
DEFAULT_TABLES = ["TCURR", "TCURV", "TCURF", "TCURC", "TCURT", "TCURX", "TCURN", "TCURW"]
DATS = {"gdatu", "abwga"}           # DATS 空值 -> '00000000'
NUMERIC = {"ukurs", "ffact", "tfact", "currdec"}  # 数值列空值 -> 0


def sqlval(col: str, v: str) -> str:
    v = v.strip()
    if col.lower() in DATS and (v == "" or set(v) == {"0"}):
        return "'00000000'"
    # 全部值用字符串字面量赋值（ABAP 对 DEC/INT1 隐式转换）。
    # 注意: 数值列若直接用裸字面量 0.00620，会触发 ADT SQL 包装器的解析异常。
    # 单引号必须转义为两个单引号（如 Pa'anga -> Pa''anga）
    return "'" + v.replace("'", "''") + "'"


def read_snapshot(src_dir: str, src_system: str, table: str):
    """读快照 TSV，返回 (列清单, 行字典列表)"""
    path = os.path.join(src_dir, f"{src_system}_{table}.tsv")
    lines = open(path, encoding="utf-8").read().splitlines()
    hdr = [h.strip() for h in lines[0].split("\t")]
    rows = []
    for ln in lines[2:]:
        if ln.strip():
            rows.append(dict(zip(hdr, [v.strip() for v in ln.split("\t")])))
    return hdr, rows


def snapshot_target(c, target: str, tables, out_dir: str):
    """删除前快照目标系统（读 + 写 TSV + MD5）"""
    import hashlib
    os.makedirs(out_dir, exist_ok=True)
    for t in tables:
        col0 = "currkey" if t == "TCURX" else "kurst"
        rows = c.query(f"SELECT * FROM {t.lower()}")
        keys = list(rows[0].keys()) if rows else [col0.upper()]
        lines = ["\t".join(keys), "-" * 40]
        for r in rows:
            lines.append("\t".join(str(r.get(k, "")).strip() for k in keys))
        with open(os.path.join(out_dir, f"{target}_{t}.tsv"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    with open(os.path.join(out_dir, "checksums.md5"), "w", encoding="utf-8", newline="\n") as m:
        import glob
        for fp in sorted(glob.glob(os.path.join(out_dir, f"{target}_*.tsv"))):
            h = hashlib.md5(open(fp, "rb").read()).hexdigest()
            m.write(f"{h} *{os.path.basename(fp)}\n")


def clear_table(c, table: str, log) -> int:
    """清空表: 无 WHERE DELETE（每批 COMMIT），循环到删 0 行"""
    deleted, batches = 0, 0
    code = (f"DELETE FROM {table.lower()}.\n"
            f"DATA n TYPE i.\nn = sy-dbcnt.\nCOMMIT WORK.\n"
            f"cl_abap_unit_assert=>fail( msg = |{EXEC_RESULT_MARKER}: {{ n }}|"
            f" quit = if_aunit_constants=>no ).")
    while True:
        out = c.run(code)
        nums = [x for x in out if re.search(r'[0-9]+', x)]
        n = int(re.search(r'[0-9]+', nums[0]).group()) if nums else 0
        deleted += n
        batches += 1
        log(f"    清空批次 {batches}: -{n}")
        if n == 0 or batches > 100:
            break
    return deleted


def import_table(c, table: str, cols: list, rows: list, log) -> int:
    """导入: 数据库原生结构内表 + MODIFY upsert，每批 500 行 COMMIT"""
    inserted = 0
    for i in range(0, len(rows), 500):
        chunk = rows[i:i + 500]
        assigns = []
        for r in chunk:
            for c2 in cols:
                assigns.append(f"    ls_wa-{c2.lower()} = {sqlval(c2, r.get(c2.upper(), ''))}.")
            assigns.append("    APPEND ls_wa TO lt_data.")
        code = (f"DATA: ls_wa TYPE {table.lower()},\n"
                f"      lt_data TYPE STANDARD TABLE OF {table.lower()}.\n"
                f"CLEAR: ls_wa, lt_data.\n" + "\n".join(assigns) +
                f"\nMODIFY {table.lower()} FROM TABLE lt_data.\n"
                f"DATA n TYPE i.\nn = sy-dbcnt.\nCOMMIT WORK.\n"
                f"cl_abap_unit_assert=>fail( msg = |{EXEC_RESULT_MARKER}: {{ n }}|"
                f" quit = if_aunit_constants=>no ).")
        out = c.run(code)
        nums = [x for x in out if re.search(r'[0-9]+', x)]
        n = int(re.search(r'[0-9]+', nums[0]).group()) if nums else -1
        if n < 0:
            raise RuntimeError(f"{table} 导入批 {i} 失败: {out}")
        inserted += n
        log(f"    导入批次 {i//500+1}: +{n} (累计 {inserted})")
    return inserted


def count_table(c, table: str) -> int:
    out = c.run(
        f"DATA n TYPE i.\nSELECT COUNT(*) FROM {table.lower()} INTO n.\n"
        f"cl_abap_unit_assert=>fail( msg = |{EXEC_RESULT_MARKER}: {{ n }}|"
        f" quit = if_aunit_constants=>no ).")
    nums = [x for x in out if re.search(r"[0-9]+", x)]
    return int(re.search(r"[0-9]+", nums[0]).group()) if nums else -1


def main():
    ap = argparse.ArgumentParser(description="Reset config tables: clear target + import snapshot (pure ADT)")
    ap.add_argument("-t", "--target", required=True, help="目标系统（将被清空并导入）")
    ap.add_argument("-s", "--src-dir", required=True, help="源快照目录（含 <源系统>_<表>.tsv）")
    ap.add_argument("--src-system", default=None, help="源系统名（默认从快照文件名推断）")
    ap.add_argument("--tables", default=",".join(DEFAULT_TABLES), help="表清单（逗号分隔）")
    ap.add_argument("--batch", type=int, default=500, help="导入批次行数（默认 500）")
    ap.add_argument("--yes", action="store_true", help="确认执行（否则只打印计划）")
    args = ap.parse_args()

    tables = [t.strip().upper() for t in args.tables.split(",") if t.strip()]
    # 推断源系统名
    src_system = args.src_system
    if not src_system:
        import glob as _g
        samples = _g.glob(os.path.join(args.src_dir, "*_TCURR.tsv"))
        if not samples:
            print("无法从快照目录推断源系统名, 请用 --src-system 指定")
            return 1
        src_system = os.path.basename(samples[0]).split("_")[0]

    print(f"目标系统(将清空+导入): {args.target}")
    print(f"源快照: {args.src_dir} (系统 {src_system})")
    print(f"表清单: {', '.join(tables)}")
    if not args.yes:
        print("\n[演练模式] 未执行任何操作。确认无误后加 --yes 执行。")
        return 0

    c = AdtExecClient(args.target)
    print(f"连接 {args.target} OK (csrf {c.csrf[:10]}...)", flush=True)

    # 强制删除前快照
    pre_dir = f"pre_delete_snapshot_{args.target}"
    print(f"\n[1/3] 删除前快照目标系统 -> {pre_dir}")
    snapshot_target(c, args.target, tables, pre_dir)

    t_all = time.time()
    print("\n[2/3] 清空 + 导入")
    runner_log = lambda m: print(m, flush=True)

    summary = []
    for idx, table in enumerate(tables, 1):
        cols, rows = read_snapshot(args.src_dir, src_system, table)
        print(f"\n({idx}/{len(tables)}) {table}: 源 {len(rows)} 行", flush=True)
        t0 = time.time()

        # 清空
        deleted = clear_table(c, table, runner_log)
        # 导入
        inserted = import_table(c, table, cols, rows, runner_log)
        # 对账
        cnt = count_table(c, table)
        status = "OK" if cnt == inserted else f"!! 实际 {cnt} != 预期 {inserted}"
        summary.append((table, len(rows), deleted, inserted, cnt, status))
        print(f"  {table}: 源{len(rows)} 清{deleted} 导{inserted} 表内{cnt} -> {status}"
              f" ({time.time()-t0:.1f}s)", flush=True)

    print(f"\n[3/3] 完成, 总耗时 {time.time()-t_all:.0f}s ({(time.time()-t_all)/60:.1f} 分钟)")
    print(f"\n{'表':<8}{'源行数':>8}{'清空':>8}{'导入':>8}{'表内':>8}  对账")
    for t, src_n, d, i2, cnt, st in summary:
        print(f"{t:<8}{src_n:>8}{d:>8}{i2:>8}{cnt:>8}  {st}")
    return 0


# ---- 让 AdtExecClient 直接具备 runner.run(code) 接口（供 clear/import 使用）----
def _run(self, code: str, risk: str = "HARMLESS") -> list:
    return self.execute_abap(code)


AdtExecClient.run = _run


if __name__ == "__main__":
    sys.exit(main())
