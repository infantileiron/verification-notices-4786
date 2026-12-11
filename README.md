# 序巷住合·必送通知确认复查

序巷住宅合作社 5 名住务员依法定内部送达规程向成员交接缴费日程、议事规则和入住须知。未读会被误记为拒收，退件又会被重复寄到同渠道。住务员需按楼栋、住户和签收状态查本次应送件。

交接结果为含下一送达窗口、渠道和版本确认凭证的住务通知交接单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

## 续租缴费单投递排班（第 22 天七件场景）

`app/domain/renewal.py` 实现同一户七张续租缴费单的排班清单，并由
`app/domain/cadence.py` 的链接感知排序兜底：单号只供认件，排班顺序只按
事件日与补投联上的原退件号显式链接，绝不按号码大小排序。

- 第 22 天六件邮寄退件后当天网信补发，每张补投联指回各自原退件联；网信等
  两天回音，六件下次投递日均为第 24 天，排班“上次投递凭证”各自指向本件
  补投联。换号后补投联号码小于原退件号的件数无论为 2、4 还是 6，结论不变。
- 第 22 天柜台再办六件中任何一件，`operate`/排班闸门都当场退回（`cadence`
  错误，HTTP 400 / CLI 退出码 2）。
- 第七件的邮寄退件联与网信发出联同为第 22 天且互无前单、交接先后不可考；
  等待时长由值班室 `duty_decision`（或 roster 的 `duty` 参数）决定，示例
  决定放行日为第 23 天，柜台只按排班日期放行；无决定时沿用两天窗口（第 24 天）。
- 第 24 天仍无回音的一件可办补投；同一补投申请在两个窗口并发或丢答复重试时，
  凭幂等申请键只生成一张补投联、两处拿到同一凭证；新网信第 24 天发出后，
  再查该件应等到第 26 天。
- 两个窗口并发取七件排班、各十次，单次取单远低于 40 毫秒（见
  `tests/test_renewal_roster.py`，含纯领域、SQLite 服务与 HTTP 三条路径）。

一键演示完整叙事（纯内存，不需要数据库）：

```sh
python3 -m app renewal-demo
```

在 SQLite 库中装入并发布该场景后，可用排班接口/命令取单：

```sh
export CATALOG_DB=data/renewal.sqlite3
python3 -m app renewal-seed
python3 -m app --role publisher roster examples/renewal-roster.json
python3 -m app --role publisher operate examples/renewal-operation-day24.json --key BA-24-RN01
```

HTTP 对应 `GET /v1/roster?member=HM-REN22&day=22` 与 `POST /v1/roster`；
补投申请仍走 `POST /v1/operate`（`command=file_supplement_application`），
并用 `Idempotency-Key` 携带补投申请号。

正常样例首条结果为 `HN-41`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 08:20 投入新租期的住务文件和南楼分发名单。
- 08:35 住户查看到期前需要确认的通知。
- 08:55 接收网信与邮寄凭证，仅当版签收算完成。
- 09:10 网信回执退件，进入备用渠道等待。
- 09:20 送达排程优先展示当前可送的另一件通知。
- 09:30 复查逾期待办与备用渠道。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19849，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    cadence.py      查询和写入共用的送达节奏与链接感知排序
    renewal.py      续租缴费单七件排班、值班室决定与幂等补投台账
    roster.py       renewal 排班 API 的别名导出
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
