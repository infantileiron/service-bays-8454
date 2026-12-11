# 霜渡道班·除雪车检修泊位交班

霜渡道路队 7 名调度员在除雪预警前安排停机检修。单车最早可用的泊位会把同一路线的车辆一起停下，共用液压架也不允许重叠。主管记录确认停用的泊位，重排需复核的派工。

交接结果为保有路线值守能力的除雪车检修派工时间表。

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

正常样例首条结果为 `BAY-17`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 06:20 导入北岗班次和检修类别。
- 06:30 查计划内更换矿料筛的可用工位。
- 06:45 两辆同路线车分散停机。
- 07:15 给确认的工位时间锁定派工。
- 07:20 带班员标记 BAY-17 检修停用。
- 07:25 重新编排早班和待改派工单。

## 夜班查位回单交班（单号去重 / 签班 / 并发班报）

夜班交班的查位回单台账在 [`app/domain/handover.py`](app/domain/handover.py)
（详见 [docs/handover.md](docs/handover.md)），规则与题目一致：

- 新查带新单号，同车同时段的新单也算一张；断线重取沿用原号，48 次原号重取
  不新增回单——错误班报的 528 张（240/528 ≈ 45.45%）修正为 **480 张、
  240/480 = 50.00%**。
- 选位回执按回执号幂等，重送只认一次；两分钟内晚到的第 241 张选位归夜班，
  计入后为 **241/480 ≈ 50.21%**。
- 一次交接只签一份不可变结果：班报“签单数”在未签时为 `待签`，当场签冻结
  **240**，等晚到回执后签为 **241**；签后数字留档供夜班复核，实时班报仍跟随回执。
- 换班后原号重试不新增早班回单。四名带班员并发查班报，实测 p95 远低于 80 ms。

```sh
python3 -m app handover                 # 完整演练 JSON：两种签班时机 + p95 SLO
python3 -m pytest tests/test_shift_handover.py -q
```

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

默认 Compose 端口为 19843，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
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
    shifts.py        查询和写入共用的业务规则
    handover.py      查位回单交班：单号去重、幂等选位、签班快照与并发班报
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
