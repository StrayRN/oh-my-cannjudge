---
name: ascend910b4-microprobe
description: >-
  Run isolated Ascend 910B4 real-silicon micro-probes with standalone bisheng
  and msprof to establish empty-launch and pure-HBM/L2 physical floors, measure
  UB slice/bank-group throughput, PIPE_V instruction cycles, MTE2/MTE3 burst
  and stride bandwidth, pipeline concurrency, transpose/permute ops, cross-core
  sync, per-core get_sys_cnt() dispatch-wave skew, and Cube pipeline performance.
  Use before choosing an operator architecture or during fast A/B kernel tuning
  on real NPU hardware.
---

# Ascend 910B4 真机微基准工具指南

本 Skill 用于在 Ascend 910B4 真机上通过独立 `bisheng` 单文件微基准与 `msprof` 测定硬件物理下限、开展无偏 A/B 对比，并查询或沉淀实测芯片常量。

- 实测硬件常量与芯片微架构图谱：[910b4_silicon_atlas.md](./references/910b4_silicon_atlas.md)
- 单文件编译、冷 L2 采集、6 分布精度清单与 `get_sys_cnt()` 参考手册：[microprobe_recipes.md](./references/microprobe_recipes.md)
- 最小单文件微基准模板（含 `RO-192` + `ABBA` + `--shift-icache` + `get_sys_cnt()` + 毒值 `--check`）：[probe_template.cpp](./references/probe_template.cpp)

## 1. 标准实验流程

1. **建立物理下限**：
   - 在临时目录（如 `/tmp/<probe_name>`）用单文件 `bisheng -x asc --npu-arch=dav-2201 -O2 -std=c++17` 将候选实现（`k_0..k_N`）打进同一个可执行文件并复用**同一份 GM 内存分配**，消除不同 DRAM Stack 分布引入的带宽波动并跳过完整 `aclnn` 编译。
   - 调优计算核前，先测**空核发射下限**（`Blk ∈ {8, 10, 16, 20, 32, 40}`）与**零计算纯读 / 纯写 / 拷贝带宽下限**。
2. **冷 L2 与无偏对称采集**：
   - **冷 L2 冲刷（`RO-192`）**：每次计时启动前先运行一次 `192 MiB` 只读冲刷核（覆盖 `96 MiB` L2），避免 `< 96 MiB` 张量出现伪热 L2 或脏写回干扰。
   - **对称 A/B（`Fwd+Rev` / `ABBA`）**：先稳频预热并执行 `prewarm=5`，再按偶数次正序 + 逆序交替执行，抵消温漂与 `msprof` 奇偶次相位偏移。
   - **双模式采集**：同时采集 `--ai-core=off`（真实壁钟耗时）与 `--aic-metrics=PipeUtilization` / `ResourceConflictRatio` / `ArithmeticUtilization`；测小网格（`Blk < 40`）或早退分支时追加 `--shift-icache`（插 `Blk=1` 推进核游标，检验 `P = 40 / gcd(Blk, 40) <= 5`）。
   - **毒值精度校验**：将输出与 Workspace 填满非零毒值（`0x5A` / `0x7C00`），与 FP64 参考值比对，并同时覆盖可选输入存在与 `nullptr`（如 `hasBias=1` 与 `0`）路径。
3. **用 `get_sys_cnt()` 拆解核间尾延迟**：
   - 采集每核 50 MHz（`0.02 µs/tick`）的 `(start, end, dur)` 至 **`N_cores × 8`（64 B cache-line 对齐 + `dcci` 刷出，防相邻核标量 D-Cache 伪共享）** 缓冲，区分确定性递增 `cid` 发射波（`cid 0..39` 约 `+0.48 µs`）与单卡 NoC/HBM 偏斜；较重或余数任务优先分给低 `cid`，不硬编码单卡慢核编号。
4. **折算周期并沉淀图谱**：
   - 用 `aiv_total_cycles` / `aic_total_cycles` 除以总重复次数，每轮只扫单个变量直至 `bg_cflt` / `bk_cflt` 归零或逼近实测物理下限；验证通过的通用常量追加至 [910b4_silicon_atlas.md](./references/910b4_silicon_atlas.md)。

## 2. 常见探测维度

| 维度 | 扫描变量（`k_0..k_N`） | 关键指标 |
|---|---|---|
| 物理下限 | 空核发射（`Blk=8..40`）、纯读 / 纯写 / 拷贝（`16–64 KB`、`bypX` 对比常规） | `OFF µs`、`GB/s`、`aiv_total_cycles` |
| 发射错峰与尾核 | 每核 `get_sys_cnt()` `(start, end, dur)`（`cid 0..39` / `0..19`） | `LaunchStagger`、`EndSpread`、`Span - Mean` |
| UB `PIPE_V` 排布 | `(dst, src0, src1)` 跨 `[0,64K)` / `[64K,128K)` / `[128K,192K)` × bit-8（`+0`/`+64f`）、`blkStride`、dtype | `cyc/op`、`bg_cflt`、`bk_cflt` |
| 管线并发 | `PIPE_V` + `MTE2` + `MTE3` 跨独立与共享 `64 KB` UB Slice、环形缓冲深度 `B2/B3/B4` | 并发对比单测 `aiv_time`、双 AIV BIU 偏斜 |
| `MTE2/MTE3` 带宽 | `blockLen`（`32B..2KB`）、2 的幂对比补齐 `srcStride`、`DataCopy` 对比 `DataCopyPad`、`L2CacheAlter`（仅 `> 96 MiB`） | `GB/s`、`mte2/mte3_time` |
| 转置与重排 | `TransDataTo5HD` / `vnchwconv` / `vgather` / `vreducev2` / `vbrcb` 跨 UB Slice 与 dtype | `cyc/op`、`bg_cflt`、`bk_cflt` |
| 同步与原子操作 | `SyncAll`、`CrossCoreSetFlag` 子组、`SetAtomicAdd` 竞争 | 延迟 `µs`、吞吐 |
| Scalar 与 ICache | `set_vector_mask` 切换、`pipe_barrier`、展开因子、`--shift-icache` | `aiv_scalar_ratio`、`aiv_icache_miss_rate` |
| Cube（`AIC`） | `LoadData` / `ND2NZ` + `Mmad` + `Fixpipe`（`128B` 对比 `256B` 跨距）跨 `(M,N,K)` 与 `AIC↔AIV` L2 接力 | `aic_mac_ratio`、`fixpipe_time`、`m1/m2` |

## 3. 关联解析与剖析工具

微基准产生的原始数据可直接复用本插件同级工具进行解析或深入下钻（均按需调用）：

- `op_summary_*.csv` 多目录合并与对称 ABBA 解析：[msprof-basic](../msprof-basic/SKILL.md)（`parse_msprof.py`）
- `get_sys_cnt()` 原始 dump 指标汇总与多核条形图：[get-sys-cnt](../get-sys-cnt/SKILL.md)（`parse_sys_cnt.py`）
- `.o` 静态段对齐、符号体积与反汇编检查：[elf-inspect](../elf-inspect/SKILL.md)（`elf_gate.py`）
- `0.6 ns` 单核指令级流水线仿真与 HTML 甘特图：[msprof-op-simulator](../msprof-op-simulator/SKILL.md)（`trace_to_gantt.py`）
