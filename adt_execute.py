# -*- coding: utf-8 -*-
"""
adt_execute.py — 纯 ADT 的 ABAP 代码执行器
（不依赖 SAP SDK，也不依赖 vsp CLI；协议复刻自 vsp 的 ExecuteABAP，见致谢）

用法:
    python adt_execute.py -s <系统名> --code <abap文件>

说明:
    代码包装在 ABAP Unit 测试类（HARMLESS）中执行，任何 DB 写/COMMIT 都会真实生效
    （ABAP Unit 的 risk 检查只拦"声明为 dangerous"的测试，不拦 harmless 类里的实际写操作）。
    代码通过 cl_abap_unit_assert=>fail 的 msg 回传输出，前缀 EXEC_RESULT:。
"""
import argparse
import html
import json
import os
import re
import sys

import requests
import urllib3

urllib3.disable_warnings()

# 本机 shell 注入的代理若对 SAP 自签证书做校验会 502，默认清除（可按需去掉）
for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
    os.environ.pop(k, None)

CFG_PATH = os.environ.get("VSP_CONFIG", os.path.expanduser("~/.vsp.json"))
ACCEPT_AS = "application/vnd.sap.as+xml;charset=UTF-8;dataname=com.sap.adt.lock.result"
ST = {"X-sap-adt-sessiontype": "stateful"}
EXEC_RESULT_MARKER = "EXEC_RESULT:"


