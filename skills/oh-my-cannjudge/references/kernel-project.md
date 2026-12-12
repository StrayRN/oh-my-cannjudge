# npu_kernel_dev 核函数工程规范

本说明基于 CANNJudge 平台核函数模板接口验证整理。具体文件清单、函数签名与 dtype 编码每次均须以在线 `/template` 响应为准。

## 1. 工程识别与结构

- `GET /api/problems/{id}`：`code_template == "npu_kernel_dev"`。
- `GET /api/problems/{id}/template?userId=...`：返回 `data.files`，每项包含 `path`、`content`、`editable`。
- `GET /api/problems/{id}/package?userId=...`：完整工程 ZIP，保留本地构建配置与测试脚本。

典型工程根目录结构（以 Add 示例为例）：

```text
CMakeLists.txt         只读构建配置
kernel.asc             可编辑核函数与 run_kernel 入口
main.asc               只读本地调用程序
data_utils.h           只读 I/O 辅助头文件
run.sh                 只读本地运行脚本
scripts/               只读数据生成与校验脚本
```

编写约束：
- `kernel.asc` 由平台主程序直接包含，不新增 `main()`、include guard 或 `#pragma once`。
- `TensorInfo` / `TensorGroupInfo` 由评测框架预定义；接口签名与参数数量以当次题目模板为准（示例 Add 签名如下）：

```cpp
extern "C" void run_kernel(
    GM_ADDR x1, const TensorGroupInfo& info_x1,
    GM_ADDR x2, const TensorGroupInfo& info_x2,
    GM_ADDR y, const TensorGroupInfo& info_y,
    int64_t availableCoreNum, aclrtStream stream);
```

- dtype 枚举值以当次模板定义为准（例如 `0=float32`、`1=float16`、`5=int32`），不套用 `ge::DataType` 枚举值。
- Host 侧依据 shape、dtype 与 `availableCoreNum` 完成切分，并在传入 `stream` 上启动真实 NPU 核函数，不得在 CPU 侧代算。

## 2. 提交文件校验规则

提交载荷为 JSON 对象，通过 `files` 数组提交所有允许的 UTF-8 文本源码：

```json
{
  "problemId": "题目ID",
  "userId": "当前会话用户ID",
  "files": [
    {"path": "kernel.asc", "content": "源码内容"},
    {"path": "helper_tiling.h", "content": "辅助头文件内容"}
  ]
}
```

采集与拦截规则：
- 自动包含当次在线模板的所有 `editable` 文件，以及根目录新增的合法 `.asc` / `.h` 辅助头文件。
- 文件名长度须为 1–128 字符，以字母、数字或下划线开头，其余字符仅允许字母、数字、下划线、连字符和点。
- 禁止提交 `judge.asc`、`main.asc`、`data_utils.h`；排除构建目录、测试数据、日志、二进制与本地快照目录（`.ohmycannjudge/`）。
- 若检测到只读模板文件被修改或 `.cannjudge-project.json` 中的 `problem_id` 与目标题目不一致，CLI 将直接中止提交而非静默忽略。
- 核函数工程不构造传统 `op_host`/`op_kernel` 目录，也不写入传统四字段载荷。

## 3. SDK 调用示例

```python
from ohmycannjudge_cli import AccountManager, HistoryStore

manager = AccountManager()
history = HistoryStore()
chosen = manager.select_for_submit()
client = manager.get_client(chosen.alias)

problem = client.resolve_problem("https://cannjudge.cn/hc_cann_codelabs/cann/add")
directory = client.download_package(problem["_id"], "./fresh-output", include_metadata=True)
# 完成 directory 中可编辑源码后执行：
payload = client.prepare_submission(problem["_id"], directory)
submission_id = client.submit_payload(payload)
manager.record_submit(chosen.alias, submission_id, problem["_id"])
history.record_submission(
    problem_id=problem["_id"],
    submission_id=submission_id,
    account_alias=chosen.alias,
    user_id=chosen.user_id,
    project_dir=directory,
    payload=payload,
)
result = client.wait_for_result(submission_id)
history.update_from_result(problem["_id"], submission_id, result)
client.save_session()
```

仅在平台返回 `Pass`（或兼容状态 `Accepted`）且全部可见测试点通过时确认通过。本地 `main.asc` 通常仅覆盖部分样例，平台公开测试点通过情况与边界验证范围应分别说明。
