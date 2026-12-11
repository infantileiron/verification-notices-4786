# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| GET | /v1/roster | 查询参数 member（或 household/member_id）、day（默认 22）、可选 topic/text，返回一户全部缴费单的排班 |
| POST | /v1/roster | 同上的 JSON 对象，可带 duty（整数等待天数或 `{release_day,wait_days,notice,channel}` 值班室决定） |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
`/v1/operate` 的 `command` 除 `log_delivery_outcome`、`send_policy_copy` 外，还接受
`file_supplement_application`（别名 `file_renewal_supplement`）：按排班闸门登记一张
补投联，`payload.delivery` 为补投联/凭证号，`payload.application_id` 可记录补投申请号；
未到 `next_day` 的申请返回 400（cadence 不允许本次投递）。续租七件场景可用
`python3 -m app renewal-seed` 装入，`GET /v1/roster?member=HM-REN22&day=22` 取排班。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。
