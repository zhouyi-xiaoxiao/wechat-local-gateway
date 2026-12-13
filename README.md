# WeChat Local Gateway（微信本地网关）

> English summary below.

把 **Windows 上已登录的微信 4.x 桌面版** 包装成一个只在本机可访问的 REST + MCP 接口，让你自己的脚本或任何支持 MCP 的 AI 助手能**读取**聊天、联系人、群成员、历史消息和附件元数据，并在你明确确认后**发送文本**、改备注、置顶等。

底层使用社区库 [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)（SQLCipher 本地库读取 + UIA 界面自动化）。本项目在它之上加了：本机鉴权（读写 / 只读两把密钥）、幂等发送账本、发送后回读确认、限速和每日配额、写入总闸、自检、MCP 服务器。

## ⚠️ 重要声明

- **非官方项目**，与腾讯 / 微信无任何关系。自动化操作个人微信可能违反《微信软件许可及服务协议》，账号可能被限制或封禁，**风险自负**。
- 只用于**你自己的账号**和你有权处理的数据。聊天记录里有他人的隐私，请遵守法律，妥善保管。
- 不要用于群发营销、骚扰或任何垃圾信息。
- 按 MIT 协议“按原样”提供，不保证可用性；微信升级后界面或数据库变化可能导致部分功能失效。

## 能做什么

| 类别 | 接口举例 | 需要的密钥 |
|---|---|---|
| 状态 / 能力矩阵 | `GET /health`、`GET /v1/status`、`GET /v1/capabilities` | 只读 |
| 联系人 / 会话 / 群 | `GET /v1/contacts`、`/v1/chats`、`/v1/groups`、`/v1/groups/members` | 只读 |
| 历史和增量 | `GET /v1/history`、`/v1/messages/changes`、`/v1/recent`、`/v1/search` | 只读 |
| 附件 | `GET /v1/attachments`、`/v1/files`（只返回已下载且校验通过的文件） | 只读 |
| 发送文本 | `POST /v1/messages/text`（幂等键 + 发后回读） | 读写 |
| 助理功能 | 备注、置顶、免打扰、标签、拉群等（见 `docs/API.md`） | 读写，多数还要确认 |

完整接口说明见 [`docs/API.md`](docs/API.md)。`GET /v1/capabilities` 会实时告诉你当前哪些读写可用。

## 环境要求

- Windows 10/11，微信 4.x 桌面版已安装并**已扫码登录**（在测试中使用过 4.1.15 – 4.2.x）。
- Python 3.12（64 位）。
- 可选：Node.js 24+（只有用 MCP 服务器时才需要）。
- 网关要跑在**微信所在的同一个已登录桌面会话**里（不能在服务 / session 0 里跑，否则看不到微信窗口）。

## 安装

```powershell
git clone https://github.com/zhouyi-xiaoxiao/wechat-local-gateway.git
cd wechat-local-gateway
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy config.example.json config.json   # 按需修改
```

`config.json` 字段：

| 字段 | 说明 |
|---|---|
| `bind` / `port` | 只能是 `127.0.0.1`；默认端口 `3211` |
| `weixinExecutable` | 微信主程序路径 |
| `keepWeixinRunning` | 微信退出时是否自动拉起 |
| `allowLegacyUiWrites` | 是否允许通过界面自动化写入（发消息等）。**默认 `false`=只读**，确认读取正常后再打开 |
| `agentxAdmin.*DailyLimit` | 置顶 / 联系人类操作的每日上限 |

## 运行

```powershell
# 前台运行（调试）
.\.venv\Scripts\python.exe app\gateway.py
# 或无窗口运行
powershell -ExecutionPolicy Bypass -File app\start-gateway.ps1
```

首次启动会在项目根目录生成 `api-key.txt`（读写）和 `read-api-key.txt`（只读）。**这两个文件不要提交、不要发给别人**；给 AI 助手配置时优先用只读密钥。

验证：

```powershell
$k = Get-Content .\read-api-key.txt
curl.exe -H "Authorization: Bearer $k" http://127.0.0.1:3211/v1/status
curl.exe -H "Authorization: Bearer $k" "http://127.0.0.1:3211/v1/chats?limit=5"
```

想开机自动运行：在“任务计划程序”里新建任务，触发器选“登录时”，操作运行 `app\start-gateway.ps1`，并勾选“只在用户登录时运行”。

