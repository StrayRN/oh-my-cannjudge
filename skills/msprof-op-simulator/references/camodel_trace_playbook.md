# Ascend 910B4 0.6 ns 仿真采集与流水线分析参考手册

## 1. 单核 `BlockDim=1` + `SIM_CID` 隔离改造

为避免全片多核仿真过慢及日志体积过大，应在独立临时副本目录（如 `/tmp/sim_lab`）中进行单核切片改造，不直接修改生产源码：

1. **调整测试程序 CMake `rpath`**（确保 `LD_LIBRARY_PATH` 可优先加载隔离安装的 `opp`）：
   将 `"-Wl,-rpath,${ASCEND_PATH}/lib64"` 替换为 `"-Wl,--enable-new-dtags"`。
2. **Host 侧 Tiling 注入逻辑核号并限定单核**：
   在目标 `TILING_KEY` 分支中读取环境变量 `SIM_CID` 写入 Tiling 保留字段，并将网格设为 1：
   ```cpp
   tiling->reserved = std::getenv("SIM_CID") ? std::atoi(std::getenv("SIM_CID")) : 0;
   context->SetBlockDim(1U);
   ```
3. **Kernel 侧替换为注入的逻辑核号**：
   将 `get_block_idx()` 替换为读取上述 `tiling->reserved`（若包含全片多核 `SyncAll`，在单核仿真副本中桩化）。
4. **编译并安装至隔离 `opp` 目录**：
   ```bash
   ASC=${ASCEND_HOME_PATH:-/usr/local/Ascend/ascend-toolkit/latest}
   source "$ASC/set_env.sh"
   cd "$ROOT/code" && rm -rf build && bash build.sh -j4
   PKG=$(ls build/custom_opp_*.run | head -n 1)
   rm -rf "$ROOT/opp" && mkdir -p "$ROOT/opp"
   bash "$PKG" --install-path="$ROOT/opp"
   OPP_DIR=$(find "$ROOT/opp" -maxdepth 3 -name "*_custom" -type d | head -n 1)
   ```

## 2. 并行采集多逻辑核 `msprof op simulator`

在 CPU 端按逻辑核 `SIM_CID` 并行启动单核仿真（均绑定 `--core-id=0`，时间分辨率约 `0.6 ns`）：

```bash
run_sim() {
  local CID=$1
  rm -rf "$ROOT/sim_c$CID"
  ASCEND_HOME_PATH="$ASC" \
  ASCEND_CUSTOM_OPP_PATH="$OPP_DIR" \
  LD_LIBRARY_PATH="$OPP_DIR/op_api/lib:$ASC/lib64:$ASC/lib64/plugin/opskernel:$ASC/lib64/plugin/nnengine:$ASC/opp/built-in/op_impl/ai_core/tbe/op_tiling/lib/linux/aarch64:$ASC/aarch64-linux/devlib/linux/aarch64" \
  SIM_CID="$CID" msprof op simulator --soc-version=Ascend910B4 --core-id=0 \
    --output="$ROOT/sim_c$CID" \
    "$BENCH" <bench_args> > "$ROOT/sim_c$CID.log" 2>&1
}

for CID in 0 1 2 3; do run_sim "$CID" & done
wait
```

主输出文件路径：`$ROOT/sim_c<CID>/OPPROF_*/simulator/trace.json`。

## 3. 16 轨硬件管线与一键解析

原始 `trace.json` 为标准 Chrome Trace 格式（`ph == "X"` 表示单条硬件指令），解析时按以下规范轨道归类（AIC 7 轨 + AIV0 5 轨 + AIV1 4 轨）：
- `core0.cubecore0`：`SCALAR`、`FLOWCTRL`、`MTE2`、`MTE1`、`CUBE`、`FIXP`、`CACHEMISS`
- `core0.veccore0` / `core0.veccore1`：`SCALAR`、`FLOWCTRL`、`MTE2`、`VECTOR`、`MTE3`、`CACHEMISS`

直接使用内置解析脚本 [trace_to_gantt.py](../scripts/trace_to_gantt.py) 完成归零、墙钟并集计算、碎片标量合并与可视化导出：

```bash
python3 ../scripts/trace_to_gantt.py "$ROOT"/sim_c* --out "$ROOT/vis_out" --perfetto
```

输出内容包括：
- `<stem>_report.json`：各管线严格墙钟并集时长（`union_us`）、原始 FIFO 累加对比、气泡时长与告警列表。
- `<stem>.html` 与 `index.html`：支持 `1×–60×` 缩放与悬停查看 opcode / cycles / bytes / detail 的自包含 SVG 甘特图。
- `<stem>_perfetto.json`（可选）：可直接拖入 `ui.perfetto.dev` 或 `chrome://tracing` 查看。

## 4. 关键流水线审计维度

1. **墙钟并集与气泡**：统一以区间合并后的 `union_dur` 评估有效工作管线（`MTE2`/`MTE1`/`CUBE`/`FIXP`/`VECTOR`/`MTE3`）占比，避免将异步重叠指令的原始 `dur` 直接相加导致虚高。
2. **入口 Prologue**：统计首条 `MTE2` 启动前的所有 `SCALAR` 指令，定位参数加载、包装初始化与循环前缀开销。
3. **GM 栈溢出与 UB 标量访存**：识别 `SCALAR` 中基于 `SP`/`X30` 的密集 `ST_*`/`LD_*`，重点关注高频栈写入在真机上的放大惩罚。
4. **通路碰撞拉伸**：对比 `FIXP` / `MTE3` 在独立执行与同 `MTE2` 重叠执行时的平均时长差异，排查访存通路争用。
5. **同步停顿**：统计 `FLOWCTRL` 中的 `WAIT_FLAG_DEV` 与 `WAIT_FLAG` 阻塞时长，检查流水线双缓冲衔接是否充分。

## 5. `camodel` 仿真器的已知局限性

- **不含多核 HBM / L2 争抢**：单核仿真仅反映单核内部微架构行为，无法复现满片多核并发时的 HBM 带宽饱和或 L2 缓存争用。
- **低估密集栈溢出与部分非对齐访存惩罚**：部分访存对齐异常或大量 GM 栈写在仿真器中的耗时偏乐观，最终性能结论须以真机 `msprof --ai-core=off` 为准。
- **需覆盖不同负载逻辑核**：负载不均时应同时仿真首核与重负载/尾核（如不同 `SIM_CID`），避免仅观察轻载核产生误判。
