# sap-adt-table-tools

纯 ADT（ABAP Development Tools REST API）读取 SAP 表数据的轻量 Python 工具集。
**不依赖任何 SAP 私有 SDK**（无需 NWRFC SDK / JCo / pyrfc），只要能发 HTTP 请求就能用。

## 为什么不用 RFC

| | RFC | ADT (HTTP) |
|---|---|---|
| 客户端依赖 | SAP NWRFC SDK（免费但禁止再分发，需 S-user 下载） | 无，任意 HTTP 客户端 |
| 部署 | 装 SDK + 配 `SAPNWRFC_HOME` | `pip install requests` |
| 服务端 | 需开放网关端口（33xx） | 走 ICM 的 HTTP(S) 端口（44300 等） |
| 批量读表 | `RFC_READ_TABLE` 有单行 512 字节的历史限制 | `rowNumber` 参数可整表一次拉取（实测单请求 6.3MB） |

> 实际执行时，工具会为每个批次动态生成如下 ABAP（示例为清空+导入 TCURX 一行）：



这些语句经 ExecuteABAP 通道（包装在临时程序的 ABAP Unit 测试类中）在目标系统执行，
执行完临时程序即被删除，不在系统中留痕。

注意：

注意：ADT 需要系统侧在 SICF 激活 `/sap/bc/adt/` 服务，且用户具备开发对象权限（S_DEVELOP）。

## 功能

### 1. `adt_query.py` — 即席查询

```bash
python adt_query.py <系统名> "SELECT * FROM tcurv UP TO 5 ROWS"
```

