# Ascend 910B4 硬件实测常量与微架构图谱

基于 `Ascend910B4`（`20 AIC / 40 AIV`，`dav-c220-cube` / `dav-c220-vec`，`NpuArch=2201`，`CANN 9.0.0`）真机实测与 `0.6 ns` 仿真交叉验证整理，仅保留可跨算子复用的芯片常量与通用微架构规律。

---

## 1. 芯片规格、频率、存储与发射下限

- **核拓扑与实测主频**：`20 AIC / 40 AIV`（`1 AIC : 2 AIV` FFTS+ 子组）；真机稳态实测主频 AIV **`1.64–1.65 GHz`**、AIC **`1.58–1.62 GHz`**（空闲降频至 `800 MHz` 会慢 `2.06×`，冷测前须批量启动稳频并在 `msprof op` 核对 `Current Freq == 1650`）。
- **各级存储容量**：`L1 = 512 KB`、`L0A = 64 KB`、`L0B = 64 KB`、`L0C = 128 KB`、`UB = 192 KB`（`3 × 64 KB` 物理 Slice）、`L2 = 96 MiB`（`100,663,296 B`）、`HBM = 32 GB`。

| 基准项 | 实测值 |
|---|---|
| 40 AIV L2（`96 MiB`）纯读 / 纯写 / 拷贝 | `3.24 TB/s` / `2.91 TB/s` / `3.03 TB/s` |
| 40 AIV HBM（`32 GB`）纯读 / 纯写 / 拷贝 | `763 GB/s` / `735 GB/s` / `624 GB/s` |
| 20 AIC Cube `2048²` FP16 / FP32（`HF32=OFF`） | `212.1 TFLOPS` (`81 µs`) / `65.1 TFLOPS` (`264 µs`) |
| 预热空核发射（`icache_miss=0`，直启）`AIV_ONLY` `8/16/20/40 AIV` | `0.68 / 0.78 / 0.84 / 1.06–1.08 µs` |
| 预热空核发射（`icache_miss=0`，直启）`MIX_AIC_1_2` `8/20 AIC` | `0.54–0.58 / 0.68 µs` |
| 冷 ICache 首轮额外惩罚 / 高层 `TPipe`/`TBuf` 标量样板开销 | `~1.3–1.5 µs` / `~1.0–1.3 µs`（`< 1.5 µs` 极小核须用 raw CCE `__ubuf__`） |

### 发射与调度通用规律
1. **`ASCENDC_TPL_AIV_ONLY` vs `MIX_AIV_1_0`（`+2.6–3.0 µs` 隐性等待）**：`MIX_AIV_1_0` 会注入 `intercoreSync=1` / `MIX_AIC`，`msprof --application` 将 **`+2.75–3.10 µs`** 隐藏在 `Task Wait Time(us)` 中，而 `aclrtEvent` / `msprof op` / 评测框架支付全部开销。纯向量无跨核 `SyncAll` 算子一律使用 `ASCENDC_TPL_AIV_ONLY`；仅在需要零 workspace 硬件 `SyncAll<true>()` 时使用 `ASCENDC_TPL_MIX_AIV_1_0`。
2. **小网格冷 ICache 轮询周期律**：硬件按周期 `P = CoreNum / gcd(BlockDim, CoreNum)` 轮询分派核心。在 `<= 10` 次预热的评测框架下，`Blk=1`（`P=40`）首测必踩冷 ICache（`+0.70–1.00 µs`）；选用使 `P <= 5` 的 `BlockDim`（如 `40 AIV` 用 `Blk=8/10`，`20 AIC` 用 `Blk=4/10`，空闲核早退）可保证全核 ICache 预热命中。
3. **确定性递增 `cid` 启动错峰（`+0.48 µs`）**：硬件按 `cid` 从小到大按 `5 × 8` AIV / `5 × 4` AIC 发射（`cid 0..7: 0–0.14 µs`，`cid 32..39 / 16..19: +0.34–0.48 µs`）。重负载或余数分块优先分给低 `cid`（`0..31` AIV / `0..15` AIC），高 `cid` 分轻负载，切勿针对单卡硬编码慢核编号。
4. **CANN 9.0.0 自动包装序言税（`+0.20–0.35 µs`）**：自动包装器默认注入 `SetSysWorkspaceForce`（`~0.175 µs`）与 `GetUserWorkspace`；`MIX_AIC` 还会注入 `icache_preload(1)`、`set_ffts_base_addr` 及 `matmul::clearWorkspace`（`~2.2–3.5 µs`）。不使用 AscendC KFC Matmul 的 raw-CCE `MIX_AIC` 核可空实现 `matmul::clearWorkspace` 省去清零税（保留 `16 MB` reserved workspace 偏移约定）。

