---
name: elf-inspect
description: >-
  How to statically inspect compiled Ascend C `.o` ELF objects using
  `llvm-readelf`, `llvm-nm`, and `llvm-objdump` (pure CPU, no NPU needed),
  audit sections/symbols/relocations via `scripts/elf_gate.py`, and diagnose
  runtime `ACL ERR 507015` / `AICORE ERROR` plog dumps by mapping `current_pc -
  pc_start` back to ELF symbols via `scripts/parse_aicore_error.py`. Use when
  auditing compiled `.o` artifacts before benchmarking/submission or triaging
  on-device AICORE execution faults.
---

# `llvm-readelf` / `llvm-nm` / `llvm-objdump` 工具指南

本 Skill 负责 `.o` 静态 ELF 分析，覆盖编译产物 `.o` 文件的纯 CPU 静态读取命令、输出解析与关键指标提取。

- 完整命令速查与常见汇编模式对照表：[elf_audit_playbook.md](./references/elf_audit_playbook.md)
- 一键静态检查脚本：[elf_gate.py](./scripts/elf_gate.py)
- 运行期 `ACL ERR 507015` / `AICORE ERROR` `plog` 自动取证与符号反查脚本：[parse_aicore_error.py](./scripts/parse_aicore_error.py)

## 1. 命令与参数

纯 CPU 运行，无需 NPU；算子编译完生成 `.o` 后执行：

```bash
OBJ=$(find build/ -name '*.o' -path '*ascend910b*' ! -name '*_tmp_*' | head -n 1)

# 1. 查看所有段（Section）大小与对齐 Al（重点看 .text 和 .rodata）
llvm-readelf -SW "$OBJ"

# 2. 查看所有函数符号的地址与字节体积（或用 llvm-nm 按大小排序）
llvm-readelf -sW "$OBJ"
llvm-nm --size-sort "$OBJ" | tail -n 30

# 3. 查看重定位表（查核函数引用了哪些隐藏全局符号或 .rodata 表）
llvm-readelf -rW "$OBJ"

# 4. 反汇编指定函数符号（看入口 prologue 与热循环指令）
llvm-objdump -d --disassemble=<SYMBOL_NAME> "$OBJ" | head -n 60
```

## 2. 原始输出

全部为标准终端纯文本表：
- **`-SW` 段表**：每段名称（`.text`、`.rodata`、`.data`、`.ascend.stack.size.record` 等）、十六进制字节大小 `Size`、对齐字节数 `Al`。
- **`-sW` / `llvm-nm` 符号表**：每个 `FUNC` 符号的段内起始偏移 `Value`、字节大小 `Size`、绑定类型（`GLOBAL`/`WEAK`/`LOCAL`）和符号名（含各 Tiling Key 入口与 `noinline` 子函数）。
- **`-rW` 重定位表**：指令偏移 → 引用的全局符号名（如 `g_sysWorkspaceReserved`、`g_opSystemRunCfg`、`g_vecTPipePtr`、`.rodata` / `switch.table`）。
- **`objdump -d` 反汇编**：逐条机器指令文本。

## 3. 一键解析命令

```bash
# 1. 编译产物静态 ELF 检查（直接传 .o 文件或 build/ 目录均可，输出每符号 2K_span 与最小安全 icache_preload 页数）
python3 ./scripts/elf_gate.py "$OBJ" --disasm --json-out elf_audit.json
python3 ./scripts/elf_gate.py ./build --strict
# 亦可在提交时自动调用：
python3 <plugin_root>/ohmycannjudge_cli.py submit --problem-url URL --project-dir ./project --elf-gate

# 2. 真机运行期 ACL ERR 507015 / AICORE ERROR 取证（默认扫描最新 ~/ascend/log/debug/plog/plog-*.log）
python3 ./scripts/parse_aicore_error.py --obj "$OBJ"
python3 ./scripts/parse_aicore_error.py ~/ascend/log/debug/plog/plog-1234_*.log --obj ./build/ --json-out aicore_err.json
```
