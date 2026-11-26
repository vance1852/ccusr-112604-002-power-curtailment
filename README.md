# 机房削峰的工作暂停、计量兑现与复工

一套仅依赖 Python 3.11 标准库的本地调度台。它把供电通知、机柜电表读数、
工作状态和控制回执保存为可跨交班的 JSON 状态，并给出：

- 削峰措施、停止前功耗、预计降功率和无法按时达成时的缺口/延长建议；
- 实时字幕 fallback 保护和故障域约束；
- 按供电通知槽计算的 **预警 / 已证实达标 / 已证实超额 / 待补证**；
- “控制回执不等于降功耗证明”的派发闸门；
- 考虑 `startup_kw`、失效检查点重算和 `max_wait` 的错峰复工计划；
- 已发供电方结论的不可变读数快照，以及修订读数后的复核差异；
- 可推进的模拟工作进程和模拟机柜电表。

## 1. 浏览原始合成资料

```sh
python3 sample_reader.py samples/shift-log.jsonl
python3 -m unittest discover -s tests -v
```

原始资料的读取和顺序校验仍由 `sample_reader.py` 负责。

## 2. 五分钟演练

```sh
cd /workspace
rm -f /tmp/desk.json

# 开班：载入清册
python3 peak_console.py --state /tmp/desk.json init \
  --inventory samples/inventory.json

# 接入事件；状态会原子写入 /tmp/desk.json，交班后仍在
python3 peak_console.py --state /tmp/desk.json ingest samples/shift-log.jsonl

# 当前总览
python3 peak_console.py --state /tmp/desk.json dashboard --text

# p1 窗口当前结论（rev2 已把 20-30 槽修正为 61 kW）
python3 peak_console.py --state /tmp/desk.json compliance p1

# 16 秒时先向供电方发出结论：只使用 at<=16? 这里在 42 秒发出，
# 当时仍是 m1 rev1=37 + m2=28 = 65 kW，结论为 verified_breach。
python3 peak_console.py --state /tmp/desk.json report p1 --at 42

# shift-log.jsonl 已包含 at=55 的 m1 rev2=33；上面一次性 ingest 后，
# issue_report --at 42 仍会按接收时刻只使用 42 秒前的读数。
# 现在复核：原报告保留 rev1/37，当前结论变为 rev2/33 + m2/28 = 61。
python3 peak_console.py --state /tmp/desk.json review p1

# 复工安排：daily 的检查点已失效，最早容量可行点为 75，
# 晚于 suspended_at 21 + max_wait 50 = 71，因此进入升级清单。
python3 peak_console.py --state /tmp/desk.json recovery
python3 peak_console.py --state /tmp/desk.json handoff
```

`handoff` 汇总待补证槽位、已证实超额/预警、尚未被 feeder 仪表证实的控制命令、
未决恢复请求、超过 `max_wait` 的复工升级项和已发供电方报告，适合交班。

也可以一次性重放，不写交班状态：

```sh
python3 peak_console.py replay samples/inventory.json samples/shift-log.jsonl \
  --report-at 42
python3 peak_console.py replay samples/inventory.json samples/startup-peak.jsonl
```

## 3. 当班人常用操作

也可以启动只绑定本机的标准库 Web 调度台（可选；CLI/API 功能等价）：

```sh
python3 peak_console.py --state /tmp/desk.json serve --port 8765
# 浏览器打开 http://127.0.0.1:8765/
```

全局参数：

- `--state PATH`：交班状态文件，默认 `./.peakdesk-state.json`；
- `--inventory PATH`：状态不存在时直接按该清册初始化；
- `--text`：尽量输出可读文本；默认输出 JSON，便于接入其他系统。

### 提交供电窗口和工作

```sh
python3 peak_console.py --state desk.json cap \
  --notice evening-cap --feeder F-A \
  --start 100 --duration 30 --kw 68 --at 90

python3 peak_console.py --state desk.json work add \
  --job new-transcode --rack R2 --power-kw 24 \
  --checkpoint-seconds 5 --startup-kw 38 --max-wait 60 \
  --state-name running
```

### 制定并下发削峰计划

```sh
# 只计算，不下发
python3 peak_console.py --state desk.json plan --notice evening-cap --at 90

# 确认计划后实际下发 freeze
python3 peak_console.py --state desk.json plan \
  --notice evening-cap --at 90 --apply
```

计划中的每个动作包含：