---

## 2. UB（`192 KB`）与 `PIPE_V` 向量微架构规律

- **物理拓扑**：`3 × 64 KB` 独立 Slice（`[0,64K)`、`[64K,128K)`、`[128K,192K)`），每 Slice 每周期最多 2 端口；`512 B`（`128 float`）Bank-Group 周期按地址 bit-8 拆分为 `b0`（`0 mod 128f`）与 `b1`（`64 mod 128f`）。

| 指令与排布（`40 AIV`，`25,600` reps） | `Cyc/rep` | `bg_cflt` | `bk_cflt` | 结论 |
|---|---:|---:|---:|---|
| `vadd / vmul / vmuls` 跨 Slice + 异 bit-8（`0, 64K, 128K+64f`） | **`1.13–1.15`** | `0.000` | `0.000` | 最优基准；FMA 拆为 `vmul + vadd`（`2.28 cyc`） |
| `vadd` 同 bit-8 / 同 Slice / `+8f..+32f mod 128f` | `2.14 / 2.15 / 2.99` | `0.465 / 0 / 0.610` | `0 / 0.468 / 0.277` | 双输入必须满足 `bit8(src0) != bit8(src1)` 且跨 Slice |
| `vmla`（`3R+1W`） | `4.17` | `0.481` | `0.000` | 端口竞争，优先拆成 `vmul + vadd` |
| `vdiv` 跨 Slice 异 bit-8 / `vdiv(1.0f, s)` (`src0Rep=0`) | **`2.36`** | `0.000` | `0.000` | 硬件 `vdiv` 为 `94.0%` 0-ULP、`MaxUlp=1`；同 bit-8 降到 `4.37 cyc` |
| `vrec` / `vrec+1NR` / `vrec+2NR` | `1.30 / 5.89 / 10.48` | `0 / 0.17 / 0.19` | `0.000` | `vrec` 仅 `~8.5 bit` 精度；`vdiv(1,s)` 比 `vrec+2NR` 快 **`4.4×`** 且更准 |
| `vmul` `src0Rep=0, src1Rep=8` vs `src0Rep=8, src1Rep=0` | **`1.35`** vs `1.84` | **`0.000`** vs `0.273` | `0.000` | **可交换广播口律**：`repStride=0` 广播操作数放 `src0` 零冲突（`1.36×`） |
| Raw `vcgadd` / `vcpadd` / `vbrcb` vs `vcadd` (`WholeReduceSum`) | **`1.14–1.15`** vs `7.43` | `0.000` | `0.000` | FP32 行归约用 2 级 `vcgadd`/`vcgmax`（`~1 cyc`），避开 `vcadd`/`vcmax`（`3–7 cyc`）与高层 `Brcb` 隐藏 `ResetMask()` |
| `vreducev2` / `vgather`（`256 B` 步长） | `13.45` / **`35.36`** | `0.019` / `0.769` | `0.000` | `vgather` 在 `256 B` 步长触发灾难冲突，严禁用于矩阵转置 |
| `scatter_vnchwconv_b32` `256 B` vs `288 B` / `320 B` | `10.05` vs **`4.07–6.26`** | `0.696` vs **`0.000`** | `0.000` | 互质/半互质步长（`9`/`10` 块）消冲突；用 `vld_va_reg` 替代 `TransDataTo5HD` 栈数组；16 个 dst 地址必须互异（重复触发异常 `507035`） |
| `13-op SterbenzExactDiv`（0-ULP IEEE 精确除法，9 屏障 + 3-Slice 异 b8） | **`19.48–19.98`** | `0.000–0.002` | `0.008` | 严守 3-Slice 异 bit-8 分区，否则退化 `+4.3–5.0 cyc/rep` |

