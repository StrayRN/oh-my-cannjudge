# Ascend 910B4 `.o` ELF 静态分析参考手册

## 1. 定位 `.o` 与基础段/符号审计

在编译机完成算子构建后执行（纯 CPU 运行，无需 NPU）：

```bash
export ASCEND_HOME_PATH=${ASCEND_HOME_PATH:-/usr/local/Ascend/ascend-toolkit/latest}
set +u; source "${ASCEND_HOME_PATH}/set_env.sh"; set -u

# 1) 定位最新编译生成的 .o 与元数据 JSON
OBJ=$(find build/ -name '*.o' -path '*ascend910b*' ! -name '*_tmp_*' | head -n 1)
ls -lh "$OBJ"
find build/ -name '*.json' -exec grep -Hn 'opParaSize\|blockDim\|taskType' {} + | head -n 25

# 2) 检查 .text 与 .rodata 段大小及对齐（使用 -SW 防止宽表截断；.text Al 应为 4）
llvm-readelf -SW "$OBJ" | grep -E 'Name|\.text|\.rodata'

# 3) 按体积排序查看 FUNC 符号并排查 ClearWorkspace
llvm-readelf -sW "$OBJ" | grep -E 'ClearWorkspace|FUNC' | head -n 40
llvm-nm --size-sort "$OBJ" | tail -n 30

# 4) 检查重定位表（定位隐藏全局符号与 .rodata 引用）
llvm-readelf -rW "$OBJ"
```

## 2. 反汇编与关键指令统计

当目标工具链支持 `llvm-objdump -d` 反汇编时，可针对目标 Tiling Key 符号检查入口 Prologue 与热循环指令分布：

```bash
# 查看目标 TILING_KEY 入口前 55 条指令
for KSYM in $(llvm-nm "$OBJ" | awk '/ T .*_<KEY>($|_mix_)/ {print $3}'); do
  echo "=== PROLOGUE: $KSYM ==="
  llvm-objdump -d --disassemble="$KSYM" "$OBJ" | head -n 55
done

# 统计单个符号内的栈溢出写、DCCI、MOVEMASK 及跨核同步指令数
KSYM="<target_symbol>"
llvm-objdump -d --disassemble="$KSYM" "$OBJ" | awk '
  /ST_XD_XN_IMM|st\.b64.*\[sp/ { st++ }
  /DCCI|dcci/                  { dcci++ }
  /MOVEMASK|set_vector_mask/   { mask++ }
  /set_ffts_base_addr/         { ffts++ }
  /icache_preload/             { icp++ }
  /WAIT_FLAG/                  { wf++ }
  END { printf "ST_SPILL=%d DCCI=%d MOVEMASK=%d FFTS=%d ICACHE_PRE=%d WAIT_FLAG=%d\n", st, dcci, mask, ffts, icp, wf }
'
```

*(部分 CANN 版本对 `elf64-hiipu` 目标反汇编可能返回 `<not available>`；此时段表、符号表与重定位表仍完全可用，动态指令计数可改用 `msprof-op-simulator` 获取。)*

### 常见异常模式对照表

| `.o` 中的静态特征 | 现象与成因 | 典型影响 | 排查与修复方向 |
|---|---|---|---|
| `get_block_idx()` 之前的 `ST_XD_XN_IMM` | 入口调用 `SetSysWorkspaceForce` 写入 `g_sysWorkspaceReserved` | 额外标量入口开销（数百 cycles/核） | 检查算子是否真正依赖 `GetSysWorkSpacePtr`，避免无谓系统工作区初始化 |
| `AIV_ONLY` 核出现 `set_ffts_base_addr` / `icache_preload` | 多 Key 混编触发混合核初始化代码进入纯 Vector 分支 | 入口额外延迟（约 `0.10–0.25 µs`） | 仅在混合核分支（`__MIX_CORE_MACRO__`）保留相关初始化 |
| 循环内频繁出现基于 `SP` 的 `ST_XD_XN_IMM` | 寄存器溢出（过多函数参数、`noinline` 逐块调用或局部数组） | 每次溢出写约数十 cycles | 精简参数、将循环合入单次调用、消除局部栈数组 |
| 热循环中出现 `FLOWCTRL DCCI` | 运行时动态索引局部 `constexpr` 常量表落入 `.rodata` | 单次可引入约 `0.26 µs` 停顿 | 改为编译期模板参数或直接标量表达式 |
| `.text` 对齐 `Al >= 64`（如 `Al=128`） | 源码中显式附加 `__attribute__((aligned(...)))` | 浪费代码空间，部分环境下可能诱发混合核执行异常 | 移除内核函数上的对齐属性，恢复默认 `Al=4` |
| 存在多余的 `ClearWorkspace` 符号 | 框架为未读取即覆写的 Workspace 生成额外清零任务 | 额外核发射与同步开销 | 确认 Workspace 在读取前已完全覆写后，评估是否需要禁用自动清零 |
| 单个 `FUNC` 体积 `>= 14 KB` 或代码段跨度过大 | 逼近 Ascend 910B4 的 `16 KB` L1I 指令缓存上限 | 显著增加 `ICache Miss` | 精简循环展开规模、拆分冷热分支、缩短跨函数跳转跨度 |

## 3. 独立核函数与 `aclnn` 包装开销对比法

当完整 `aclnn` 算子耗时明显高于等价独立核函数时：
1. 在相同输入与小网格配置下，分别对独立核函数和完整 `aclnn` 算子采集 `msprof --aic-metrics=PipeUtilization`。
2. 计算每核标量周期 `scalar_cyc_per_core = aiv_total_cycles * aiv_scalar_ratio / BlockDim`。
3. 若向量与搬运周期接近而标量周期高出数百至上千 cycles，优先核对 `.o` 符号入口前几十条指令、重定位表中的 `g_sysWorkspaceReserved` / `g_opSystemRunCfg` 引用，以及 CANN 自动生成的包装代码路径。

## 4. 构建与产物核验注意事项

- **确保干净构建**：重新编译后应核对 `.o` 修改时间戳与构建日志，避免旧构建目录或旧安装 `opp/` 中的残留产物掩盖真实编译结果。
- **关注单文件源码体积**：提交前确认可编辑源码文件大小在平台限制范围内。
