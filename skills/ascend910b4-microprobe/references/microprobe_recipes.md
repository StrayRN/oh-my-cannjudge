# Ascend 910B4 独立微基准参考手册

## 1. 单文件 `bisheng` 编译与 4 路 `msprof` 采集

可直接以同目录最小模板 [probe_template.cpp](./probe_template.cpp) 为起点，在目标 Ascend 910B4 机器上将多个候选实现（10–30 个 `k_0..k_N`）编译为单个可执行文件并执行分路采集：

```bash
export ASCEND_HOME_PATH=${ASCEND_HOME_PATH:-/usr/local/Ascend/ascend-toolkit/latest}
set +u; source "${ASCEND_HOME_PATH}/set_env.sh"; set -u

bisheng -x asc --npu-arch=dav-2201 -O2 -std=c++17 -DL2_CACHE_HINT \
  -I"${ASCEND_HOME_PATH}/include" \
  -I"${ASCEND_HOME_PATH}/include/experiment/runtime" \
  -L"${ASCEND_HOME_PATH}/lib64" -lruntime -lascendcl -lm \
  probe.cpp -o probe

# 1) 精度校验（输出/Workspace 预填毒值，覆盖可选输入 nullptr 分支）
./probe --check

# 2) 无偏 4 路采集（probe 内部按 Fwd+Rev 顺序执行，每次计时前执行 RO-192 冲刷）
rm -rf prof_pipe prof_cflt prof_off prof_shift
msprof --output=prof_pipe  --application=./probe --aic-metrics=PipeUtilization
msprof --output=prof_cflt  --application=./probe --aic-metrics=ResourceConflictRatio
msprof --output=prof_off   --application=./probe --ai-core=off
msprof --output=prof_shift --application='./probe --shift-icache' --aic-metrics=PipeUtilization
```

### `probe.cpp` 基准框架约定

- **共用同一份 GM 分配**：所有 A/B 候选核函数复用同一组设备缓冲区，消除不同 DRAM Stack 分布造成的 HBM 带宽差异。
- **`RO-192` 冷 L2 冲刷**：每次计时启动前运行一次 `192 MiB` 只读 AIV 核（`k_flush_ro192<<<40>>>`），干净驱逐 `96 MiB` L2 且不引入脏行写回噪声。
- **对称正逆序（`Fwd+Rev` / `ABBA`）**：先正序执行 5 次预热 + 5 次计时（`k_0..k_N`），再逆序执行 5 次预热 + 5 次计时（`k_N..k_0`），统计时汇总 `rows[5:10] + rows[15:20]`。
- **`--shift-icache`**：在相邻核启动间插入 `Blk=1` 占位核推进硬件轮询核游标，用于排查小网格（`Blk < 40`）冷 ICache 退化（关注周期 `P = 40 / gcd(Blk, 40) <= 5`）。

## 2. `op_summary_*.csv` 解析与核心指标

可直接通过同插件脚本 [parse_msprof.py](../../msprof-basic/scripts/parse_msprof.py) 解析：

```bash
python3 <plugin_root>/skills/msprof-basic/scripts/parse_msprof.py \
  --off prof_off --pipe prof_pipe --cflt prof_cflt \
  --prefix k_ --baseline k_0
```

如需在自定义脚本中读取，可使用以下最小解析片段：

```python
import csv, glob, statistics

def load_summary(root, prefix="k_"):
    csvs = sorted(glob.glob(f"{root}/PROF_*/mindstudio_profiler_output/op_summary_*.csv"))
    by_k = {}
    with open(csvs[-1]) as f:
        for row in csv.DictReader(f):
            name = row.get("Op Name", "")
            if name.startswith(prefix):
                by_k.setdefault(name, []).append(row)
    return by_k

def timed_rows(rows):
    return (rows[5:10] + rows[15:20]) if len(rows) >= 20 else rows[5:10]

def avg_metric(rows, col):
    vals = [float(r[col]) for r in timed_rows(rows) if r.get(col) not in ("", "N/A", None)]
    return statistics.mean(vals) if vals else -1.0
```

重点核对列名：
- 壁钟基线：`Task Duration(us)`（以 `--ai-core=off` 作为主壁钟真值，并留意 `Task Wait Time(us)`）
- AIV 指标：`aiv_total_cycles`、`aiv_vec_ratio`、`aiv_mte2_ratio`、`aiv_mte3_ratio`、`aiv_scalar_ratio`、`aiv_icache_miss_rate`
- UB 冲突：`aiv_vec_bankgroup_cflt_ratio`、`aiv_vec_bank_cflt_ratio`
- `MIX_AIC_1_2` 指标：`aic_total_cycles`、`aic_mac_ratio`、`aic_mte1_ratio`、`aic_mte2_ratio`、`aic_fixpipe_ratio`、`aic_scalar_ratio`、`aic_icache_miss_rate`

