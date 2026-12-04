# 晨芦洗衣房·洗涤设备手册问答

晨芦团洗中心按直营网点和操作人权限检索日常交接手册，保留可对照的原文出处。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `CL-H-LINT`。异常样例结果为空或需澄清。

## 业务流程

- 07:30 店长清点滨河、塔东两店的日常操作说明和当前印发页。
- 08:00 领班用本人账号查本店洗涤剂补领卡和绒屑盒登记页。
- 08:15 接续上一问时，系统复核同一操作人、会话序号和可访问的手册快照。
- 08:25 原样引用匹配句并标出章节和页码；无足够证据时建议现场核对。
- 09:00 收回旧交接页，当前快照立即使旧会话承接标识失效。
- 10:00 复核新印发页，在变化记录中记录网点并重新提问。

## 追问承接规则

保存回答（`remember_answer`）时生成确定性的承接标识 `turn_id`，并把它绑定到**这一次回答实际引用的那一页**与**该操作人当时的查阅资格**：绑定坐标包含策略版本、该操作人的网点授权投影、引用页编号、单调版本号与原文内容摘要。

- 只有**旁页**（同一网点其他手册）换版、改页码或修订内容时，只要引用页原文与查阅资格未变，携带原 `previous_turn` 的追问仍可接上，首条仍为原引用页。
- 引用页改版、撤下（`withdrawn`）、操作人或网点授权被收回，或策略版本推进后，追问返回 `abstention: "stale_previous_turn"`（承接标识不属于本人/本网点或不存在时为 `unavailable_previous_turn`），客户端应提示重新提问。
- 旧标识一旦失效即永久作废：即使随后回滚引用页内容或恢复授权，旧 `turn_id` 也不能再接上旧回答；服务端会记录失效标记，恢复后的同标识追问仍返回 `stale_previous_turn`。重新提问并保存新回答会得到新的承接标识。
- 同一回答的重试（相同 `turn_ref` 与同一版本坐标）复用原 `turn_id`，不新增承接记录；HTTP 同 `Idempotency-Key` 重放直接读回原响应。
- 换版与追问并发时，引用原文、页码与查阅资格始终取自同一次发布的同一快照（同一 `generation` 的文档物化与同一 `revision` 的策略），不会跨版本拼接。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
