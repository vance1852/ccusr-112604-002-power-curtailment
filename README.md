# 机房削峰的工作暂停、计量兑现与复工

这里保存一套可脱机使用的合成运维资料。两个事件文件各自从相同清册开始，模拟两次独立运行。

## 清册和事件

`samples/inventory.json` 记录演练开始时已知的资源、对象与约定。预估、容量和读数均为 kW，时间为演练秒。功率窗口采用左闭右开区间。机柜各接一只独立电表，配电容量为所有成员同时消耗的上限。实时字幕要求每个 fallback_group 至少保有一个可工作的任务。每个通知窗口从 start 起按 slot_seconds 划槽，末槽可以短于正常长度。缺任一成员的对应槽读数为待补证。同一时间段同一表的 rev 是该份读数的修订编号。

`samples/shift-log.jsonl` 和 `samples/startup-peak.jsonl` 每行是一个 JSON 对象。通用字段 `at` 是资料到达值班侧的演练秒，`kind` 标明来源记录的类型。同一秒内保持给定文件顺序。事实发生时间由记录自身字段提供。cap 对指定配电范围及时间内的每个计量槽生效，共存时上限均有效。sample 的 start/end 是仪表实际覆盖，at 是收到时间，kw 为该槽平均读数。checkpoint 的 position 用转写帧计，power_receipt 是机器控制回执，不替代 sample。restore_requested 由工作运行方发出。

文件可包括申请、已发指令、状态观测和外部回执。出现于记录中的申请或意图可能未获准，外部回执可能迟到或与此前观测冲突。

## 浏览资料

在仓库根目录用 Python 3.11 运行。只需标准库。

```sh
python3 sample_reader.py samples/shift-log.jsonl
python3 -m unittest discover -s tests -v
```

原始资料可按 `--kind` 筛选。程序按接收顺序显示记录。单元测试核对资料能够读取，以及事件夹具的基本结构。
