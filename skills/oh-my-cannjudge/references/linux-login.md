# Linux / SSH 终端登录指南

在实际执行下载与提交的 Linux 主机和同一系统账号下完成登录。新登录前应先确认登录方式（对话输入或终端隐藏输入）。默认直接调用登录接口，不请求图形验证码。

## 1. 在当前工作目录执行终端登录

保持当前工作目录不变，通过脚本绝对路径执行，并指定 `--alias` 与可选 `--note` 加入多账号池：

```bash
python3 -m pip install requests
bash <plugin_root>/login.sh --alias main --account 'your@email.com' --note '主账号'
bash <plugin_root>/login.sh --alias worker1 --account 'worker1@email.com' --note '备用账号1'
```

亦可直接调用 CLI：

```bash
python3 <plugin_root>/ohmycannjudge_cli.py login --alias main --account 'your@email.com'
```

说明：
- 省略 `--account` 时将在交互终端提示输入邮箱或手机号。
- 省略 `--alias` 时将依据昵称或账号前缀自动生成唯一别名。
- `login.sh` 不更改调用者的当前工作目录。

## 2. 可选图形 SVG 验证码

仅当用户显式指定或服务端明确要求验证码时添加 `--captcha --captcha-display file`：

1. 服务端返回的原始 SVG 保存于当前工作目录，命名为 `ohmycannjudge-captcha-<随机值>.svg`（权限 `0600`），不做格式转换。
2. 直接在工作区打开查看，或在远程 SSH 场景通过 SCP 下载至本地查看：
   ```bash
   scp 'user@server:/work/dir/ohmycannjudge-captcha-<随机值>.svg' ./ohmycannjudge-captcha.svg
   ```
3. 返回终端输入验证码并隐藏输入密码。

## 3. 会话持久化说明

登录成功后会话保存在 `~/.ohmycannjudge/sessions/<alias>.json`（权限 `0600`），多账号配置保存在 `~/.ohmycannjudge/config.json`。
