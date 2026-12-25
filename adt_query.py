# -*- coding: utf-8 -*-
"""
纯 Python 直调 SAP ADT 的表查询实现（脱离 vsp CLI）
已实测跑通。接口: POST /sap/bc/adt/datapreview/freestyle

要点（踩坑记录）:
  1. 认证: HTTP Basic（用户名/密码），无 SSO 也可用
  2. TLS: SAP 自签证书，verify=False；代理链路上若有做证书校验的网关会 502，
     本机需直连（清洗 HTTPS_PROXY 环境变量）或用信任自签证书的代理
  3. 会话/CSRF: 先 GET 同一路径带 x-csrf-token: fetch 拿 token（会返回 405 但没关系），
     后续 POST 带 x-csrf-token: <token>
  4. 请求体: 纯 SELECT SQL 文本（不是 XML！），服务端包装成
     SELECT ... INTO TABLE @DATA(LT_RESULT) UP TO N ROWS 执行
     - UP TO N ROWS 可写在自己的 SQL 里
     - 带 WHERE 条件会报 400（此接口对复杂 SQL 支持有限），过滤可用 HANA 风格? 未深究
  5. Accept 必须是 application/vnd.sap.adt.datapreview.table.v1+xml，否则 406
  6. 响应为【列式】XML: 每列一个 <dataPreview:columns> 块，
     metadata@name 是列名，<dataPreview:data> 按行序排列；totalRows 不可信（恒 0），
     行数 = 任一列的 data 元素个数
"""
import json
import os
import re
import sys

import requests
import urllib3

urllib3.disable_warnings()

# 清洗代理环境变量（本机 shell 注入的代理对自签证书做校验会 502）
for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
    os.environ.pop(k, None)

CFG_PATH = os.environ.get("VSP_CONFIG", os.path.expanduser("~/.vsp.json"))


def _session(system: str) -> tuple:
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    scfg = cfg["systems"][system]
    s = requests.Session()
    s.auth = (scfg["user"], scfg["password"])
    s.verify = False
    base = scfg["url"]
    # 拿 CSRF token（GET 405 无妨，token 在响应头里）
    r = s.get(f"{base}/sap/bc/adt/datapreview/freestyle",
              headers={"x-csrf-token": "fetch"}, timeout=30)
    csrf = r.headers.get("x-csrf-token", "")
    return s, base, csrf


def query(system: str, sql: str) -> list:
    """执行 SELECT，返回 list[dict]，列名 -> 值"""
    s, base, csrf = _session(system)
    r = s.post(f"{base}/sap/bc/adt/datapreview/freestyle", data=sql.encode("utf-8"),
               headers={"Content-Type": "application/xml",
                        "Accept": "application/vnd.sap.adt.datapreview.table.v1+xml",
                        "x-csrf-token": csrf}, timeout=120)
    r.raise_for_status()
    text = r.text
    msg = re.search(r'dataPreview:text="([^"]*)" dataPreview:severity="E"', text)
    if msg:
        raise RuntimeError(f"ADT 查询错误: {msg.group(1)}")
    rows = []
    for cb in re.finditer(r'<dataPreview:columns>(.*?)</dataPreview:columns>', text, re.S):
        name = re.search(r'name="([^"]+)"', cb.group(1)).group(1)
        vals = [v for v in re.findall(r"<dataPreview:data>(.*?)</dataPreview:data>", cb.group(1))]
        rows.append((name, vals))
    if not rows:
        return []
    n = max(len(v) for _, v in rows)
    return [{name: (vals[i] if i < len(vals) else "") for name, vals in rows}
            for i in range(n)]


if __name__ == "__main__":
    system = sys.argv[1] if len(sys.argv) > 1 else "QAS500"
    sql = sys.argv[2] if len(sys.argv) > 2 else "SELECT * FROM tcurv UP TO 5 ROWS"
    data = query(system, sql)
    print(f"[{system}] {sql}")
    print(f"共 {len(data)} 行")
    for row in data:
        print(" | ".join(f"{k}={v}" for k, v in row.items() if v))
