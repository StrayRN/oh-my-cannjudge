---
name: oh-my-cannjudge
description: >-
  Manage CANNJudge authentication, multi-account 183s cooldown routing (pinned,
  auto-rotate, or disabled), operator project download and multi-mode submission
  (`npu_kernel_dev`, multi-file templates such as `gitcode_template_noopapi`, and
  `registry`, with optional `--elf-gate` pre-submit check), per-testcase Top-K
  submission ranking, A/B attribution, source snapshots/restore, and team/full
  live leaderboard queries. Use when logging into CANNJudge, downloading or
  submitting operator projects, inspecting judge results or submission history,
  or tracking team or full rankings.
---

# oh-my-cannjudge 操作指南

本 Skill 为 `oh-my-cannjudge` 插件主指南，依托插件根目录下的 [ohmycannjudge_cli.py](../../ohmycannjudge_cli.py) 与 `omcj/`（`AccountManager`、`CANNJudgeClient`、`HistoryStore`、`profiling`），仅依赖 `requests`。

执行任何开发与提交任务前，须从平台读取当次题目描述与模板清单，以当次题目的函数签名、dtype、广播规则、精度要求、CANN 版本及只读文件为准，不得以其他题目规格替代当前题目。题目下载包中的数据可用于本地验证。

## 1. 账号认证与安全边界

凭据与状态文件统一存放于 `~/.ohmycannjudge/`（可通过 `--home PATH` 或环境变量 `OHMYCANNJUDGE_HOME` 覆盖）：
- `config.json`：全局调度模式、冷却配置、默认队伍名、各账号非敏感元信息及 `last_submit_at`。
- `sessions/<alias>.json`：仅保存用户 ID、登录时间与 Cookie（POSIX 权限 `0600`）；不保存密码或完整登录响应。

### 登录流程

需要新增或重新登录账号时，先向用户确认登录方式，待选择后再收集对应凭据：
1. **对话内提供账号密码**：用户提供邮箱/手机号和密码，通过运行时内存变量调用 `client.login(account, password)` 并执行 `manager.register_login(alias, client, account)`。
2. **本地 / SSH 终端隐藏输入**：由用户在交互终端执行 `bash <plugin_root>/login.sh --alias <别名>` 或 `python3 <plugin_root>/ohmycannjudge_cli.py login --alias <别名>`，详见 [linux-login.md](./references/linux-login.md)。

安全约束：
- 对话输入不隐藏，需提前告知用户；不得回显密码，不得将密码或 Cookie 写入源码、脚本、命令行参数、日志或交付产物。
- 仅向 `https://cannjudge.cn` 官方接口发送凭据；遇到 `HTTP 401` 时仅清理对应账号会话（不影响其他账号），遇到 `HTTP 403` 时保留会话并排查题目或小组权限。
- `--captcha` 为显式可选参数，仅在用户要求或服务端要求时启用；原始 SVG 保存于当前工作目录 `ohmycannjudge-captcha-<随机值>.svg`，不做格式转换。

## 2. 多账号调度与 183s 冷却管理

```bash
CLI="python3 <plugin_root>/ohmycannjudge_cli.py"

# 查看全部账号的策略状态、会话有效性与 183s 冷却倒计时
$CLI account list

# 策略 1：固定使用指定账号（PINNED）
$CLI account pin main

# 策略 2：自动轮换（AUTO，按已启用、CD=0 且最久未提交 LRU 顺序选择）
$CLI account unpin

# 策略 3：禁用指定账号（DISABLED，排除出自动轮换并拦截显式提交）
$CLI account disable main
$CLI account enable main

# 手动校准本地冷却计时、调整全局 CD、配置默认队伍名或登出账号
$CLI account cooldown main --set 120
$CLI account cooldown main --reset
$CLI account config --cooldown 183 --team "TeamName"
$CLI account note main "主账号"
$CLI logout --alias worker1      # 登出并移除账号（加 --all 清除全部）
```

规则说明：
- 同一账号连续提交的默认冷却时间为 **183 秒**，提交受理后立即写入 `last_submit_at`。
- 当候选账号全部处于冷却中时，`submit` 默认立即返回非零状态，并列出最快就绪账号与剩余秒数；显式指定 `--wait-cd` 时自动等待至冷却结束再提交。
- 任意业务子命令支持通过 `-a / --account <别名>`（或环境变量 `OHMYCANNJUDGE_ACCOUNT`）单次覆盖目标账号；已被 `disable` 的账号仍会被拦截，需先执行 `account enable`。