### `PIPE_V` 流水与对齐核心规律
1. **无屏障（`NoBar`）硬件 RAW 延迟阈值**：`vbrcb → vsub` 精确 **9 周期**（`rep >= 10` 比特精确免 `pipe_barrier`）；FP32 ALU 链路精确 **15 周期**（`rep >= 16` 免 `pipe_barrier`）。因延迟 `15` 为奇数，**偶数 `repT`**（`repT - 15` 为奇 → `b0↔b1` 交替）冲突低于奇数 `repT`；中小 shape 适当降低 `BlockDim` 以跨过 `rep >= 16` 往往净收益显著。
2. **非整 32 B 写掩码 `6.6×` UB RMW 悬崖**：任何 `vector_mask` 写入**非 32 B 整块**（如 `4.5` 块或高 `16 B`）都会触发 **`7.25–8.3 cyc/rep`** 的读改写停顿。写掩码一律向上取整到 `32 B` 倍数（`16 half / 8 float`），尾列清零用全块 `vand` 掩码表替代部分掩码。
3. **步长 Bank-Lock 与回绕规律**：
   - `repStride = 16` 块（`512 B`）或 `dstRep = 64` 块（`2048 B`）会将所有 repeat 锁死在同 Bank/Bank-Group（`bg/bk` 冲突 `10–23%`，吞吐掉至 `4.5–7.2 cyc/rep`）。
   - 修复：向量 ALU 保持 `repStride = 8` 块（`256 B`）；Band-major 归约若单 Band 为 `2048 B` 倍数，Band 间步长补 **`+256 B`**（1 个 Bank-Group）或 `dstStride = 1` 互质 `sRep = 65` 块；同 Slice 内大数组步长错开 `+(2k+1)×128f`（`+512 B`）；奇数 repeat（如 `192f`）行排布给奇数行加 `+64f` 翻转 bit-8 奇偶性。
4. **`MOVEMASK` 与 `V→S` 停顿消除**：内循环调用 `set_vector_mask` 会排空 `PIPE_V`（可占向量耗时 `25–42%`），应保持全 1 掩码不变；需要按步偏移的 VA 表或 `vgather` 索引不要在循环内用 `PIPE_V→PIPE_S` 标量更新，改用 `vadds(int16/int32)` 直接在 `PIPE_V` 上向量化递增（`~0.015 µs`，零 `ScWt`）。

---

## 3. MTE2 / MTE3、L2、HBM 与多核访存规律

1. **`DataCopyPad` 与 `align_b32` 悬崖**：
   - 单突发 `DataCopyPad`（`blockCount=1`）32B 对齐零开销（`3.24 TB/s` L2），16B 对齐仅降 `15%`；但**多块非对齐 `DataCopyPad`**（如 `blockLen=24 B × 384`）带宽暴跌 **`160×`**（`20.1 GB/s`）。
   - `copy_gm_to_ubuf_align_b32` 在 `<= 1 KB` 小突发上比 `copy_gm_to_ubuf` 慢 **`2.8×`**。核切分应优先给前 `N-1` 个核分**偶数任务数**使偏移与长度天然 32B 对齐，仅把非对齐尾留给最后 1 个核（或用 `src - 4` 原生 32B 加载配合半块交换解包）。
2. **突发粒度与连续性**：
   - 用 **1 条 2D 跨距 `copy_gm_to_ubuf(nBurst=K)`** 替代 `K` 次串行小突发可降 MTE2 耗时 `2×–5.4×`。
   - AIV `4 KB` 小突发 L2 带宽减半（`6–8 GB/s` vs `8+ KB` 的 `14–15 GB/s`）；带 `srcGap/dstGap` 的跨距 `512 B` 拷贝仅 `10–17 GB/s`，而连续 `16–32 KB` 突发可达 **`65–87 GB/s`**（`4–5×`）。