class AdtExecClient:
    """支持读（freestyle 查询）与写（临时程序执行 ABAP）的 ADT 客户端"""

    def __init__(self, system: str):
        cfg = json.load(open(CFG_PATH, encoding="utf-8"))
        scfg = cfg["systems"][system]
        self.base = scfg["url"]
        self.client = scfg.get("client", "000")
        s = requests.Session()
        s.auth = (scfg["user"], scfg["password"])
        s.verify = False
        self.s = s
        r = s.get(f"{self.base}/sap/bc/adt/core/discovery",
                  params={"sap-client": self.client, "sap-language": "EN"},
                  headers={"x-csrf-token": "fetch"}, timeout=30)
        self.csrf = r.headers.get("x-csrf-token", "")
        if not self.csrf:
            raise RuntimeError("未获取到 CSRF token")

    # ---------- 内部工具 ----------
    def _p(self, extra=None):
        p = {"sap-client": self.client, "sap-language": "EN"}
        if extra:
            p.update(extra)
        return p

    # ---------- 读: freestyle 表查询 ----------
    def query(self, sql: str, rows: int = 50000) -> list:
        """SELECT 查询（仅 SELECT，服务端会拒绝其他语句）。返回 list[dict]。
        注意: 列式 XML 对 CHAR 空格列不输出 <data>（见 README 的解析陷阱），
        多列查询且含可空 CHAR 列时，SELECT 里应自带 CASE guard。"""
        r = self.s.post(f"{self.base}/sap/bc/adt/datapreview/freestyle",
                        params={"rowNumber": str(rows), "sap-client": self.client},
                        data=sql.encode("utf-8"),
                        headers={"Content-Type": "application/xml",
                                 "Accept": "application/vnd.sap.adt.datapreview.table.v1+xml",
                                 "x-csrf-token": self.csrf}, timeout=300)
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
        n = min(len(v) for _, v in cols)
        return [{nm: (vals[i] if i < len(vals) else "") for nm, vals in cols}
                for i in range(n)]

    # ---------- 写: ExecuteABAP ----------
    def _create_program(self, prog: str):
        body = (f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<program:abapProgram xmlns:program="http://www.sap.com/adt/programs/programs"'
                f' xmlns:adtcore="http://www.sap.com/adt/core"'
                f' adtcore:description="Temp program for ExecuteABAP"'
                f' adtcore:name="{prog}" adtcore:type="PROG/P">'
                f'<adtcore:packageRef adtcore:name="$TMP"/></program:abapProgram>')
        r = self.s.post(f"{self.base}/sap/bc/adt/programs/programs", params=self._p(),
                        data=body.encode("utf-8"),
                        headers={"Content-Type": "application/xml", "Accept": "application/xml",
                                 "x-csrf-token": self.csrf}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"create: {r.status_code} {r.text[:150]}")

    def _lock(self, prog: str) -> str:
        r = self.s.post(f"{self.base}/sap/bc/adt/programs/programs/{prog}",
                        params={**self._p(), "_action": "LOCK", "accessMode": "MODIFY"},
                        headers={"Accept": ACCEPT_AS, "x-csrf-token": self.csrf, **ST}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"lock: {r.status_code} {r.text[:150]}")
        m = re.search(r"<LOCK_HANDLE>(.*?)</LOCK_HANDLE>", r.text)
        return m.group(1) if m else ""

    def _put_source(self, prog: str, lock_handle: str, source: str):
        r = self.s.put(f"{self.base}/sap/bc/adt/programs/programs/{prog}/source/main",
                       params={**self._p(), "lockHandle": lock_handle},
                       data=source.encode("utf-8"),
                       headers={"Content-Type": "text/plain; charset=utf-8",
                                "x-csrf-token": self.csrf, **ST}, timeout=120)
        if r.status_code >= 400:
            m = re.search(r"<txt>(.*?)</txt>", r.text, re.S)
            raise RuntimeError("编译失败: " + (html.unescape(m.group(1))[:220] if m else r.text[:220]))

    def _unlock(self, prog: str, lock_handle: str):
        self.s.post(f"{self.base}/sap/bc/adt/programs/programs/{prog}",
                    params={**self._p(), "_action": "UNLOCK", "lockHandle": lock_handle},
                    headers={"x-csrf-token": self.csrf, **ST}, timeout=60)

    def _activate(self, prog: str):
        act = (f'<?xml version="1.0" encoding="UTF-8"?>'
               f'<adtcore:objectReferences xmlns:adtcore="http://www.sap.com/adt/core">'
               f'<adtcore:objectReference adtcore:uri="/sap/bc/adt/programs/programs/{prog}"'
               f' adtcore:name="{prog}"/></adtcore:objectReferences>')
        r = self.s.post(f"{self.base}/sap/bc/adt/activation",
                        params={"method": "activate", "preauditRequested": "true"},
                        data=act.encode("utf-8"),
                        headers={"Content-Type": "application/xml", "Accept": "application/xml",
                                 "x-csrf-token": self.csrf, **ST}, timeout=120)
        if r.status_code >= 400 or 'activationExecuted="false"' in r.text:
            m = re.search(r"<txt>(.*?)</txt>", r.text, re.S)
            raise RuntimeError("激活失败: " + (html.unescape(m.group(1))[:220] if m else r.text[:220]))

    def _run_unit_tests(self, prog: str) -> str:
        ut = (f'<?xml version="1.0" encoding="UTF-8"?>'
              f'<aunit:runConfiguration xmlns:aunit="http://www.sap.com/adt/aunit">'
              f'<external><coverage active="false"/></external>'
              f'<options><uriType value="semantic"/>'
              f'<testDeterminationStrategy sameProgram="true" assignedTests="false"/>'
              f'<testRiskLevels harmless="true" dangerous="false" critical="false"/>'
              f'<testDurations short="true" medium="true" long="false"/>'
              f'<withNavigationUri enabled="true"/></options>'
              f'<adtcore:objectSets xmlns:adtcore="http://www.sap.com/adt/core">'
              f'<objectSet kind="inclusive"><adtcore:objectReferences>'
              f'<adtcore:objectReference adtcore:uri="/sap/bc/adt/programs/programs/{prog}"/>'
              f'</adtcore:objectReferences></objectSet></adtcore:objectSets>'
              f'</aunit:runConfiguration>')
        r = self.s.post(f"{self.base}/sap/bc/adt/abapunit/testruns", params=self._p(),
                        data=ut.encode("utf-8"),
                        headers={"Content-Type": "application/*", "Accept": "application/*",
                                 "x-csrf-token": self.csrf, **ST}, timeout=600)
        if r.status_code >= 400:
            raise RuntimeError(f"unit test run: {r.status_code} {r.text[:200]}")
        return r.text

    def _delete_program(self, prog: str, lock_handle: str = ""):
        self.s.delete(f"{self.base}/sap/bc/adt/programs/programs/{prog}",
                      params={**self._p(), "lockHandle": lock_handle},
                      headers={"x-csrf-token": self.csrf, **ST}, timeout=60)

    def _end_stateful(self):
        try:
            self.s.get(f"{self.base}/sap/bc/adt/core/discovery", params=self._p(),
                       headers={"x-csrf-token": "fetch",
                                "X-sap-adt-sessiontype": "stateless"}, timeout=60)
        except Exception:
            pass

    # ---------- 高层: 执行 ABAP ----------
    def execute_abap(self, code: str) -> list:
        """执行 ABAP 片段，返回 EXEC_RESULT: 标记的输出列表。
        输出语句写法: cl_abap_unit_assert=>fail( msg = |EXEC_RESULT: { ... }|
                     quit = if_aunit_constants=>no )."""
        import uuid
        prog = "ZADT_EXEC_" + uuid.uuid4().hex[:8].upper()
        wrapper = (f"REPORT {prog}.\n\n"
                   f"CLASS ltc_executor DEFINITION FOR TESTING RISK LEVEL HARMLESS DURATION SHORT.\n"
                   f"  PUBLIC SECTION.\n    METHODS execute_payload FOR TESTING.\n"
                   f"ENDCLASS.\n\nCLASS ltc_executor IMPLEMENTATION.\n"
                   f"  METHOD execute_payload.\n{code}\n  ENDMETHOD.\nENDCLASS.")
        self._create_program(prog)
        out, result_xml = [], ""
        try:
            lh = self._lock(prog)
            self._put_source(prog, lh, wrapper)
            self._unlock(prog, lh)
            self._activate(prog)
            result_xml = self._run_unit_tests(prog)
            texts = [html.unescape(t) for t in
                     re.findall(r"<title>([^<]*)</title>", result_xml)]
            for t in texts:
                if EXEC_RESULT_MARKER in t:
                    v = t.split(EXEC_RESULT_MARKER, 1)[1]
                    v = re.sub(r"^Critical Assertion Error: '", "", v).rstrip("'")
                    out.append(v.strip())
                elif "Critical Assertion Error" in t or "Exception Error" in t:
                    out.append("[runtime] " + t)
        finally:
            self._end_stateful()
            self._delete_program(prog)
        return out


def main():
    ap = argparse.ArgumentParser(description="Execute ABAP code via pure ADT (no SAP SDK, no vsp)")
    ap.add_argument("-s", "--system", required=True, help="系统名（配置文件中的 key）")
    ap.add_argument("--code", required=True, help="ABAP 代码文件路径")
    args = ap.parse_args()
    c = AdtExecClient(args.system)
    code = open(args.code, encoding="utf-8").read()
    out = c.execute_abap(code)
    print(f"执行完成, {len(out)} 条输出:")
    for x in out[:20]:
        print(" ", x[:200])


if __name__ == "__main__":
    main()
