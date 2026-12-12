---
name: msprof-op-simulator
description: >-
  How to run CANN `msprof op simulator` (CPU camodel, `0.6 ns` resolution) for
  Ascend 910B4 using single-core `BlockDim=1` + `SIM_CID` slicing, and how to
  parse raw `OPPROF_*/simulator/trace.json` into wall-clock pipe unions,
  prologue/spill/collision metrics, Perfetto JSON, and interactive HTML SVG
  Gantt charts via `scripts/trace_to_gantt.py`. Use when running CPU
  instruction-level simulation or converting simulator `trace.json` to reports
  and Gantt charts.
---

# `msprof op simulator` 工具指南

本 Skill 负责 0.6 ns 指令级仿真与流水线处理，覆盖 `msprof op simulator` 的单核仿真运行方式，以及原始 `trace.json` 的解析与可视化转换。

- 单核 `BlockDim=1 + SIM_CID` 隔离补丁与环境配置模板：[camodel_trace_playbook.md](./references/camodel_trace_playbook.md)
- 一键解析与甘特图生成脚本：[trace_to_gantt.py](./scripts/trace_to_gantt.py)

## 1. 命令与准备

`msprof op simulator` 是 **CPU 端周期级仿真器（camodel）**，加载 `--soc-version=Ascend910B4` 仿真库，不依赖物理 NPU 型号。

1. **在临时副本里改成单核 `BlockDim=1` + `SIM_CID` 注入**（不要直接仿 20/40 核，否则极慢且日志数百 MB）：
   - 在临时副本的 `op_host` 里将目标分支设为 `SetBlockDim(1U)`，并把 `std::getenv("SIM_CID")` 写入 tiling 保留字段；
   - 在临时副本的 `op_kernel` 里读该保留字段替代 `get_block_idx()`（多核 `SyncAll` 在单核仿真副本中桩化）；
   - 编译并安装到隔离 `opp` 目录，通过 `ASCEND_CUSTOM_OPP_PATH` 和 `LD_LIBRARY_PATH` 指向该目录。
2. **启动单核仿真（可并行多个逻辑核 `SIM_CID=0,1,8...`）**：

```bash
SIM_CID=0 msprof op simulator \
  --soc-version=Ascend910B4 \
  --core-id=0 \
  --output=./sim_c0 \
  ./bench <args>
```

## 2. 原始文件

原始输出位于：

```text
<out_dir>/OPPROF_*/simulator/trace.json
```

标准 Chrome Trace JSON（`{"traceEvents": [...]}`），每条 `ph == "X"` 记录就是**一条硬件指令**：

| 字段 | 含义 | 示例 |
|---|---|---|
| `pid` | 子核标识 | `core0.cubecore0`（AIC）、`core0.veccore0`（AIV0）、`core0.veccore1`（AIV1） |
| `tid` | 9 条硬件管线之一 | `SCALAR`、`FLOWCTRL`、`MTE2`、`MTE1`、`CUBE`、`FIXP`、`VECTOR`、`MTE3`、`CACHEMISS` |
| `ts`, `dur` | 起始时间与持续时长（`µs`，分辨率 `~0.6 ns`） | `ts: 1234.447`, `dur: 0.236` |
| `name` | 硬件指令 opcode | `MMAD`、`FIX_L0C_TO_DST`、`MOV_OUT_TO_UB`、`VADD`、`VGATHER`、`MOVEMASK`、`ST_XD_XN_IMM`、`WAIT_FLAG_DEV` |
| `args` | 搬运字节数与寄存器/地址明细 | `{"process_bytes": "128", "detail": "Src:OUT,Dst:UB,XD:X4=0x1c80,XN:X1=0x11315800,..."}` |

## 3. 一键处理命令

```bash
# 单个或多个仿真目录一键产出 *_report.json + *.html + index.html（可选 --perfetto）
python3 ./scripts/trace_to_gantt.py ./sim_c0 ./sim_c1 --out ./vis_out --perfetto
```