## 3. 50 MHz 核级 `get_sys_cnt()` 启动错峰与尾核探测

在核函数首尾记录全局同步的 50 MHz 硬件系统计数器（`1 tick = 0.02 µs`）：

```cpp
__global__ __aicore__ void k_trace_stagger(GM_ADDR ..., GM_ADDR traceGm) {
    const uint64_t t0 = get_sys_cnt();
    const uint32_t cid = get_block_idx();
    // ... 被测核函数主体 ...
    pipe_barrier(PIPE_ALL);
    const uint64_t t1 = get_sys_cnt();
    __gm__ uint64_t* slot = reinterpret_cast<__gm__ uint64_t*>(traceGm) + static_cast<uint64_t>(cid) * 8;
    slot[0] = t0;
    slot[1] = t1;
    slot[2] = t1 - t0;
    dcci(slot, SINGLE_CACHE_LINE, CACHELINE_OUT);  // 64B cache-line 对齐防核间伪共享 + 标量刷出
}
```

导出后可直接调用同插件脚本 [parse_sys_cnt.py](../../get-sys-cnt/scripts/parse_sys_cnt.py)（二进制传 `--binary --stride 8`）计算以下指标（基准 `minS = min_c(t0[c])`）：
- `Span = (max_c(t1[c]) - minS) * 0.02`
- `MeanCoreDur = mean_c(dur[c]) * 0.02`
- `LaunchStagger = (max_c(t0[c]) - minS) * 0.02`（40 AIV 上典型呈递增波，约 `0.480 µs`：`cid 0..7` 最早，`cid 32..39` 滞后约 `+0.34..+0.48 µs`）
- `EndSpread = (max_c(t1[c]) - min_c(t1[c])) * 0.02`

**可移植调度原则**：将额外余数或更重的分块优先分配给低 `cid`（AIV `0..31` / AIC `0..15`），给高 `cid`（AIV `32..39` / AIC `16..19`）分配较轻负载；切勿针对某一张物理卡硬编码慢核 `cid`。

## 4. 物理下限与 L2 缓存提示核对清单

- **先测纯访存基线**：优化访存受限算子前，先测 `16/32/64 KB` 突发粒度下的纯读（0 写）与纯写（0 读）上限（910B4 实测 HBM 纯读上限约 `757–763 GB/s`，L2 写入约 `3.2 TB/s`）。
- **`L2CacheAlter(ptr, CACHE_MODE_DISABLE)`（`bypX`，需 `-DL2_CACHE_HINT`）**：
  - **仅适用于**总工作集（`X + Y`）超过 `96 MiB` L2 且需要防止只读流 `X` 驱逐复用的 `Y` 的场景；
  - **严禁用于** `< 96 MiB` 张量（会关闭 L2 预取与合并，典型退化 `+0.9..+1.7 µs`）；
  - **严禁对输出 `Y` 开启旁路**（会触发明显写回带宽骤降）。

## 5. 6 分布 FP64 对抗精度门禁清单

提交前或优化近似/规约/递推路径后，除常规随机样例外，建议用 FP64 CPU 参考实现覆盖以下 6 类对抗输入分布（输出与 Workspace 均预填毒值 `0x5A` / `0x7C00`）：

| 分布 | 构造方式 | 重点暴露的问题 |
|---|---|---|
| `U[-1, 1]` | 均匀分布 | 基础数值精度、符号位、FP16/BF16 舍入偏差 |
| `N(0, 1)` | 标准正态 | 尾部极端值、非均匀动态范围、softmax/exp 溢出 |
| `N(0, 0.5)` | 窄正态 | 中低幅值区间精度与分段近似边界 |
| `DC=10 + h0=0` | 恒定大直流偏置（如 `+10`）配合零初态 | 非零均值引起的方差/归一化灾难性抵消、递推初态漏初始化 |
| `Ones` | 全 `1.0` 常数输入 | 累加长度偏差、长规约尾数丢失、维度索引/跨距越界 |
| `NearZeroCancel` | 正负近等大值对消（使结果接近 `0`） | FP16/BF16 中间累加精度不足、融合乘加顺序引起的相对误差放大 |

若算子支持可选输入（如 `bias` / `h0` / `mask` 为 `nullptr`）或尾块非对齐 shape，应在上述分布上分别核对有/无可选输入及非对齐尾块路径。