3. **同 UB Slice `MTE2 ↔ PIPE_V` 争用与双 AIV BIU 饥饿**：
   - 切勿让重冷 HBM `MTE2` 写入与 `PIPE_V` 正在读的数组共享同一个 `64 KB` UB Slice（实测降有效带宽 `60–230 GB/s`），也不要过晚释放 `MTE2` 导致 `wait_flag` 暴露。
   - 40 AIV 单波冷 HBM 流式核下，过深的 `B3`/`B4` 预取环易引发同物理核双 AIV BIU 优先级饥饿（`±8–11 µs` 锯齿偏斜）；退回 **`B2`（2 槽环）** 可恢复公平仲裁（高延迟 `align_b32` 主导流除外）。
4. **冷 HBM 锁步波次与 DRAM Stack 偏差**：
   - 40 AIV 多波冷 HBM 流式访问保持**锁步波次顺序**（`tid = w * 40 + blk`，`wOff = 0`）比核内连续或 `blk & 3` 打散高 **`+49–54 GB/s`**（提升 DRAM row-buffer 命中）。
   - 2 的幂大步长 GM 对 `aclrtMalloc` DRAM Stack 排布敏感（不同分配波动约 `~6.5%`），A/B 微基准必须复用同一份 GM 分配。
5. **L2 旁路与冷 L2 测量纪律**：
   - `L2CacheAlter(ptr, CACHE_MODE_DISABLE)`（需 `-DL2_CACHE_HINT`）**仅适用于** `X + Y > 96 MiB` 且需保护复用 `Y` 不被只读流 `X` 驱逐的场景；`< 96 MiB` 张量开启退化 `+0.9–1.7 µs`，且严禁对输出 `Y` 开启。
   - `msprof op` 默认 `--warm-up=10` 会让 `< 96 MiB` 张量伪装成热 L2；冷 HBM 评测须先稳频 + ICache 预热 + `> 96 MiB` L2 冲刷核（推荐只读 `RO-192`），再用 `--warm-up=0 --launch-skip-before-match=<N>`。

---

## 4. Scalar、GM 栈溢出、ICache 与 `.rodata` 规律

1. **AIV L1I 两级阈值**：
   - 单函数符号超过 **`14–16 KB`** 触发 AIV L1I 抖动（`aiv_scalar_wait_ib_time` 暴涨 `+12–19 µs`）；
   - 当数据工作集驱逐 `96 MiB` L2（`> 80 MB`）时，即使总符号 `< 10 KB`，只要**内层热循环体 `> 4 KB`**，L1I miss 就会穿透 L2 直达 HBM（`~180–250 cyc/miss`），须用 `#pragma clang loop unroll(disable)` 将热循环控制在 **`< 3.5 KB`**。
   - 不要给高频内层单步 helper 加 `noinline`（每次调用刷新指令缓冲可累加 `+10–18 µs` `ScIB`）；应按形态拆分为独立 `< 6–8 KB` 的 TilingKey 并全内联热循环。
2. **GM 栈溢出与 `O(cid)` 序言陷阱**：
   - `dav-c220` 局部栈位于 GM/L2，每次 `ST_XD_XN_IMM` 约 **`37–38 cyc`（`22.5 ns`）**，20 核 L2 争用下更高。避免运行期索引局部小数组（如 `arr[slot]`、`DirectTask[8]`）和 `> 8` 参数的 `noinline` 调用（用标量寄存器轮转状态，必要时用 `ccec -Wframe-larger-than=1` 检查）。
   - 核任务划分须为 `O(1)` 闭式计算，避免 `O(cid)` 循环让末尾 `core 19` 支付 `19×` 启动延迟。
3. **运行期 `event_t` 数组与 `.rodata` `DCCI` 悬崖**：
   - 用运行期数组索引 `SetFlag/WaitFlag(evArr[slot])` 会触发 `PIPE_S` 串行化（慢 **`6.5×`**，`scl% ~ 99.7%`）；必须以编译期常量 `EVENT_ID0/1/2` 展开 `B2/B3` 环。
   - 设备侧运行期索引局部 `constexpr` 查找表会落到 `.rodata` 并生成 **`FLOWCTRL DCCI`**（约 `+0.26 µs`/次），改为模板参数或立即数三目表达式。