## 3. 题目获取、预检与工程提交

```bash
# 查询题目规格与下载工程模板（公开题目支持免登录访问）
$CLI info --problem-url "https://cannjudge.cn/hc_cann_codelabs/cann/add"
$CLI download --problem-url "https://cannjudge.cn/hc_cann_codelabs/cann/add" --output ./add-work

# 提交前预检：核对可编辑文件、只读模板、题目绑定、目标账号与冷却状态（可选 --elf-gate）
$CLI submit --problem-url URL --project-dir ./add-work/project --dry-run
$CLI submit --problem-url URL --project-dir ./add-work/project --dry-run --elf-gate

# 提交代码（建议附 --note 标记版本策略；默认 --max-wait 420s）
$CLI submit --problem-url URL --project-dir ./add-work/project --note "tile64"
$CLI submit --problem-url URL --project-dir ./add-work/project --wait-cd --elf-gate --note "tile128"
$CLI query --submission-id ID              # 查询结果并自动从榜单补录缺失分数（--no-rank 可关闭）
```

| 工程类型 | 目录与入口形式 | 提交载荷 |
|---|---|---|
| `npu_kernel_dev` | 根目录 `kernel.asc`，定义 `run_kernel(...)` | `files: [{path, content}]` |
| 多文件模板（如 `gitcode_template_noopapi`） | `code/op_host/`、`code/op_kernel/` 等模板声明的 `editable: true` 相对路径 | `files: [{path, content}]` |
| 传统算子工程（`registry`） | `code/op_host`、`code/op_kernel`（单文件四件套） | `tiling_h`、`tiling_key_h`、`host_cpp`、`kernel_cpp` |

约束与行为：
- 默认 `--project-type auto` 依据平台 `problem.code_template` 与在线 `/template` 自动分流（显式指定可用 `--project-type {auto|npu_kernel_dev|template|registry}`）；核函数工程细节参见 [kernel-project.md](./references/kernel-project.md)。
- **单文件 500 KB / 总载荷 1 MiB 与源码卫生门禁**：`prepare_submission` / `--dry-run` / `submit` 自动校验：① 单文件 UTF-8 字节数（`> 420 KB` 告警、`> 500 KB` 拦截）；② 实际 HTTP JSON 传输总载荷（含中文 `\uXXXX` 与转义膨胀，`> 900 KB` 告警、`> 1024 KB` 拦截）；③ 自动剥离 C/C++ 注释后，拦截仿真桩残留 `SIM_CID`，并对高对齐属性 `__attribute__((aligned(>=64)))` / `alignas(>=64)` 及 `getenv()` 发出告警（实际 `.text` 对齐硬拦截由 `--elf-gate` 负责）。
- **项目内源码快照与恢复**：提交时默认在 `<project_dir>/.ohmycannjudge/snapshots/<submission_id>/` 按原始相对路径（如 `op_kernel/xxx.cpp`）保存可编辑源码副本，并自动生成 `.ohmycannjudge/.gitignore`（可用 `--no-snapshot` 关闭）；可通过 `history restore` 一键恢复（默认仅允许从 `Pass` 快照恢复）。
- **提交前可选 ELF 检查**：指定 `--elf-gate [OBJ_OR_DIR]` 时默认扫描目录下全部非临时 `ascend910b` `.o` 并对比源码最新 `mtime`；命中 `FAIL` 或过期产物 `STALE` 默认拦截以避免消耗 183s 冷却时间（`--force-elf` 可覆盖）。
- **榜单前后快照、结果等待与 429 冷却校准**：`submit` 默认 `--max-wait 420`（超时未终态时输出 `query` / `history sync` 续查命令）；只要未加 `--no-rank`，无论是否 `--no-wait`，提交时都会拉取 Top-10 榜单快照（`rank_before`），出结果时（`submit` 等待、`query` 或 `history sync`）均自动补存 `rank_after`，供 `history ab` 做隐藏点与对手掉分归因。平台成功终态为 `Pass`（兼容 `Accepted`），评测结束后自动写入台账并标出个人最佳（PB）突破。
- 写操作提交不自动重试；若遇 `HTTP 429`（外部已提交导致服务端冷却），CLI 自动优先按响应中的 `data.retry_after_seconds`（缺失时回退完整 CD）校准该账号本地冷却并提示其他就绪账号；若发生网络超时或响应缺失 `submissionId`，应先核查已有提交记录确认是否已受理。