- Basic 认证 + CSRF token 自动获取
- 从 `~/.vsp.json`（或 `$VSP_CONFIG`）读取连接配置，与 [vsp](https://github.com/oisee/vibing-steampunk) CLI 的系统档案兼容

### 2. `adt_execute.py` — 任意 ABAP 代码执行

```bash
python adt_execute.py -s <系统名> --code <abap文件>
```

纯 ADT 复刻 ExecuteABAP 协议（create → lock → put source → activate → ABAP Unit → delete 临时程序）。
DB 写/COMMIT 会真实生效。输出通过 `EXEC_RESULT:` 标记回传。

### 3. `adt_reset.py` — 配置表数据重置（清空 + 导入快照）

```bash
# 演练模式（只打印计划）
python adt_reset.py -t <目标系统> -s <快照目录>
# 真实执行（自动先做目标系统删除前快照）
python adt_reset.py -t <目标系统> -s <快照目录> --yes
```

清空目标系统配置表并从 `adt_backup_ob08.py` 的快照导入。
安全设计：强制删除前快照、分批 DELETE/MODIFY + 每批 COMMIT、逐表 COUNT 对账。
实测 QAS500 全量 8 表 23,999 行约 **2 分钟**（含激活与单元测试运行开销）。

### 4. `adt_backup_ob08.py` — OB08 汇率配置表全量备份

```bash
python adt_backup_ob08.py -s PRD800 -o backup_dir
```

一键只读备份 OB08（汇率维护）底层的 8 张配置表（TCURR/TCURF/TCURC/TCURT/TCURX/TCURN/TCURV/TCURW），
输出 TSV + 逐表校验 + MD5 清单。实测 PRD800 全量 24,076 行约 **6.5 秒**。

## 端到端示例：把 A 系统的 OB08 配置同步到 B 系统

OB08（汇率维护）底层的 8 张配置表：TCURR（汇率）、TCURF（换算因子）、TCURV（汇率类型）、
TCURC（货币码）、TCURT（货币文本）、TCURX（小数位）、TCURN（货币表示法）、TCURW（汇率方向）。

```bash
# 1. 备份源系统（如生产 PRD800）
python adt_backup_ob08.py -s PRD800 -o backup_prd

# 2. 演练：查看将要对测试系统 QAS500 做什么
python adt_reset.py -t QAS500 -s backup_prd

# 3. 真实执行：清空 QAS500 的 8 表 -> 导入 PRD800 数据
#    （自动先在 pre_delete_snapshot_QAS500/ 留删除前快照，可回滚）
python adt_reset.py -t QAS500 -s backup_prd --yes
```

实测数据：源 23,999 行（8 表），重置约 2 分钟，完成后逐表 COUNT 对账全部一致。

实际执行时，工具会为每个批次动态生成如下 ABAP（示例为清空+导入 TCURX 一行）：



这些语句经 ExecuteABAP 通道（包装在临时程序的 ABAP Unit 测试类中）在目标系统执行，
执行完临时程序即被删除，不在系统中留痕。

注意：

注意：
- 该流程会**清空**目标系统这 8 张表的现有数据（含目标系统自有的历史记录），
  请确认测试系统上没有需要保留的本地配置
- 源系统的表结构变化（新增字段等）不会自动适配，字段清单来自快照 TSV 表头

## 核心接口知识（踩坑实录）

`POST /sap/bc/adt/datapreview/freestyle` 的实测行为，官方文档未必写全：

### 认证与会话

1. HTTP Basic 认证
2. 先 `GET` 同路径带 `x-csrf-token: fetch` 拿 token（响应码 405 无妨，token 在响应头里），后续 `POST` 必须带上

### 查询能力与限制

3. 请求体是**裸 SELECT 文本**（不是 XML）。服务端把它包装成
   `SELECT ... INTO TABLE @DATA(lt_result) UP TO N ROWS` 执行
4. **`rowNumber` URL 参数控制最大行数**——这是隐藏能力，不传时默认只有 100 行。
   `?rowNumber=50000` 实测单次拉回 19,873 行（6.3MB），突破"每批 100 行"的伪限制
   （该参数名是从 vsp CLI 的流量抓包中发现的）
5. `Accept` 必须是 `application/vnd.sap.adt.datapreview.table.v1+xml`，否则 406
6. `ORDER BY` + 复合 `WHERE` + 多个 `CASE` 组合可能触发服务端 SQL 包装的截断 bug
   （报"Unknown column GDAT"之类假错）→ 避免长 SQL
7. 表达式中禁止空字符串字面量 `''`（报 "empty character literal"）
8. `mandt` 是客户端字段，**禁止出现在 WHERE 中**（服务端按登录客户端自动处理）
9. 键值含 `*` 时 `=` 比较可能触发解析异常 → 改用 `LIKE`（`*` 在 LIKE 中是普通字符，精确匹配）

### 响应格式陷阱

10. 响应是**列式 XML**：每列一个 `<dataPreview:columns>` 块
11. **CHAR 空格列（is initial）该行不输出 `<data>` 元素且无行号** → 多列直接解析必然错位。
    解法：SELECT 时对非键列包 `case when col is initial then 'NUL' else col end as col`（每轮 ≤2 个
    CASE 表达式），输出前把 `NUL` 还原为空串
12. `totalRows` 字段恒为 0，不可信；实际行数 = 任一列的 `<data>` 元素个数
13. XML 实体转义（`&gt;` 等）需要解码
14. SAP 自签证书：客户端需 `verify=False` 或导入证书

### 其他

15. 本机 shell 注入的代理若对自签证书做校验会 502 → 清掉 `HTTPS_PROXY` 直连
16. 个别表（如某些低版本遗留表）可能报 "Cannot find"，先核对表名拼写——拼写错误的报错与表不存在完全相同

以上均已封装在 `adt_backup_ob08.py` 内，直接调用可绕开全部陷阱。

## 环境要求

- Python 3.8+，`pip install requests`
- 目标系统：SAP NetWeaver AS ABAP（7.4+ 建议，需激活 ADT 服务）
- 连接配置：`~/.vsp.json`（可选，也支持 `$VSP_CONFIG` 指定路径），格式：

```json
{
  "systems": {
    "PRD800": {
      "url": "https://your-sap-host:44300",
      "user": "YOUR_USER",
      "password": "YOUR_PASSWORD",
      "client": "800"
    }
  }
}
```

> 安全提示：该文件含明文凭据，请自行控制文件权限；本仓库代码不含任何真实主机/凭据。

## 免责声明

- 本工具仅做**只读**查询，不对 SAP 系统做任何写操作
- 请遵守所在公司的数据安全规定，勿将生产数据上传至公开仓库

## License

MIT
