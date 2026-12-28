# WeChat Local Gateway（微信本地网关）

[![tests](https://github.com/zhouyi-xiaoxiao/wechat-local-gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/zhouyi-xiaoxiao/wechat-local-gateway/actions/workflows/tests.yml)

> English summary below.

把 **Windows 上已登录的微信 4.x 桌面版** 包装成一个只在本机可访问的 REST + MCP 接口，让你自己的脚本或任何支持 MCP 的 AI 助手能**读取**聊天、联系人、群成员、历史消息和附件元数据；默认就能**发送文本、图片和文件**、改备注、置顶等，也可以把写入关掉，只保留读取。

底层使用社区库 [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)（SQLCipher 本地库读取 + UIA 界面自动化）。本项目在它之上加了：本机鉴权（读写 / 只读两把密钥）、幂等发送账本、发送后回读确认、限速和每日配额、写入总闸、自检、MCP 服务器。

## ⚠️ 重要声明

- **非官方项目**，与腾讯 / 微信无任何关系。自动化操作个人微信可能违反《微信软件许可及服务协议》，账号可能被限制或封禁，**风险自负**。
- 只用于**你自己的账号**和你有权处理的数据。聊天记录里有他人的隐私，请遵守法律，妥善保管。
- 不要用于群发营销、骚扰或任何垃圾信息。
- 按 MIT 协议“按原样”提供，不保证可用性；微信升级后界面或数据库变化可能导致部分功能失效。

## 能做什么

| 类别 | 接口举例 | 需要的密钥 |
|---|---|---|
| 状态 | `GET /health`、`GET /v1/status`（账号已打码） | 不用密钥 |
| 能力矩阵 | `GET /v1/capabilities` | 只读 |
| 联系人 / 会话 / 群 | `GET /v1/contacts`、`/v1/chats`、`/v1/groups`、`/v1/groups/members` | 只读 |
| 历史和增量 | `GET /v1/history`、`/v1/messages/changes`、`/v1/recent`、`/v1/search` | 只读 |
| 附件 | `GET /v1/attachments`、`/v1/files`（只返回已下载且校验通过的文件） | 只读 |
| 发送文本 | `POST /v1/messages/text`（幂等键 + 文字哈希 + 发后回读） | 读写 |
| 发送图片 / 文件 | `POST /v1/messages/image`、`POST /v1/messages/file`（幂等键 + 文件 SHA-256 + 发后回读，≤50 MB） | 读写 |
| 助理功能 | 备注、置顶、免打扰、标签、拉群等（见 `docs/API.md`） | 读写；建群、免打扰、群里 @ 人、加好友、邀请进群还要带确认字段 |

完整接口说明见 [`docs/API.md`](docs/API.md)。`GET /v1/capabilities` 会实时告诉你当前哪些读写可用。

## 写入的限制

装好后默认可以写，也可以关掉写入变成只读。每个写请求都要过下面几道关。除最后一条外，测试都在 `app/tests/test_safety_claims.py`。

| 限制 | 具体行为 | 测试 |
|---|---|---|
| 只有本机能连 | `bind` 只接受 `127.0.0.1`，写成别的网关不启动 | `LoopbackOnlyTests` |
| 默认可以写 | 没有 `config.json`、没写 `allowLegacyUiWrites`、照抄示例配置，都可以发消息；只有 JSON 的 `false` 才关掉写入 | `WritesOnByDefaultTests` |
| 写入总闸 | `allowLegacyUiWrites` 关着时，13 个写接口（含发文本 / 图片 / 文件）、写队列 `POST /v1/jobs` 和会试填备注的检查接口都返回 503，不碰微信窗口，也不会留到以后执行。带 `Prefer: respond-async` 的发消息先回 202，随后记为失败，同样不会发 | `MasterSwitchTests`、`JobQueueTests` |
| 只认你的账号 | 填了 `ownerWxid` 时，登录的账号不是它，写入返回 423；`ownerWxid` 留空时，这台电脑上当前登录的账号就是主人 | `OwnerAccountTests` |
| 只读密钥不能写 | 用只读密钥调写接口返回 403 | `ReadOnlyKeyTests` |
| 每日上限 | 到了上限返回 429，并告诉你多久以后再试；上限不能设成 0 或负数来取消 | `DailyLimitTests` |
| 随时能全停 | `POST /v1/admin/writes`，正文 `{"paused": true, "reason": "…"}`（读写密钥）：所有写接口返回 423，直到你恢复（`"paused": false`）；发给自己“文件传输助手”的文字不受影响 | `PauseTests` |
| 写队列也要过这几关 | 总闸开着时，`POST /v1/jobs` 先收下（202），轮到执行时再查：暂停中，或者登录的账号不对，就留着不执行，**条件恢复后（包括后来才填对 `ownerWxid`）会自动接着执行**；暂停时，发给自己“文件传输助手”的照发；到了每日上限的那条作废。关总闸之前排着的也会留到重新打开。不想要的，用 `POST /v1/jobs/control`，正文 `{"action": "cancel"}`（读写密钥）全部取消 | `JobQueueTests` |
| 不发给重名的人 | 发送前核对打开的是不是对方的聊天。标题也可能是别人的（重名、昵称相同）时，重新从会话列表或搜索里点进去；还分不清就不发。少数情况防不住，见“已知限制” | `app/tests/test_send_identity.py` |

这些测试用的是假的微信窗口和假数据库，没有拿真微信逐条验证。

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
copy config.example.json config.json   # 示例已打开发消息；不想让它写微信，把 allowLegacyUiWrites 改成 false
```

`config.json` 字段：

| 字段 | 说明 |
|---|---|
| `bind` / `port` | 只能是 `127.0.0.1`；默认端口 `3211` |
| `weixinExecutable` | 只能是默认安装位置 `C:\Program Files\Tencent\Weixin\Weixin.exe`，写成别的网关不启动 |
| `keepWeixinRunning` | 微信退出时是否自动拉起 |
| `allowLegacyUiWrites` | 写入总闸：是否允许通过界面自动化写入（发消息等）。**默认打开**（没写这个字段也算打开）；不想让它写微信就改成 `false`（不要加引号） |
| `ownerWxid` | 可选。你自己的微信内部 id，就是 `GET /v1/self` 返回的 `username`。填了以后，只有登录的是这个账号才能写入；留空时以当前登录的账号为准 |
| `agentxAdmin.sendDailyLimit` | 每天最多发几条消息，默认 20；发给自己“文件传输助手”的不算 |
| `agentxAdmin.contactDailyLimit` | 每天最多改几次备注、标签、电话，默认 200，两次之间至少隔 8 秒 |
| `agentxAdmin.pinDailyLimit` | 每天最多置顶、免打扰几次，默认 120 |

**从 1.0.x 升级**：1.0.x 里没写 `allowLegacyUiWrites` 的 `config.json`（包括第一次启动自动生成的那份）原来是只读的，升级到 1.1.0 后会变成可以写。想继续只读，升级后在 `config.json` 里加上 `"allowLegacyUiWrites": false` 再重启。照抄过 1.0.x 示例配置的，里面已经写了 `false`，不受影响。

`ownerWxid` 留空时，主人就是当前登录的账号：换了另一个微信账号登录后，新的写入会以新登录的账号发出。要锁定某一个账号，就填上它的 `ownerWxid`。`ownerWxid` 留空时，排队的任务会记下排队时登录的账号，只有还是这个账号登录时才执行；换了账号就继续排队，换回来才执行。升级前已经排队、没有记下账号的任务不会自动执行，用 `GET /v1/jobs?status=queued` 查看，不想要的用 `POST /v1/jobs/control` 正文 `{"action": "cancel"}` 取消。

每日上限按伦敦时间的零点重新计。建群没有每日上限，但每次都要带 `confirmation: "EXECUTE"`。加好友和邀请进群另有自己的开关、名单和上限，默认关着，见 `docs/API.md`。改完 `config.json` 要重启网关。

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

发一条消息给自己的“文件传输助手”（用读写密钥 `api-key.txt`）：

```powershell
$w = (Get-Content -Raw .\api-key.txt).Trim()
$text = "gateway test"
$sha = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($text))).Replace("-", "").ToLower()
$body = [Text.Encoding]::UTF8.GetBytes((@{ receiver = "filehelper"; text = $text; textSha256 = $sha } | ConvertTo-Json -Compress))
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:3211/v1/messages/text -Headers @{ Authorization = "Bearer $w"; "Idempotency-Key" = "send-test-0001-filehelper"; "X-Text-SHA256" = $sha } -ContentType "application/json; charset=utf-8" -Body $body
```

返回里 `status` 为 `verified` 表示已发出并回读确认。发到群（`…@chatroom`）时正文还要写 `confirmation`，说明是谁同意发的。同一个 `Idempotency-Key` 重复提交不会再发一次。 `Idempotency-Key` 要 16 到 200 个字符；重试同一条消息时沿用原来的 key。刚启动、第一次登录检查还没完成时返回 423，稍等再试。

发一张图片（如截图）或文档给自己的“文件传输助手”（用读写密钥 `api-key.txt`）：

```powershell
$w = (Get-Content -Raw .\api-key.txt).Trim()
$file = "C:\path\to\screenshot.png"   # 也支持 jpg/jpeg/gif/webp/bmp，或 /v1/messages/file 发 pdf/docx/xlsx/pptx/zip/txt/csv/md
$bytes = [IO.File]::ReadAllBytes($file)
$sha = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($bytes)).Replace("-", "").ToLower()
$b64 = [Convert]::ToBase64String($bytes)
$body = [Text.Encoding]::UTF8.GetBytes((@{ receiver = "filehelper"; fileName = [IO.Path]::GetFileName($file); contentBase64 = $b64; fileSha256 = $sha } | ConvertTo-Json -Compress))
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:3211/v1/messages/image -Headers @{ Authorization = "Bearer $w"; "Idempotency-Key" = "img-test-0001-filehelper"; "X-File-SHA256" = $sha } -ContentType "application/json; charset=utf-8" -Body $body
```

需要“文字 + 图片/文档”一起发通知时，依次用不同的 `Idempotency-Key` 调用 `POST /v1/messages/text` 和 `POST /v1/messages/image`（或 `/v1/messages/file`）即可；发到群（`…@chatroom`）时同样在正文加 `confirmation`。支持格式：图片 `png / jpg / jpeg / gif / webp / bmp`，文档 `pdf / zip / docx / xlsx / pptx / txt / csv / md`，单文件最大 50 MB（走微信原生“发送文件”对话框，不占用系统剪贴板或鼠标光标）。

想开机自动运行：在“任务计划程序”里新建任务，触发器选“登录时”，操作运行 `app\start-gateway.ps1`，并勾选“只在用户登录时运行”。

### 接入 AI（MCP）

```powershell
cd app
npm ci
```

在你的 MCP 客户端里添加一个 stdio 服务器：命令 `node`，参数 `<项目路径>\app\src\mcp-server.mjs`，环境变量 `WECHAT_GATEWAY_URL=http://127.0.0.1:3211`、`WECHAT_GATEWAY_API_KEY=<只读或读写密钥>`。之后 AI 就能调用 `wechat_status`、`wechat_list_chats`、`wechat_read_history` 等工具；能写微信的有 `wechat_send_text`、`wechat_send_image` 和 `wechat_send_file`，都要用读写密钥，写入被关掉时会被拒绝（若要让 MCP 通过本机 `filePath` 发文件，需显式设置环境变量 `WECHAT_MCP_FILE_ROOT` 指向专用的外发目录，否则只能传 `contentBase64`）。一个常见用法：每天让 AI 读取指定群/私聊的增量消息，生成摘要和待办。