4. **未缓存 GM `tiling` 60 核并发读争用**：`20 AIC + 40 AIV` 在核入口同时读同一条 GM `tiling` 缓存行会产生 **`+4.1–5.6 µs`** 争用；小 shape 专核可常量化参数或按核跨缓存行复制 tiling。

---

## 5. Cube（`20 AIC`）、`FIXP`、`ND2NZ` 与 `AIC ↔ AIV` 协同规律

### Cube 吞吐与精度实测（`20 AIC`）

| 模式与 Tile `(M, N, K)` | 吞吐（20 AIC） | `µs/tile` | `mac%` | 精度备注 |
|---|---:|---:|---:|---|
| Native FP32 `HF32=OFF` (`64×64×64` / `128×64×128` / `128×128×128`) | `23.8 / 42.0 / 54.5 TFLOPS` | `0.44 / 1.00 / 1.54` | `47 / 68 / 85%` | IEEE FP32 精确通过 |
| Native FP32 `HF32=ON` (`128×128×128`) | `110.7 TFLOPS` | `0.76` | `86.1%` | `MERE ~1e-3`，**不满足 FP32 精度** |
| FP16 1-Pass (`128×128×128` / `128×128×256`) | `122.0 / 137.0 TFLOPS` | `0.69 / 1.22` | `56%` | FP16 精确 |
| FP16 2-Pass (`128×128×128`) | `96.8 TFLOPS` | `0.87` | `78.2%` | 高精度 `PV`（`MERE ~2e-6`） |
| FP16 3-Pass 拆 FP32 `hi+lo` (`S_lo=1.0` / `S_lo=2048`, `128×128×128`) | **`77.2`** / `63.0 TFLOPS` | `1.09 / 1.33` | `89 / 76%` | `1.41×` 提速；`|x| ∈ [1e-2, 32768]` 用 `S_lo=1.0` 过 `1e-4` & `2^-13`，极小/极大值用 `S_lo=2048` 或回退 Native FP32 |

### Cube / DMA / 跨核核心规律
1. **FP32 `MMAD` 发射税、`L0B MTE1` 上限与 `HF32=OFF` L0 冲突**：
   - FP32 `MMAD` 吞吐 `1024 MAC/cyc` + 固定 **`~21 cyc`（`13 ns`）** 发射开销；大 Tile（`64×64×128` / `128×64×128`）发射税仅 `2–4%`。
   - FP32 3-Pass FP16 拆分必须将 `64 KB` L0A/L0B 切为 `4 × 16 KB` 槽复用 `A_hi` / `B_hi`，才能将 `MTE1` 压回 `1.0×` Native FP32；`L0B MTE1` 真机上限仅 **`128 B/cyc`（`~214 GB/s`）**，切半 `Br` 会翻倍 `L0B` 流量触发 `MTE1` 墙。
   - `SetHF32Mode(DISABLE)` 下手写 `TBuf + M_MTE1` 双缓冲在 `K >= 256` 会触发 `L0A/L0B read/write conflict`，改用 `TQue<A2/B2, 2>` 可彻底消除。
2. **`ND2NZ` 32B/64B 悬崖与尾行补零不对称**：
   - `copy_gm_to_cbuf_multi_nd2nz_b16`：非 32B 对齐 `srcDValue`（如 `D=72` FP16 = `144 B`）触发 **`7.5×–7.9×`** 悬崖（**注意：camodel 仿真完全测不出该悬崖**）；奇 32B 块数（`D=80` = `160 B`）仍仅 `~29 GB/s`（**`3.1×`** 悬崖）。需要 AIV 预处理/补齐时，直接由 AIV 写出 `FRACTAL_NZ` 再由 AIC 线性 `copy_gm_to_cbuf`（**`~93 GB/s`**）。
   - **尾行不补零陷阱**：`ND2NZ` 对有效行的尾列自动硬件补零，但 `nValue` 非 16 对齐时，**尾行保留旧 L1 毒值**（易触发 `0 × NaN = NaN`），须手动清零尾行。
