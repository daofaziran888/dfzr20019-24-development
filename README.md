# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 日报更正发布

已发布统计快照（日报）不直接改写。复核导致异常批数变化时，按差额申请「日报更正」，让异常办结与报表账面保持一致：

- `POST /api/stats/corrections`：传入已办结异常 `anomaly_ids` 按差额申请，返回唯一更正号（可显式指定 `code`，中断恢复时带 `resume:true` 续用原编号）及所采用的复核结果；未办结异常、重复采信、跨日报混单都会被拒绝。
- `POST /api/stats/corrections/publish`：按更正号发布，原子更新原日报异常批数并写入差额回执；重复发布按重放处理，不重复扣数。
- `GET /api/stats/corrections` 与 `GET /api/stats/corrections/{code}`：列出或按编号查回更正单、原日报、差额与复核结果，发布后原日报与旧总数仍可查询。
- `GET /api/stats/{stat_id}/correction-candidates`：该日报当前仍可更正的已结异常清单。
- `GET /api/stats/anomalies/{anomaly_id}/adoption`：差额回执，标明本次结案被哪次日报更正采信。
- `GET /api/stats/anomalies/correction-backlog?period=D9`：接班人视图——已办结但未被采信、仍可更正的异常清单。

同一异常在同一日报期间只影响一次计数；跨天复核按异常发生时段指向原统计期间。更正单、采用项与回执保存在 `stats_corrections`、`correction_items`、`correction_receipts` 三张表中，与快照写入同一事务。

