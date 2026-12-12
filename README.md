# oh-my-cannjudge

面向 CANNJudge 算子评测与昇腾 Ascend 910B4 性能分析的统一插件（Plugin），整合命令行工具（CLI）、Python SDK 与 7 个按需触发的 Skill（1 个主 Skill + 6 个昇腾 910B4 剖析与微基准子 Skill）。

## 包含的 Skill

插件采用能力互通、流程解耦的组织方式，各 Skill 独立声明触发条件，平时仅按需加载对应模块：

| Skill | 职责范围 |
|---|---|
| `oh-my-cannjudge`（主 Skill：`skills/oh-my-cannjudge/SKILL.md`） | CANNJudge 账号认证、多账号调度（固定/自动轮换/禁用）、183s 提交冷却计时、双工程下载与提交、项目内源码快照与恢复、逐测试点 Top-K 最优分析与按队伍/全量排行榜 |
| `elf-inspect` | 纯 CPU 静态检查 Ascend C `.o` ELF 产物（`.text` 对齐、L1I 体积、`ClearWorkspace`、重定位）与运行期 `ACL ERR 507015` `plog` 偏移反查符号 |
| `msprof-basic` | 真机 `msprof` 采集与 `op_summary_*.csv` 解析（`--ai-core=off` 真实耗时、PMU 管线利用率、Bank 冲突与 ABBA 切片） |
| `msprof-op-simulator` | CPU 端 0.6 ns 周期级仿真（`BlockDim=1 + SIM_CID`）与 `trace.json` 解析（严格墙钟并集、交互式 HTML SVG 甘特图、Perfetto JSON） |
| `msprof-op-device` | 真机 `msprof op` 单算子深度采集与 `OPPROF_*` 解析（Roofline、L2 命中率、GM 搬运放大倍数） |
| `get-sys-cnt` | 真机 50 MHz `get_sys_cnt()` 多核软打点插桩与时间分布解析（`Span`、`MeanCoreDur`、`TailGap`、慢核排名与多核条形图） |
| `ascend910b4-microprobe` | 独立 `bisheng` 真机微基准实验流程（`RO-192` 冷 L2、`ABBA` 对称 A/B）与 Ascend 910B4 硬件实测常量图谱 |

## 目录结构与安装

```text
oh-my-cannjudge/
├── plugin.json               # Plugin 元数据
├── LICENSE                   # MIT 开源许可
├── ohmycannjudge_cli.py      # 统一 CLI 入口与 SDK 重导出
├── login.sh                  # Linux / SSH 终端隐藏密码登录脚本
├── omcj/                     # 核心模块（多账号/183s CD/客户端/历史/ELF 门禁）
├── skills/
│   ├── oh-my-cannjudge/      # 插件主 Skill（SKILL.md + references/）
│   ├── elf-inspect/          # .o 静态 ELF 分析 Skill
│   ├── msprof-basic/         # 真机 msprof 测速与 PMU Skill
│   ├── msprof-op-simulator/  # 0.6 ns 指令级仿真 Skill
│   ├── msprof-op-device/     # 真机 msprof op 深度剖析 Skill
│   ├── get-sys-cnt/          # 50 MHz 多核软打点 Skill
│   └── ascend910b4-microprobe/# 真机微基准实验与 910B4 硬件常量图谱 Skill
└── tests/                    # 离线单元测试套件
```

### 安装方式

```bash
git clone https://github.com/StrayRN/oh-my-cannjudge.git
```

* **作为工作区 Plugin 安装（推荐）**：
  ```bash
  mkdir -p /path/to/repo/.agents/plugins
  cp -R oh-my-cannjudge /path/to/repo/.agents/plugins/oh-my-cannjudge
  ```
* **作为用户全局 Plugin 安装**：
  ```bash
  mkdir -p ~/.gemini/config/plugins
  cp -R oh-my-cannjudge ~/.gemini/config/plugins/oh-my-cannjudge
  ```
* **仅提取单个子 Skill**：`skills/` 下 6 个昇腾 910B4 子目录均自包含，可直接复制至目标仓库的 `.agents/skills/`。

### Python 依赖

```bash
python3 -m pip install requests
```

## 常用命令参考

### 1. 多账号管理与 183s 冷却调度

```bash
python3 ohmycannjudge_cli.py login --alias main --account "main@example.com" --note "主账号"
python3 ohmycannjudge_cli.py login --alias worker1 --account "worker1@example.com" --note "备用账号1"
python3 ohmycannjudge_cli.py account list
python3 ohmycannjudge_cli.py account pin worker1
python3 ohmycannjudge_cli.py account unpin
python3 ohmycannjudge_cli.py account disable main
python3 ohmycannjudge_cli.py account enable main
python3 ohmycannjudge_cli.py account config --cooldown 183 --team "TeamName"
```