3. **`Fixpipe` 256B 步长悬崖与 `dav-c220` 量化限制**：
   - `CFG_ROW_MAJOR` `dstStride` 为 `288 B / 320 B / 384 B` 时带宽崩塌 `3.7×–7.4×`（`0.25–0.66 TB/s`），而 `256 B / 512 B` 对齐或 `CFG_NZ` 可达 **`2.05–2.51 TB/s`**；过小的 `16 KB` Fixpipe 块同样带宽折半，优先保持 `>= 32 KB`。
   - `dav-c220-cube` 上 `L0C(float) → GM(half)` 仅支持纯转换 `QuantMode_t::F322F16`（需配 `SetFixpipeNz2ndFlag(1, 0, 0)` 否则静默空操作）；`QF322F16_PRE` 仅限 `dav-c310`，在 910B4 上会被静默截断为 `NoQuant`。
4. **`FIXP × MTE2` 争用与 20 核零屏障指令序分离**：
   - 并发重 `MTE2` 与 `FIX_L0C_TO_DST` 抢占 BIU/L2 会将 `FIXP` 拉长 **`2×–12×`**（并引发 `CUBE → MTE1` 反压）；多路（AIC `MTE2` + AIC `FIXP` + AIV `MTE3` + AIV `MTE2`）叠加更会同时拉垮两端。
   - **20 核真机修正**：显式 `set_flag/wait_flag(PIPE_FIX, PIPE_MTE2)` 虽在单核仿真消除碰撞，但真机 20 核会延后 `MTE2` 退化 `+1.9–2.3 µs`；同样，`D=256` `PV` 拆半 `M=64` 在真机 20 核因双倍 `L0B` MTE1 和减半 `P` 突发反而退化 `+11–17 µs`。正确做法是保持整块 `M=128` 并用**纯指令序错峰**把重 `MTE2` 移出 `FIXP` 排空窗口。
5. **`AIC ↔ AIV` 跨核同步与打点盲区**：
   - `CrossCoreSetFlag<0x2>`（1 AIC : 2 AIV）往返延迟 **`1.158 µs`**（AIV0 与 AIV1 须发同一 `flagId` 汇聚成 AIC 侧 1 次 `WaitFlag`）。
   - 环形流水在总 workspace `<= 32 MB` 时保持 **`RING=3`**（降到 `RING=2` 易引发 `WaitP+WaitS` 死锁级互等）；AIV 侧必须先发完当前步 `CrossCoreSetFlag` 再等下一步 `CrossCoreWaitFlag`；`CrossCoreWaitFlag` 会阻塞 `PIPE_S` 发射，切勿在当前步尚未发出 `MTE1/MMAD` 前提前等下一步。
   - `msprof op` 的 `aic_scalar_wait_id2_time` **仅统计 `flagId=2`**，用其他 flagId 时报 `0.0 us`；须用 `50 MHz` `get_sys_cnt()`（`20 ns/tick` + 64B 对齐 `dcci`）或纯 CPU `msprof op simulator`（链接 `-Wl,--enable-new-dtags` 并剔除 driver 路径指向 `$ASCEND_HOME_PATH/aarch64-linux/devlib/linux/aarch64`）交叉验证。

---

## 6. CANNJudge 平台与编译器特殊约束

- **Workspace 线性税（`~75 µs/MB`）**：平台对非零 `currentWorkspace[0]` 存在约 `~75 µs/MB` 的分配/清零耗时，优先设计 `wsTotal = 0`（或极小固定 workspace）的融合方案。
- **FP32 Cube `isNz=false` `C0=16` 对齐差异**：`dav-c220-cube` 底层 FP32 分形内维为 `C0=8`（`32 B`），部分高层 `ND`/`isNz=false` 路径要求 `C0=16` 步长对齐；开启前须用 FP64 参考核对 `ND2NZ` / `Fixpipe` 步长及 `SetHF32Mode(DISABLE)`。
- **`SyncAll` `671 ms` Watchdog 陷阱**：在 `AIV_ONLY`（缺少 `intercoreSync=1`）或参与核数不匹配时调用硬件 `SyncAll<true>()` 会挂死直至 `~671 ms` 硬件看门狗复位；单核 `SIM_CID` 仿真构建须桩掉 `SyncAll`。