### 从另一台电脑访问

网关拒绝非回环地址。需要时请用你自己控制的 SSH 隧道把远端端口转到 Windows 的 `127.0.0.1:3211`，并只给远端只读密钥。

## 自检

```powershell
.\.venv\Scripts\python.exe app\selftest.py --no-writes
```

自检需要微信已登录。它会读一遍数据，再在微信窗口里把各个写入界面打开、取消，不改任何东西。不加 `--no-writes` 时，还会往**你自己的“文件传输助手”**发一条文字（经网关，所以网关要在跑）和一个小文件，结果或微信版本和上次不同时再发一条结果摘要；`allowLegacyUiWrites` 设成 `false` 时都不发。

## 测试

测试用假数据库和假的微信窗口，不需要微信，也不需要 Windows。

```shell
python -m pip install -r requirements-test.txt
cd app
python -m unittest discover -s tests      # 738 条
npm ci
node tests/test-mcp-behavior.mjs          # MCP 服务器，9 个场景
cd ..
python -m unittest discover -s tests      # 自检程序，126 条
```

1.1.0 在 macOS（Python 3.12.16，Node.js 26.14）上跑过：0 条失败，2 条跳过。跳过的一条要装 `wechatauto-replica`，另一条要一个不在本仓库里的代理脚本。推送到 main 和每个 PR，GitHub Actions 会在 Windows 和 Ubuntu 上用 Python 3.12 和 Node.js 24 各跑一遍，结果见页首的标记。

