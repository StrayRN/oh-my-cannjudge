---
name: get-sys-cnt
description: >-
  How to instrument an Ascend C kernel with `get_sys_cnt()` (`50 MHz = 0.02 us`
  per tick) on real NPU hardware to capture per-core `(start, end, dur)`
  timestamps across all cores and parse the raw dump into `Span`,
  `MeanCoreDur`, `LaunchStagger`, `EndSpread`, straggler core ranking, and a
  per-core HTML bar chart via `scripts/parse_sys_cnt.py`. Use when
  instrumenting kernels with `get_sys_cnt()` or analyzing per-core timing
  dumps.
---

# `get_sys_cnt()` 工具指南

本 Skill 介绍真机 kernel 内 `get_sys_cnt()` 软打点的插桩写法、原始时间戳导出以及多核时间分布计算。

- 一键解析与多核条形图生成脚本：[parse_sys_cnt.py](./scripts/parse_sys_cnt.py)

## 1. kernel 插桩与 Host 导出

在真机测试 kernel 里给每个逻辑核预留 **1 条独立 64 B Cache Line**（`8 × uint64_t`，共 `N_cores × 64 B` 的 GM 缓冲 `traceGm`），**严禁使用 `cid * 3`（24 B）** 导致相邻核标量 D-Cache 伪共享覆写，且写完必须调用 `dcci` 刷出到 GM：

```cpp
__global__ __aicore__ void k_trace_stagger(..., GM_ADDR traceGm) {
    const uint64_t t0 = get_sys_cnt();
    const uint32_t cid = get_block_idx();

    // ... 被测 kernel 主体（若要细分 Stage，可在阶段边界加 pipe_barrier(PIPE_ALL) 后再读 get_sys_cnt()）...

    pipe_barrier(PIPE_ALL);  // 须等待全部搬运与计算管线排空后再读取结束时间
    const uint64_t t1 = get_sys_cnt();

    __gm__ uint64_t* slot = reinterpret_cast<__gm__ uint64_t*>(traceGm) + static_cast<uint64_t>(cid) * 8;
    slot[0] = t0;
    slot[1] = t1;
    slot[2] = t1 - t0;
    dcci(slot, SINGLE_CACHE_LINE, CACHELINE_OUT);  // 910B4 标量写 GM 必须按 64B cache line 刷出
}
```

Host 侧在 `aclrtSynchronizeStream` 后用 `aclrtMemcpy` 把 `N_cores × 8` 个 `uint64_t` 拷回主机，直接存成：
- **二进制文件**（原始小端 `uint64_t[N_cores * 8]`，配合 `--binary --stride 8`；兼容旧版 `uint64_t[N_cores * 3]` 默认 `--stride 3`），或
- **文本 CSV**（每行 `cid,t0,t1`、`cid,t0,t1,dur`，或多阶段单调时间戳 `cid,t0,t1,t2,...` 自动拆解 `Stage0..K`）。

## 2. 原始数据

每个逻辑核 `cid ∈ [0, N_cores - 1]` 对应 3 个 64 位无符号整数（硬件系统计数器 tick 值）：
- `t0[cid]`：该核开始执行的 tick
- `t1[cid]`：该核排空全部管线后的结束 tick
- `dur[cid] = t1[cid] - t0[cid]`：该核自身总耗时 tick

在 Ascend 910B4 上，系统计数器频率固定为 **`50 MHz`**，即：
- **`1 tick = 0.02 µs = 20 ns`**（如用于其他频率芯片，可通过 `--freq-mhz` 调整）。

## 3. 一键解析与画图命令

```bash
# 解析 CSV（cid,t0,t1）并打印指标 + 最慢 Top-5 尾核 + 生成交互式 HTML 多核条形图
python3 ./scripts/parse_sys_cnt.py trace.csv --html cores_gantt.html

# 解析 64B cache-line 对齐二进制 uint64_t[N*8] dump（默认 50 MHz）
python3 ./scripts/parse_sys_cnt.py trace.bin --binary --stride 8 --html cores_gantt.html --json-out cores_stats.json
```