## 4. 提交历史排序与逐测试点 Top-K 分析

```bash
# 按总分、总耗时、时间或指定单个测试点耗时排序本地提交记录
$CLI history list --problem-url URL --sort score
$CLI history list --problem-url URL --sort case:4

# 输出各可见测试点 Top-K 最优提交、各提交最优覆盖分布与理论融合下限（Virtual Oracle）
$CLI history best --problem-url URL --top 3 --with-rank

# 单变量 A/B 归因：拆解 Δ公开分 / Δ反推隐藏分、对手同提交掉分（隐藏 TBest 突破信号）与源码改动规模
$CLI history ab SUB_ID_A SUB_ID_B --problem-url URL

# 导入此前外部提交的 submissionId 到本地台账（保留服务端 create_time，自动落盘可编辑源码快照）
$CLI history import --problem-url URL --submission-id ID --note "baseline_v1"
$CLI history import --problem-url URL --submission-id ID --project-dir ./add-work/project --note "online_best"

# 查看已有本地台账的题目，或给指定提交补充备注标签
$CLI history problems
$CLI history note --submission-id ID --note "tile64_vec"

# 查看项目内源码快照、对比两次提交差异、恢复指定快照或批量同步状态与分数
$CLI history show --submission-id ID
$CLI history diff SUB_ID_A SUB_ID_B
$CLI history restore SUB_ID --project-dir ./add-work/project          # 默认仅允许 Pass 快照（--force 可覆盖）
$CLI history sync --problem-url URL                                   # 批量刷新 Pending/Running 与缺分 Pass 记录
```

## 5. 全量实时排行榜与按队伍定位

```bash
# 按队伍名称跨页定位（精确匹配优先；加 --exact-team 仅精确匹配），--cases 同时输出公开分与反推隐藏分拆解
$CLI rank --problem-url URL --team "TeamName" --cases
$CLI rank --problem-url URL --team "TeamName" --exact-team --cases

# 拉取全量榜单，高亮己方全部账号及默认队伍，并可选导出 CSV/JSON
$CLI rank --problem-url URL --all --me --cases
$CLI rank --problem-url URL --all --export ./ranking.csv
```

## 6. 昇腾 910B4 独立剖析与微基准子 Skill

以下 6 个昇腾 910B4 子 Skill 位于 `skills/` 同级子目录，均按需独立触发、各自附带独立纯标准库解析脚本，常规下载、提交与查榜不强制执行：

| Skill | 适用场景 | 独立脚本 |
|---|---|---|
| [elf-inspect](../elf-inspect/SKILL.md) | 编译产物 `.o` 静态检查（同时支持 `submit --elf-gate`）与运行期 `ACL ERR 507015` `plog` 符号反查 | `elf_gate.py` / `parse_aicore_error.py` |
| [msprof-basic](../msprof-basic/SKILL.md) | 真机 `msprof` 壁钟耗时与 PMU `op_summary_*.csv` 解析 | `msprof-basic/scripts/parse_msprof.py` |
| [msprof-op-simulator](../msprof-op-simulator/SKILL.md) | CPU 0.6 ns 单核流水线仿真与 HTML SVG 甘特图生成 | `msprof-op-simulator/scripts/trace_to_gantt.py` |
| [msprof-op-device](../msprof-op-device/SKILL.md) | 真机 `msprof op` Roofline、L2 命中率与 GM 搬运放大分析 | `msprof-op-device/scripts/parse_msprof_op.py` |
| [get-sys-cnt](../get-sys-cnt/SKILL.md) | 真机 50 MHz 多核软打点与核间尾延迟分布解析 | `get-sys-cnt/scripts/parse_sys_cnt.py` |
| [ascend910b4-microprobe](../ascend910b4-microprobe/SKILL.md) | 独立 `bisheng` 真机微基准实验流程与 910B4 硬件实测常量图谱 | —（独立实验与图谱参考） |

完整命令行选项与安装说明参见 [README.md](../../README.md)。
