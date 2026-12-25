# -*- coding: utf-8 -*-
"""
OB08 汇率配置表备份程序 —— 纯 ADT 版（不依赖 vsp CLI）

用法:
    python adt_backup_OB08.py -s PRD800 -o 输出目录

原理:
    直接调用 ADT 标准服务 POST /sap/bc/adt/datapreview/freestyle
    （HTTP Basic 认证 + CSRF token），无本地工具依赖。

服务端硬约束（实测踩坑, 详见函数注释）:
    1. 每次查询最多 100 行（强制 UP TO 100, 无法调大）→ 全量靠游标分批
    2. 无 OFFSET; ORDER BY + 复合 WHERE + CASE 组合会触发服务端 SQL 包装 bug
       → 翻页查询不带 ORDER BY, 用 WHERE 键游标推进, 游标取批内键的 max
       （集合上不重不漏, 不依赖返回顺序）
    3. 列式 XML 响应: CHAR 空格列(如 X 标志)为空时该行 <data> 元素【不输出】,
       多列解析必然错位 → 非键列统一包 case when col is initial then 'NUL' ... 还原
    4. SELECT 列表中 CASE 表达式最多 3 个, 超过触发解析截断
       → 按列分轮查询, 每轮 = 全部键列 + 最多 3 个 guard 列, 轮间按键 join
    5. 表达式中不能出现空字符串字面量 ''（"empty character literal" 拒绝）
    6. 数值列(DEC)/日期列(DATS)/键列实测总是输出, 无需 guard
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

import requests
import urllib3

urllib3.disable_warnings()

# 本机 shell 注入的代理会对 SAP 自签证书做校验导致 502，须清除直连
for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
    os.environ.pop(k, None)

CFG_PATH = os.environ.get("VSP_CONFIG", os.path.expanduser("~/.vsp.json"))
ACCEPT = "application/vnd.sap.adt.datapreview.table.v1+xml"
BATCH = 100        # 服务端单次返回硬上限
GUARD_PER_ROUND = 1  # CASE 表达式服务端解析上限
NUL = "NUL"        # 空值占位（写出前还原为空串）

# 各表主键（不含语义上恒定的 mandt 仍保留, 游标需要）与完整列清单
TABLES = {
    "TCURR": {
        "keys": ["mandt", "kurst", "fcurr", "tcurr", "gdatu"],
        "cols": ["mandt", "kurst", "fcurr", "tcurr", "gdatu", "ukurs", "ffact", "tfact"],
        # 全列为键+DATS+DEC, 实测无空值缺失, 特殊处理（币对两层翻页更快）
        "special": "tcurr",
    },
    "TCURV": {
        "keys": ["mandt", "kurst"],
        "cols": ["mandt", "kurst", "xinvr", "bwaer", "xbwrl", "gkuzu", "bkuzu", "xfixd", "xeuro", "xnorl"],
    },
    "TCURF": {
        "keys": ["mandt", "kurst", "fcurr", "tcurr", "gdatu"],
        "cols": ["mandt", "kurst", "fcurr", "tcurr", "gdatu", "ffact", "tfact", "abwct", "abwga"],
    },
    "TCURC": {
        "keys": ["mandt", "waers"],
        "cols": ["mandt", "waers", "isocd", "altwr", "gdatu", "xprimary"],
    },
    "TCURT": {
        "keys": ["mandt", "spras", "waers"],
        "cols": ["mandt", "spras", "waers", "ltext", "ktext"],
    },
    "TCURX": {
        "keys": ["currkey"],
        "cols": ["currkey", "currdec"],
    },
    "TCURN": {
        "keys": ["mandt", "fcurr", "tcurr", "gdatu"],
        "cols": ["mandt", "fcurr", "tcurr", "gdatu", "notation"],
    },
    "TCURW": {
        "keys": ["mandt", "spras", "kurst"],
        "cols": ["mandt", "spras", "kurst", "curvw"],
    },
}


class AdtClient:
    """最小 ADT 客户端：登录 + CSRF + freestyle 查询"""

    def __init__(self, system: str):
        cfg = json.load(open(CFG_PATH, encoding="utf-8"))
        scfg = cfg["systems"][system]
        self.base = scfg["url"]
        s = requests.Session()
        s.auth = (scfg["user"], scfg["password"])
        s.verify = False
        self.s = s
        self.mandt = scfg.get("client", "000")
        r = s.get(f"{self.base}/sap/bc/adt/datapreview/freestyle",
                  headers={"x-csrf-token": "fetch"}, timeout=30)
        self.csrf = r.headers.get("x-csrf-token", "")

    def query(self, sql: str) -> list:
        """执行 SELECT。返回 list[dict]; 每列 data 数相同（调用方须用 guard 保证）。"""
        r = self.s.post(f"{self.base}/sap/bc/adt/datapreview/freestyle",
                        data=sql.encode("utf-8"),
                        headers={"Content-Type": "application/xml",
                                 "Accept": ACCEPT,
                                 "x-csrf-token": self.csrf},
                        timeout=120)
        if r.status_code >= 400:
            m = re.search(r"<message[^>]*>(.*?)</message>", r.text)
            raise RuntimeError(f"HTTP {r.status_code}: {m.group(1) if m else r.text[:120]}")
        cols = []
        for cb in re.findall(r"<dataPreview:columns>(.*?)</dataPreview:columns>", r.text, re.S):
            nm = re.search(r'name="([^"]+)"', cb).group(1)
            vals = re.findall(r"<dataPreview:data>(.*?)</dataPreview:data>", cb)
            cols.append((nm, vals))
        if not cols:
            return []
        n = min(len(v) for _, v in cols)  # guard 后各列等长; min 防御
        return [{nm: (vals[i] if i < len(vals) else "") for nm, vals in cols}
                for i in range(n)]



    def query_rows(self, sql: str, rows: int = 50000) -> list:
        """大容量查询(rowNumber 参数突破 100 行上限)。列式解析, 各列 data 数须一致
        (由调用方保证: 非键 CHAR 列必须 guard)。"""
        r = self.s.post(f"{self.base}/sap/bc/adt/datapreview/freestyle",
                        params={'rowNumber': str(rows)},
                        data=sql.encode('utf-8'),
                        headers={'Content-Type': 'application/xml',
                                 'Accept': ACCEPT,
                                 'x-csrf-token': self.csrf},
                        timeout=300)
        if r.status_code >= 400:
            m = re.search(r'<message[^>]*>(.*?)</message>', r.text)
            raise RuntimeError(f'HTTP {r.status_code}: {m.group(1) if m else r.text[:120]}')
        cols = []
        for cb in re.findall(r'<dataPreview:columns>(.*?)</dataPreview:columns>', r.text, re.S):
            nm = re.search(r'name="([^"]+)"', cb).group(1)
            vals = re.findall(r'<dataPreview:data>(.*?)</dataPreview:data>', cb)
            cols.append((nm, vals))
        if not cols:
            return []
        n = min(len(v) for _, v in cols)
        return [{nm: (vals[i] if i < len(vals) else '') for nm, vals in cols} for i in range(n)]


def quote(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def like_w(base_w: str) -> str:
    """把 WHERE 中的 = 比较改为 LIKE(值含 * 时 = 会触发服务端 bug; LIKE 中 * 为普通字符)"""
    return re.sub(r"(\w+) = ('(?:[^']|'')*')", r"\1 LIKE \2", base_w)


def _distinct_all(c: AdtClient, table: str, col: str, prefix: str) -> list:
    """DISTINCT 单列全量: 字母区间分段保证每段 < 100 行(乱序安全)。
    段划分: 首字符 A-Z0-9 二级细分, 段内超 100 则按次字符继续细分(递归一层)。"""
    import string
    charset = string.ascii_uppercase + string.digits
    out = []
    for ch in charset:
        out.extend(_distinct_range(c, table, col, prefix, ch, ch))
    # 兜底: 字符串序 > 'Z' 的值(ZAR 等以 Z 开头会落在 > 'Z' 区间? 否, Z 本身在 A-Z 段)
    # SAP 字符串序: 'Zxx' > 'Z' 单字符区间上界是 chr(ord('Z')+1)='[', 故 'ZAR' in [Z,[) 已覆盖。
    # 真正的 > 'Z' 首字符(如小写/特殊) 用不等式兜底:
    # 兜底: > 'Z' 与 < '0' 两次独立查询(带前缀时 OR+括号触发解析 bug, 不能合并)
    for extra in (f"{col} > {quote('Z')}", f"{col} < {quote('0')}"):
        w = f"{prefix} AND {extra}" if prefix else extra
        try:
            rest = c.query(f"SELECT DISTINCT {col} FROM {table} WHERE {w}")
            out.extend(r[col.upper()] for r in rest)
        except RuntimeError:
            pass  # 某些表无此类值/表达式限制, 忽略
    seen, uniq = set(), []
    for v in out:
        if v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


def _distinct_range(c: AdtClient, table: str, col: str, prefix: str, lo: str, hi: str,
                    depth: int = 0) -> list:
    """取 col in [lo..., hi...) 的 DISTINCT 全量; 超 100 按次字符细分"""
    conds = []
    if prefix:
        conds.append(prefix)
    conds.append(f"{col} >= {quote(lo)}")
    conds.append(f"{col} < {quote(chr(ord(hi) + 1))}")
    w = "WHERE " + " AND ".join(conds)
    batch = c.query(f"SELECT DISTINCT {col} FROM {table} {w}")
    if len(batch) < BATCH or depth >= 2:
        return [r[col.upper()] for r in batch]
    # 细分: 按次字符
    out = []
    for ch in string.ascii_uppercase + string.digits:
        out.extend(_distinct_range(c, table, col, prefix, lo + ch, lo + chr(ord(ch) + 1) if ch != '9' else lo + ':', depth + 1))
    return out


def guard(col: str, numeric: bool = False) -> str:
    """空值占位包装（含 as 别名; 表达式列表混用裸列时服务端要求全部有别名）。
    numeric=True 用于 DEC/DATS 数值列: 占位用 0 保持类型兼容（DEC 空值语义即 0）。
    实测 TCURR 数值列全非空, 数值 guard 主要用于 TCURF 的 abwct(CHAR) 之外防御。"""
    if numeric:
        return f"case when {col} is initial then 0 else {col} end as {col}"
    return f"case when {col} is initial then '{NUL}' else {col} end as {col}"


# 数值/日期列集合（guard 用数字占位; 这些列实测总有输出, guard 只是类型兼容防御）
NUMERIC_COLS = {"ukurs", "ffact", "tfact", "currdec"}


def fetch_table(c: AdtClient, table: str, keys: list, cols: list, log=print):
    """通用全量拉取 v2: 利用 rowNumber 参数一次拉整表(实测可突破 100 行上限),
    CHAR 空格列按轮 guard(每轮<=2 CASE, 规避服务端截断), 轮间按键 join。
    每表 1~4 次查询, 秒级完成。"""
    keys_l = [k.lower() for k in keys]
    nonkey = [c2 for c2 in cols if c2.lower() not in keys_l]
    # 分轮: 每轮最多 2 个 guard(CHAR)列 + 任意多裸列(数值键外列)
    char_cols = [c2 for c2 in nonkey if c2.lower() not in NUMERIC_COLS]
    num_cols = [c2 for c2 in nonkey if c2.lower() in NUMERIC_COLS]
    rounds = []
    if num_cols:
        rounds.append(num_cols)
    i = 0
    while i < len(char_cols):
        rounds.append(char_cols[i:i + GUARD_PER_ROUND])
        i += GUARD_PER_ROUND
    if not rounds:
        rounds = [[]]

    t0 = time.time()
    qn = 0
    merged = None  # {键tuple: row-dict}
    for rd in rounds:
        sel_items = keys_l + [guard(c2, numeric=c2.lower() in NUMERIC_COLS)
                              for c2 in rd if c2.lower() not in NUMERIC_COLS]                     + [c2 for c2 in rd if c2.lower() in NUMERIC_COLS]
        rows = c.query_rows(f"SELECT {', '.join(sel_items)} FROM {table}")
        qn += 1
        if len(rows) == BATCH:
            raise RuntimeError(f"{table}: rowNumber 参数未生效(仅返回 100 行), 服务端行为可能已变化")
        idx = {tuple(r[k.upper()] for k in keys_l): r for r in rows}
        if merged is None:
            merged = idx
        else:
            if set(merged) != set(idx):
                raise RuntimeError(f"{table}: 轮间键集合不一致({len(merged)} vs {len(idx)}), 查询间隙数据变动")
            for k, r in idx.items():
                merged[k].update(r)
    rows_out = list(merged.values())
    for r in rows_out:
        for k, v in r.items():
            if v == NUL:
                r[k] = ''
            elif v == '0' and k.upper() in ('GDATU', 'ABWGA', 'ABWCT'):
                pass
    # DATS 空值输出为 '00000000'(SAP 初始日期惯例, 与 vsp 输出一致)
    dats_cols = {c2.upper() for c2 in cols
                 if c2.lower() in ('gdatu', 'abwga')}
    for r in rows_out:
        for k in dats_cols:
            if r.get(k) == '':
                r[k] = '00000000'
    log(f"  {table}: {len(rows_out)} 行, {qn} 次查询, {time.time()-t0:.1f}s")
    return rows_out


def decompose(cursor: tuple, keys_l: list) -> dict:
    return {k.upper(): v for k, v in zip(keys_l, cursor)}


def fetch_tcurr(c: AdtClient, log=print):
    """TCURR: 全列非空(键+DATS+DEC), SELECT * 单查询全量, 无错位风险。"""
    t0 = time.time()
    rows = c.query_rows("SELECT * FROM tcurr")
    if len(rows) == BATCH:
        raise RuntimeError("TCURR: rowNumber 参数未生效")
    log(f"  TCURR: {len(rows)} 行, 1 次查询, {time.time()-t0:.1f}s")
    return rows


def to_tsv(rows: list) -> str:
    if not rows:
        return ""
    import html
    keys = list(rows[0].keys())
    lines = ["\t".join(keys), "-" * 40]
    for r in rows:
        # XML 响应中的实体转义(&gt; &lt; &amp; 等)需解码为原字符
        lines.append("\t".join(html.unescape(str(r.get(k, ""))).strip() for k in keys))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="OB08 tables backup via pure ADT (no vsp)")
    ap.add_argument("-s", "--system", required=True, help="系统名(.vsp.json 的 key)")
    ap.add_argument("-o", "--outdir", required=True, help="输出目录")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    c = AdtClient(args.system)
    print(f"连接 {args.system} ({c.base}) OK, csrf={c.csrf[:12]}...", flush=True)

    t_start = time.time()
    timings = {}
    rowcounts = {}

    for table, spec in TABLES.items():
        t = time.time()
        if spec.get("special") == "tcurr":
            rows = fetch_tcurr(c, print)
        else:
            rows = fetch_table(c, table, spec["keys"], spec["cols"])
        timings[table] = time.time() - t
        rowcounts[table] = len(rows)
        with open(os.path.join(args.outdir, f"{args.system}_{table}.tsv"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(to_tsv(rows))

    import glob
    m5 = os.path.join(args.outdir, "checksums.md5")
    with open(m5, "w", encoding="utf-8", newline="\n") as m:
        for fp in sorted(glob.glob(os.path.join(args.outdir, f"{args.system}_*.tsv"))):
            h = hashlib.md5(open(fp, "rb").read()).hexdigest()
            m.write(f"{h} *{os.path.basename(fp)}\n")

    total = time.time() - t_start
    print(f"\n总耗时: {total:.1f}s ({total/60:.1f} 分钟)")
    for k2 in TABLES:
        print(f"  {k2}: {rowcounts[k2]} 行, {timings[k2]:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
