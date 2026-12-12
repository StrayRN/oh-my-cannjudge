---
name: msprof-basic
description: >-
  How to run real-NPU `msprof` (`--ai-core=off` and `--aic-metrics=...`) on
  Ascend 910B4 and parse its raw `op_summary_*.csv` output to extract unbiased
  `Task Duration(us)`, cycles, pipe utilization ratios, UB bank conflict rates,
  and ICache miss rates. Use whenever running `msprof` or parsing
  `op_summary_*.csv`.
---

# `msprof` 工具指南

本 Skill 用于真机测速与 PMU 采集。

## 1. 命令与参数

在 Ascend NPU 机器上运行，不同采集模式**分开执行**以免互相干扰：

```bash
# A. 测真实壁钟耗时（关闭 AI Core PMU 采样，无额外计数扰动）
msprof --output=prof_off  --application=./probe --ai-core=off

# B. 测总周期、各硬件管线利用率与 ICache Miss
msprof --output=prof_pipe --application=./probe --aic-metrics=PipeUtilization

# C. 测 UB Bank / BankGroup 冲突率
msprof --output=prof_cflt --application=./probe --aic-metrics=ResourceConflictRatio

# D. 可选：测具体算术/指令类型占比
msprof --output=prof_arith --application=./probe --aic-metrics=ArithmeticUtilization
```

*(若被测程序支持传参，用引号包住 `--application='./probe --arg1'`。)*

## 2. 原始文件

每次运行会在 `--output` 目录下生成 `PROF_<编号>_<时间戳>_<随机串>/`，原始数据表路径：

```text
<out_dir>/PROF_*/mindstudio_profiler_output/op_summary_*.csv
```

- 标准 CSV 表格，**设备每执行一次 kernel，表里对应生成一行**。
- 常见关键列名：
  - 标识：`Op Name`、`Task Type`、`Block Dim`
  - 壁钟：`Task Duration(us)`、`Task Start Time(us)`、`Task Wait Time(us)`
  - AIV 指标：`aiv_total_cycles`、`aiv_vec_ratio`、`aiv_mte2_ratio`、`aiv_mte3_ratio`、`aiv_scalar_ratio`、`aiv_icache_miss_rate`
  - AIC 指标：`aic_total_cycles`、`aic_mac_ratio`、`aic_mte1_ratio`、`aic_mte2_ratio`、`aic_fixpipe_ratio`、`aic_scalar_ratio`、`aic_icache_miss_rate`
  - 冲突指标：`aiv_vec_bankgroup_cflt_ratio`、`aiv_vec_bank_cflt_ratio`

## 3. 一键解析脚本

使用随附脚本 [parse_msprof.py](./scripts/parse_msprof.py)：

```bash
# 单目录解析（只看 --ai-core=off 的 Task Duration）
python3 ./scripts/parse_msprof.py --off prof_off --prefix k_

# 多目录合并 + 指定基线算子计算加速比与时间差（默认 median 抗主频毛刺，可用 --agg mean）
python3 ./scripts/parse_msprof.py \
  --off prof_off --pipe prof_pipe --cflt prof_cflt \
  --prefix k_ --baseline k_base --json-out msprof_summary.json

# 全量 aclnn OPP 多 shape 回归（同名算子按 Input Shapes/Data Types 分组，MIX_AIC_1_2 自动展开 AIC 列与 GHz）
python3 ./scripts/parse_msprof.py --pipe prof_opp --prefix FusedPropStep --group-by-shape --warmup 1
```
