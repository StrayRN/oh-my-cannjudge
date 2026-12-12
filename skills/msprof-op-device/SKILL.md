---
name: msprof-op-device
description: >-
  How to run on-device `msprof op` (real-NPU single-operator profiling, NOT
  simulator) on Ascend 910B4 and parse its raw `OPPROF_*` output directory
  (`visualize_data.bin` and summary CSVs) for Roofline coordinates, L2 Cache
  Hit Rate, and GM/L2/UB/L1/L0 memory traffic bytes. Use when running on-device
  `msprof op` profiling or parsing `OPPROF_*` CSV summaries.
---

# `msprof op` 工具指南

本 Skill 用于真机单算子深度采集，覆盖**真机上板版 `msprof op`**（不带 `simulator`）的运行方式、产物目录以及 Roofline / L2 / 搬运字节数的数据处理。

## 1. 命令与参数

在 Ascend NPU 机器上运行，针对单个算子多轮重放采集多组硬件指标：

```bash
# 全量采集（默认生成 Roofline / Memory / Pipe / Compute 等完整单算子报告）
msprof op --output=./op_prof ./bench <args>

# 仅采集指定指标集以缩短采集时间（常用：Memory / PipeUtilization / ArithmeticUtilization / Roofline）
msprof op --output=./op_prof --aic-metrics=Memory,PipeUtilization,Roofline ./bench <args>

# 若程序内包含多个 kernel，按名称过滤目标算子避免全量重放太慢
msprof op --output=./op_prof --kernel-name="MyOpName*" ./bench <args>
```

## 2. 原始文件

输出目录 `<out_dir>/OPPROF_<时间戳>_<随机串>/` 包含：

- **`visualize_data.bin`**：面向 MindStudio Insight 的完整可视化数据包（内含 Roofline、各级存储数据流热力图、源码/指令热点）。
- **若干 `*.csv` 汇总表**（随 CANN 版本位于根目录或子目录如 `dump/` / `summary/`，常见如 `OpBasicInfo*.csv`、`Memory*.csv`、`PipeUtilization*.csv`、`Roofline*.csv`、`L2Cache*.csv` 等）：
  - 存储读写字节数与带宽：`GM Read / Write Bytes`、`L2 Read / Write`、`UB / L1 / L0A / L0B / L0C` 吞吐
  - 缓存命中率：`L2 Cache Hit Rate`、`ICache Hit/Miss Rate`
  - Roofline 指标：`Compute / Memory Bound`、实测 `AI`（Arithmetic Intensity）与峰值占比

## 3. 数据处理

### 方式 A：图形化查看（MindStudio Insight）
把整个 `OPPROF_*` 目录拉回本地，直接导入 **MindStudio Insight**，重点核对 3 项：
1. **Roofline 落点**：确认算子位于 Memory Bound 斜坡下方还是 Compute Bound 屋顶下方，以及距离理论天花板有多远；
2. **Memory 数据流图**：检查 GM ↔ L2 ↔ UB/L1 ↔ L0 各级真实搬运字节数与实测带宽；
3. **L2 Cache Hit Rate**：检查缓存命中率是否符合预期（例如是否发生 L2 thrashing）。

### 方式 B：命令行 CSV 解析与“搬运放大倍数”核算
把报告里的 **实际 GM 读写字节数** 除以 **理论最小读写字节数**：

```text
GM 搬运放大倍数 = (实测 GM Read Bytes + 实测 GM Write Bytes) / 理论最小输入输出字节数
```
- 接近 `1.0×`：无多余访存；
- 明显 `> 1.2×`：存在重复读取、Workspace 额外读写、非对齐重读或写回放大。

使用随附脚本 [parse_msprof_op.py](./scripts/parse_msprof_op.py) 自动扫描 `OPPROF_*` 下的全部 CSV 并提取存储、L2 与管线指标：

```bash
# 自动汇总 OPPROF_* 里的关键 CSV 字段
python3 ./scripts/parse_msprof_op.py ./op_prof

# 传入理论最小 GM 搬运字节数，自动计算 GM 搬运放大倍数
python3 ./scripts/parse_msprof_op.py ./op_prof --theo-bytes 16777216 --json-out op_report.json
```