## 已知限制

- 只支持 Windows 桌面版微信；网页版、Mac 版、手机端都不支持。
- 网关判断“当前登录的是哪个账号”，依据的是本机最近有数据写入的那个微信账号目录，并不直接看微信窗口里登录的是谁。这台电脑登录过多个微信账号时，刚切换账号后网关可能仍认成上一个账号，这时即使填了 `ownerWxid` 也可能放行。多账号的电脑切换账号后，先暂停写入，再用 `GET /v1/self` 和微信窗口核对是同一个账号。
- 写入依赖界面自动化：执行时微信窗口会被切换，界面布局变化可能让个别操作失败（网关会返回明确原因，不会伪造“已发送”）。
- 发错人的风险没有完全消除。知道的有三种：
  - 有人把昵称改成“文件传输助手”，他的聊天正开着，微信又没接住切换聊天的那次点击，或者两秒还没切过去：发给自己“文件传输助手”的消息会进他的聊天。
  - 只有你和另一个人、又没起名的群，标题可能就是那个人的名字：这个群正开着，或者会话列表里只看得到它、看不到那个人时，发给那个人（或同名的人）的消息可能进群里。
  - 有个聊天只在会话列表里，本机通讯录数据里没有它的记录，网关就不知道它叫什么。它和收件人同名，又正开着，或者会话列表里只看得到它、看不到收件人时，消息会进那个聊天。