### 2. 题目下载、预检与代码提交

```bash
python3 ohmycannjudge_cli.py info --problem-url "https://cannjudge.cn/group/contest/problem"
python3 ohmycannjudge_cli.py download --problem-url URL --output ./work

# 提交前预检（含 420/500 KB 单文件、1 MiB JSON 传输总载荷、SIM_CID/aligned/alignas 源码卫生校验；可选 --elf-gate）
python3 ohmycannjudge_cli.py submit --problem-url URL --project-dir ./work/project --dry-run --elf-gate

# 提交代码（默认 --max-wait 420s；命中 ELF FAIL/STALE 时默认拦截，--force-elf 可覆盖）
python3 ohmycannjudge_cli.py submit --problem-url URL --project-dir ./work/project --elf-gate --note "tile64"
python3 ohmycannjudge_cli.py submit --problem-url URL --project-dir ./work/project --wait-cd --note "tile128"
python3 ohmycannjudge_cli.py query --submission-id ID
```

### 3. 提交历史排序、逐测试点 Top-K、快照恢复与状态同步

```bash
python3 ohmycannjudge_cli.py history best --problem-url URL --top 3 --with-rank
python3 ohmycannjudge_cli.py history ab SUB_ID_A SUB_ID_B --problem-url URL
python3 ohmycannjudge_cli.py history list --problem-url URL --sort case:4
python3 ohmycannjudge_cli.py history import --problem-url URL --submission-id ID --note "baseline_v1"
python3 ohmycannjudge_cli.py history show --submission-id ID
python3 ohmycannjudge_cli.py history diff SUB_ID_A SUB_ID_B
python3 ohmycannjudge_cli.py history restore SUB_ID --project-dir ./work/project
python3 ohmycannjudge_cli.py history sync --problem-url URL
```

### 4. 按队伍定位、公开/隐藏分反推与全量排行榜

```bash
python3 ohmycannjudge_cli.py rank --problem-url URL --team "TeamName" --cases
python3 ohmycannjudge_cli.py rank --problem-url URL --team "TeamName" --exact-team --json
python3 ohmycannjudge_cli.py rank --problem-url URL --all --me --cases --export ./rank.csv
```

### 5. 昇腾 910B4 独立剖析脚本

6 个剖析与取证脚本均为纯标准库实现，直接独立运行（`submit --elf-gate` 会直接复用 `elf_gate.py`）：

```bash
python3 skills/elf-inspect/scripts/elf_gate.py ./work/project/build --disasm --strict
python3 skills/elf-inspect/scripts/parse_aicore_error.py --obj ./work/project/build
python3 skills/msprof-basic/scripts/parse_msprof.py --off prof_off --pipe prof_pipe --cflt prof_cflt --prefix k_ --baseline k_base
python3 skills/msprof-op-simulator/scripts/trace_to_gantt.py ./sim_c0 ./sim_c1 --out ./vis_out --perfetto
python3 skills/msprof-op-device/scripts/parse_msprof_op.py ./op_prof --theo-bytes 16777216
python3 skills/get-sys-cnt/scripts/parse_sys_cnt.py ./trace.csv --html cores_gantt.html
```

## 本地数据存储约定

* `~/.ohmycannjudge/`（可通过 `--home` 或环境变量 `OHMYCANNJUDGE_HOME` 指定）：
  * `config.json`：全局调度模式、冷却时长、默认队伍、账号非敏感元信息与最近提交时间（权限 `0600`）。
  * `sessions/<alias>.json`：仅保存 `user_id`、登录时间与 Cookie（POSIX 权限 `0600`）。
  * `history/<problem_id>.json`：按题目保存提交台账索引与各测试点结果。
  * `snapshots/<problem_id>/<submission_id>/`：`history import` 未指定 `--project-dir` 时保存的线上源码快照（权限 `0700`）。
* `<project_dir>/.ohmycannjudge/`（自动生成 `.gitignore` 避免纳入 Git 跟踪）：
  * `snapshots/<submission_id>/`：提交时自动保存的可编辑源码快照。

## 验证测试

```bash
uv run --with pytest --with requests python3 -m pytest tests -v
```

## 声明与许可

* 本项目为第三方开源社区工具，与 CANNJudge 官方无隶属关系；所有评测与榜单请求均对接 `cannjudge.cn` 平台接口，仓库内不包含任何赛题数据、私有评测用例或账号凭据。
* 使用本工具时请遵守对应赛事规则与平台频率限制（内置默认 `183s` 单账号冷却保护）。
* 本项目基于 [MIT License](LICENSE) 开源。