- `estimated_saving_kw`：安全停点后预计少用的功率；
- `current_kw` / `pre_stop_*`：检查点写完前仍消耗的功率和窗口内电量；
- `effective_at`：按 `checkpoint_seconds` 估计的降功率时刻；
- `checkpoint`：当前是否有可续跑检查点、失效位置和待重算帧数；
- `uncertainties`：实际停点、检查点有效性、仪表证据等不确定项。

若全部可暂停工作都停下仍不能满足上限，结果中 `feasible=false`，并给出
`maximum_remaining_shortfall_kw`、`earliest_full_stop_at` 和
`requested_effective_start_extension_seconds`，供值班员判断是否请求延长准备期。

实时 `class=live` 工作不会被自动削峰计划选中。显式暂停实时任务时，系统仍要求
同一 `fallback_group` 至少保留一个稳定的 running/starting 兜底任务。

### 控制模拟进程和模拟电表

```sh
python3 peak_console.py --state desk.json freeze index --at 2
python3 peak_console.py --state desk.json advance --to 20
python3 peak_console.py --state desk.json effects
```

`advance` 会推进检查点、`suspended/starting/running` 回执、收尾完成结果，并为
已结束的全局 10 秒槽生成时间加权模拟读数。已有真实/导入读数的表槽不会被覆盖。

`effects` 同时展示：

- 控制面状态和 command id；
- 机柜表前后读数及 delta；
- 整个 feeder 各成员表齐全后的前后合计；
- `control_claim_only_pending_applicable_meter` 或
  `meter_proven_*` 判定。

### 提交读数/修订

```sh
python3 peak_console.py --state desk.json sample \
  --meter m1 --start 20 --end 30 --kw 33 --rev 2 --at 55
```

同一 `(meter,start,end)` 以最大 `rev`（同 rev 时以接收顺序）作为当前读数；
所有旧读数和已发报告快照均保留。

### 恢复和派发闸门

```sh
python3 peak_console.py --state desk.json restore evening --at 33
python3 peak_console.py --state desk.json recovery --at 40
python3 peak_console.py --state desk.json preflight evening --at 70
python3 peak_console.py --state desk.json resume evening --at 70
```

恢复计划会：

- 排除 `work_result.state=committed` 的工作，避免重复提交已完成转写；
- 对失效/缺失检查点标记重算需求和丢失帧数；
- 用 `startup_kw` 建立启动功率段，并同时检查槽平均和槽内峰值；
- 对共存 cap 取最小上限；
- 按 feeder 汇总所有共享机柜，绝不使用另一个 feeder/机房的富余额度；
- 搜索不超过 `max_wait` 的最早错峰启动时刻，必要时给出升级项。

在削峰窗口内给“下一批任务”派发额度时，`preflight` 使用保守功率画像：
尚未被适用 feeder 仪表整段证实的 freeze，仍按原功率计算。若保守画像超限、
只有把未证实降功率记为零后才可行，会返回 `pending_meter_evidence`。

## 4. 作为 Python API 使用

```python
import json
from peakdesk import PeakDesk

inventory = json.load(open("samples/inventory.json", encoding="utf-8"))
desk = PeakDesk(inventory, path="/tmp/desk.json")

for line in open("samples/startup-peak.jsonl", encoding="utf-8"):
    desk.ingest(json.loads(line))

print(desk.evaluate_notice("z2")["status"])
print(desk.plan_curtailment("z3", at=31)["feasible"])
print(desk.recovery_plan(at=40))
print(desk.command_effects())
```

也提供 `scheduler.py` / `console.py` 兼容导入名：

```python
from scheduler import Scheduler, evaluate_compliance, plan_peak_shaving
```

## 5. 判定约定

- 区间均为左闭右开 `[start, end)`，时间单位为演练秒。
- 每个通知窗口从自己的 `start` 按 `metering.slot_seconds` 划槽，末槽可缩短。
- feeder 上限由其全部机柜电表同一槽读数求和证明；缺任一成员表或覆盖不完整即
  `pending_evidence`。
- 部分已知读数已必然超过上限时，槽位会带 `warning` / 预警信息；证据补齐后才给
  出最终 `verified_compliant` 或 `verified_breach`。
- 多份 cap 在同一范围和时间共存时全部有效，规划取其中最严值。
- 合规结论只按通知指定 feeder 计算，不做跨机房/跨 feeder 轧差。
- 报告中的 `result` 和 `readings_used` 是发出时快照；后续 rev 只影响当前复核。

## 6. 测试

```sh
python3 -m unittest discover -s tests -v
```

测试覆盖两份合成事件、修订读数与不可变报告、跨班持久化、fallback 保护、
削峰缺口、仪表证实前的派发阻断、模拟表、启动峰值错峰、失效检查点和已完成工作
防重复恢复。