### 接入 AI（MCP）

```powershell
cd app
npm ci
```

在你的 MCP 客户端里添加一个 stdio 服务器：命令 `node`，参数 `<项目路径>\app\src\mcp-server.mjs`，环境变量 `WECHAT_GATEWAY_URL=http://127.0.0.1:3211`、`WECHAT_GATEWAY_API_KEY=<只读或读写密钥>`。之后 AI 就能调用 `wechat_status`、`wechat_list_chats`、`wechat_read_history` 等工具。一个常见用法：每天让 AI 读取指定群/私聊的增量消息，生成摘要和待办。

### 从另一台电脑访问

网关拒绝非回环地址。需要时请用你自己控制的 SSH 隧道把远端端口转到 Windows 的 `127.0.0.1:3211`，并只给远端只读密钥。

## 自检与测试

```powershell
.\.venv\Scripts\python.exe app\selftest.py --no-writes   # 只读自检
cd app; ..\.venv\Scripts\python.exe -m unittest discover -s tests
node tests\test-mcp-behavior.mjs
```

单元测试用假数据库和假界面，不需要真实微信，Windows / Linux 都能跑（694 个用例）。当前版本有 9 个界面导航相关的旧用例与实现不同步、会报失败，不影响网关运行，后续版本修正。`selftest.py` 不加 `--no-writes` 时会往**你自己的“文件传输助手”**发两条自测消息。

## 已知限制

- 只支持 Windows 桌面版微信；网页版、Mac 版、手机端都不支持。
- 写入依赖界面自动化：执行时微信窗口会被切换，界面布局变化可能让个别操作失败（网关会返回明确原因，不会伪造“已发送”）。
- 不支持发送文件 / 图片；附件只能读取本机已下载的文件。
- 历史只限本机数据库里同步过的部分，不等于云端完整记录。

---

## English summary

**WeChat Local Gateway** exposes a logged-in **WeChat 4.x for Windows** desktop client as a loopback-only REST + MCP API, so your own scripts or AI agents can read chats, contacts, group members, history and attachment metadata, and — after explicit confirmation — send text messages and manage remarks/pins. It builds on the community library [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) and adds API-key auth (read/write and read-only keys), an idempotent send ledger with read-back verification, rate limits, a global write switch, a self-test and an MCP server.

Quick start (Windows, Python 3.12): `py -3.12 -m venv .venv`, `.venv\Scripts\pip install -r requirements.txt`, copy `config.example.json` to `config.json`, run `.venv\Scripts\python.exe app\gateway.py`, then call `http://127.0.0.1:3211/v1/status` with the key from `read-api-key.txt`. See `docs/API.md` (Chinese) for all endpoints.

**Disclaimer:** unofficial and not affiliated with Tencent/WeChat. Automating a personal WeChat account may violate WeChat's terms and can get the account restricted. Use only with your own account and data you are entitled to process, respect other people's privacy and local law, and never use it for spam. Provided as-is under the MIT License.

## FAQ / Common Questions

### Is this an official WeChat integration?
No. It is an unofficial project built for a user-owned Windows desktop session. The existing account-risk and terms-of-service disclaimer remains in force.

### What is the security boundary?
The gateway binds to `127.0.0.1`, separates read-only and read-write keys, and keeps writes behind an explicit switch plus confirmation-oriented safeguards.

### How do REST and MCP differ here?
REST exposes the HTTP contract for scripts and services. MCP provides named tools for compatible assistants while using the same local gateway boundary.

### Does it send messages by default?
No. The documented configuration defaults to read-only behavior, and write automation must be enabled deliberately.

## Related Projects & Author

This repository is part of a local-first agent and messaging portfolio.

- [feishu-standin](https://github.com/zhouyi-xiaoxiao/feishu-standin)
- [wechat-local-gateway](https://github.com/zhouyi-xiaoxiao/wechat-local-gateway)
- [whatsapp-local-gateway](https://github.com/zhouyi-xiaoxiao/whatsapp-local-gateway)
- [openclaw-foundry-socialos](https://github.com/zhouyi-xiaoxiao/openclaw-foundry-socialos)
- [Zhouyi Xiaoxiao](https://zhouyixiaoxiao.com/)