- 发送图片和文件走微信 4.x 原生“发送文件”对话框，支持图片（`png/jpg/jpeg/gif/webp/bmp`）和常见文档（`pdf/zip/docx/xlsx/pptx/txt/csv/md`），单文件最大 50 MB；附件读取仍只返回本机已下载的文件。
- 历史只限本机数据库里同步过的部分，不等于云端完整记录。

---

## English summary

**WeChat Local Gateway** exposes a logged-in **WeChat 4.x for Windows** desktop client as a loopback-only REST + MCP API, so your own scripts or AI agents can read chats, contacts, group members, history and attachment metadata, and, with writes on by default, send text, images, and files and manage remarks, labels and pins. It builds on the community library [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) and adds API-key auth (read/write and read-only keys), an idempotent send ledger with read-back verification, rate limits, a global write switch, a self-test and an MCP server.

Quick start (Windows, Python 3.12): `py -3.12 -m venv .venv`, `.venv\Scripts\pip install -r requirements.txt`, copy `config.example.json` to `config.json`, run `.venv\Scripts\python.exe app\gateway.py`, then call `http://127.0.0.1:3211/v1/status` with the key from `read-api-key.txt`. See `docs/API.md` (Chinese) for all endpoints.

Writes are on after installation, so sending text works once WeChat is logged in. To make the gateway read-only, set `allowLegacyUiWrites` to `false`. If you fill in `ownerWxid` with your own account id (`username` from `GET /v1/self`), writes are refused whenever another account is logged in; left empty, the account logged in on this PC is the owner. The gateway still refuses writes with the read-only key, writes for any other account, and writes over the daily limits (20 messages, 200 contact edits and 120 pin or mute changes by default). Jobs sent to `POST /v1/jobs` while writes are paused, or while another account is logged in, are kept and run once that ends. With `ownerWxid` empty, a queued job runs only while the account that queued it is still logged in (messages to your own File Transfer Assistant are sent even while paused); cancel them with `POST /v1/jobs/control` and `{"action": "cancel"}`. Before a send it checks that the open chat is the requested one, and refuses when it cannot tell two chats with the same title apart (three rare exceptions are listed under 已知限制). The table under 写入的限制 names the test for each of these. The tests use a fake Weixin window; they have not been repeated one by one against a real client.

Tests need neither WeChat nor Windows: `python -m pip install -r requirements-test.txt`, then `python -m unittest discover -s tests` in `app` and again in the repository root. GitHub Actions runs them on Windows and Ubuntu.

**Disclaimer:** unofficial and not affiliated with Tencent/WeChat. Automating a personal WeChat account may violate WeChat's terms and can get the account restricted. Use only with your own account and data you are entitled to process, respect other people's privacy and local law, and never use it for spam. Provided as-is under the MIT License.

## Related Projects & Author

This repository is part of a local-first agent and messaging portfolio.

- [feishu-standin](https://github.com/zhouyi-xiaoxiao/feishu-standin)
- [wechat-local-gateway](https://github.com/zhouyi-xiaoxiao/wechat-local-gateway)
- [whatsapp-local-gateway](https://github.com/zhouyi-xiaoxiao/whatsapp-local-gateway)
- [openclaw-foundry-socialos](https://github.com/zhouyi-xiaoxiao/openclaw-foundry-socialos)
- [Zhouyi Xiaoxiao](https://zhouyixiaoxiao.com/)
