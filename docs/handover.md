# 夜班查位回单交班（签班与并发班报）

模块：[`app/domain/handover.py`](../app/domain/handover.py)（兼容入口
[`app/shift_handover.py`](../app/shift_handover.py)、[`app/handover.py`](../app/handover.py)、
[`app/domain/shift_report.py`](../app/domain/shift_report.py)）。
测试：[`tests/test_shift_handover.py`](../tests/test_shift_handover.py)。

## 题目数字与修好的结果

| 口径 | 有位回单数 | 已选位回单数 | 已选位占比 |
|---|---:|---:|---:|
| 错误班报（48 张原号重取被各计为新单） | 480 + 48 = **528** | 240 | 240/528 ≈ **45.45%** |
| 修好的交接时点（重取沿用原号，不新增） | **480** | **240** | 240/480 = **50.00%** |
| 在途选位回执 `SEL-LATE-0241`（最迟两分钟到，含在 480 张内）到达后 | 480 | **241** | 241/480 ≈ **50.21%** |

规则落点：

1. **新查新单号**：`HandoverLedger.new_query(order_no, vehicle=..., slot=...)` 每单一张
   有位回单；同一辆车、同一时段使用不同单号仍各算一次。向 `new_query` 传入已存在
   单号会抛 `DuplicateOrder`，提示改用重取。
2. **断线重取沿用原号**：`HandoverLedger.refetch(order_no)` 只累加 `receipt.retries`
   与 `retry_events`，不新增回单、不改变 `available_receipts`。
3. **选位回执幂等**：`deliver_selection(selection_id, order_no)` 以选位回执号去重；
   同一回执重送返回 `SelectionDelivery(duplicate=True, counted=False)`，已选位数只增一次。
   同一回单出现不同回执号、或同一回执号用于不同回单，抛 `DuplicateSelection`。
4. **班次归属**：回单记录 `origin_shift`。换班后 `change_shift("morning")` 再对原夜班
   单号 `refetch` 不会产生早班回单（`available_by_shift["morning"] == 0`）；晚到选位
   即使在早班时段投递，也计入 `selected_by_shift["night"]`。只有换班后的**新单号**
   查询才记为早班回单。
5. **一次交接只签一份结果**：`sign(signer=..., schedule_id=...)` 首次签署冻结签字时点
   的已选位数为 `SignedHandover.sign_count`（即班报“签单数”），并生成 sha256 摘要与
   签单号；重复调用幂等返回同一份结果，审计事件中只有一条 `sign`。
   `publish_morning_schedule(schedule_id, signer)` 把发布早班班表与发起签班放在同一
   临界区一次完成。已签对象是 frozen dataclass，留档在 `ledger.signed_result()` 供夜班
   复核；之后回执到达只更新实时 `ShiftReport`，不改动签班快照。
6. **班报“签单数”栏目**：未签时 `ShiftReport.sign_column` / `banbao()["签单数"]`
   为字符串 `"待签"`；签署后为签字时的整数（当场签 `240`，等满两分钟晚到回执后签
   `241`）。实时栏目“有位回单数/已选位回单占比”始终跟随回执。
7. **并发 SLO**：写操作在 `threading.RLock` 内更新台账并整体替换不可变
   `ShiftReport` 快照；`report()` 只读取当前快照引用、不抢写锁。
   `concurrent_report_slo()` 按 480 单量播种，两名写线程分别做 240 张选位补登与
   48 张原号重取，四名读线程并发查班报并逐次计时，返回 p50/p95/p99/max 与是否
   `p95 <= 80ms`。本机实测 p95 远低于 0.1 ms（预算 80 ms）。

## 运行

```sh
# 完整交接演练（两种签班时机 + 并发 SLO），输出 JSON
python3 -m app.domain.handover
python3 -m app handover --policy both            # 经由应用 CLI
python3 -m app handover --policy immediate       # 只演当场签：签单数 240
python3 -m app handover --policy wait --no-benchmark   # 等晚到回执后签：签单数 241

# 只跑交班测试
python3 -m pytest tests/test_shift_handover.py -q
python3 -m unittest tests.test_shift_handover -v

# 全量回归（原有 45 + 新增 23）
python3 -m pytest -q
```

## 程序化使用

```python
from app.domain.handover import HandoverLedger, seed_night_ledger

ledger = seed_night_ledger()                 # 480 有位 / 240 已选 / 48 原号重取
print(ledger.banbao()["有位回单数"])          # 480
print(ledger.banbao()["已选位回单占比"])      # 50.00%
print(ledger.banbao()["签单数"])             # 待签

signed = ledger.sign(signer="值班主管", schedule_id="MORNING-SCHEDULE-1")
print(signed.sign_count)                     # 240（签字时冻结）

ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")  # 两分钟内晚到
print(ledger.report().selected_receipts)     # 241（实时跟随回执）
print(ledger.banbao()["签单数"])             # 240（签单数不回改）
```

若要“用足两分钟”，先投递 `SEL-LATE-0241` 再 `sign()`，则 `sign_count == 241`、
占比 `50.21%`。两种时机都是合法交接，`canonical_scenario()` 同时给出两份结果与
错误班报对照；一次实际输出样例见 [`examples/handover-result.json`](../examples/handover-result.json)。
