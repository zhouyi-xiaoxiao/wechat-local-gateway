# 更新记录

## 1.2.0 — 2026-12-28

- 新增图片与文档发送接口 `POST /v1/messages/image` 和 `POST /v1/messages/file`：支持发送常见图片（`png / jpg / jpeg / gif / webp / bmp`）与文档（`pdf / zip / docx / xlsx / pptx / txt / csv / md`，≤50 MB），走微信 4.x 原生“发送文件”对话框（无剪贴板、无鼠标光标占用），支持 `Idempotency-Key`、`X-File-SHA256`、`Prefer: respond-async`、每日发送配额、群聊 `confirmation` 与临时文件自动清理。
- 新增图片消息（`local_type=3`）服务端回读校验，支持按 `md5` / `originsourcemd5` / `hdmd5` 与发后本机原发确认。
- MCP 服务器新增 `wechat_send_image` 和 `wechat_send_file` 工具（支持本地 `filePath` 或 `contentBase64` + `fileName`）。
- `GET /v1/capabilities` 新增 `write.files`、`write.images`、`write.fileExtensions` 与 `write.imageExtensions`。
## 1.1.0

### 变化

- **默认可以发消息**：没有 `config.json`、没写 `allowLegacyUiWrites`、照抄示例配置，现在都可以写入。要只读，把 `config.json` 里的 `allowLegacyUiWrites` 改成 `false` 再重启。从 1.0.x 升级、而且 `config.json` 里没写这个字段的，升级后写入会打开；1.0.x 的示例配置里写的是 `false`，照抄过的不受影响。写成 `true`/`false` 以外的值，网关仍然不启动。
- **`ownerWxid` 可以不填**：留空时，这台电脑上当前登录的微信账号就是主人，不用先查自己的 wxid。填了的，仍然只有登录的是这个账号才能写入。登录状态探测过期或不知道登录的是谁时，写入照旧冻结。
- **自检**跟着这两条：写入默认打开，所以自检默认会往你自己的“文件传输助手”发测试文字和文件；`ownerWxid` 留空时按当前登录的账号核对。
- README 加了给“文件传输助手”发一条消息的验证步骤。
- 群聊里判断“有人 @ 我”时，代码里写死了一个固定的 @昵称。现在只看登录账号自己的昵称和群昵称。
- **排队任务绑定账号**：`ownerWxid` 留空时，排队的任务记下排队时登录的账号，只有还是这个账号才执行；换了账号就继续排队。升级前已经排队、没有记下账号的任务不会自动执行，可用 `GET /v1/jobs?status=queued` 查看，并用 `POST /v1/jobs/control` 取消。

## 1.0.1

建议升级：1.0.0 在重名时可能把消息发给别人，写入总闸也有漏洞。下面的改动都用假的微信窗口测过，没有在真微信上试。

### 修正

- **重名时发错人**：1.0.0 发送前核对聊天标题，会把对方的昵称和微信号也当成对方，却没查有没有别人也叫这个名字。如果那个人的聊天正好开着，消息就发给了他。现在只有没人重名时才认昵称；可能重名就重新从会话列表或搜索里点进去，还分不清就不发。正开着同名的聊天时，先切到“文件传输助手”再点进去，免得微信没接住那次点击，看着却像已经点开了。微信号只用来搜索，不再当标题。发给自己“文件传输助手”的消息也有这个问题：有人把昵称改成“文件传输助手”，你又给他写了备注，1.0.0 可能把他开着的聊天当成文件传输助手，现在也按同样的办法查重名（还有少数情况防不住，写在 README 的“已知限制”里）。
- **建群不看写入总闸**：`allowLegacyUiWrites` 关着时，`POST /v1/groups` 仍会真的去建群。现在和其他写接口一样拒绝。
- **写队列不看写入总闸**：`allowLegacyUiWrites` 关着时，`POST /v1/jobs` 仍会收下（202），以后打开总闸就自动执行。现在返回 503，不存。1.0.0 期间排进去的还在：打开总闸或填写 `ownerWxid` 之前，先用 `GET /v1/jobs?status=queued` 看一眼，不想要的用 `POST /v1/jobs/control`，正文 `{"action": "cancel"}` 取消。`GET /v1/capabilities` 里的 `write.jobs` 在总闸关着时也改为 `false`。
- **带引号的 `"false"` 会打开写入**：`"allowLegacyUiWrites": "false"` 原来被当成打开。现在只有 JSON 的 `true` 才打开，写成别的类型网关不启动，并说明原因。
- **MCP 发消息一直失败**：`wechat_send_text` 没带网关要求的文字哈希，每次都是 400。现在会带上；发到群时用新参数 `confirmation` 写明谁同意发的。被网关拒绝时会说原因；没等到结果时会提醒先查状态，不要直接重发。
- **自检**：主人账号写死成了占位值，别人装好以后自检总说账号不对。现在读 `config.json` 里的 `ownerWxid`。写入总闸关着时，自检不再往文件传输助手发文字和文件。
- **示例配置**：每日上限比内置默认高得多（联系人类 5000，置顶 400），改回默认的 200 和 120，并补上 `sendDailyLimit` 和 `ownerWxid`。已经照抄过旧示例的，请自己改 `config.json`。
- 加好友和邀请进群时，等窗口稳定的时间和其他操作对齐（2 秒改成 3.5 秒）。
- 发送导航的诊断文件改名为 `state/nav-debug.jsonl`，到 1 MB 就重新开始记。里面有联系人名字，没有消息内容。旧的 `state/nav-debug-*.jsonl` 可以删掉。
- 网关首页去掉一段和本项目无关的说明。

### 接口变化

- `POST /v1/groups` 在界面动作开始前失败时返回 503（原来是 200，正文里写 `failed_retryable`）。
- 写入总闸关着时，`POST /v1/jobs` 返回 503 和 `failed_retryable`（原来是 202）。
- 下面几种情况，发消息现在返回 503 和 `failed_retryable`，1.0.0 会照发。前三种不碰微信窗口，最后一种会先试着打开聊天：
  - 对方显示的名字和别人只差末尾一个句号，又没有微信号可搜；
  - 群名和某个人备注后面的昵称相同，或者和别人的名字只差首尾空格、末尾一个句号（一字不差的，1.0.0 也会拒绝），或者和另一个没起名的群的标题相同。给这样的群置顶、免打扰、@ 人、邀请进群也会拒绝；
  - 对方的名字和一个没起名的群的标题相同（比如“张三、李四”），又没有微信号可搜；
  - 微信把对方的聊天标题显示成昵称，而别人也有这个昵称。给对方改个不重复的备注没有用，因为标题显示的还是昵称。
- MCP：客户端关掉标准输入以后，没办完的请求不再有回答（1.0.0 会答完再退出），这是新版 MCP 包的行为。发到一半断开的，先用 `wechat_send_status` 和同一个 `idempotencyKey` 查，不要直接重发。平常的 MCP 客户端一直开着标准输入，不受影响；用管道一次性喂请求的脚本会碰到。

### 测试

- 1.0.0 说明里那 9 条已知失败都处理了：3 条是实现的问题，改了实现；6 条是测试没跟上实现，按现在的行为重写。
- 新增 `test_send_identity.py`（不发错人）和 `test_safety_claims.py`（README 里每条写入限制）。
- 只在很慢的机器上才失败的几条测试不再依赖计时。
- 加了 GitHub Actions：Windows 和 Ubuntu，Python 3.12，Node.js 24。只跑测试的依赖单独放在 `requirements-test.txt`。

### 依赖

- MCP 用的 npm 包升级，旧版有公开的安全漏洞（`npm audit` 报 4 个，1 个严重、3 个高）：`@modelcontextprotocol/client` 和 `@modelcontextprotocol/server` 2.0.0 → 2.6.0，`zod` 4.4.3 → 4.6.7，间接依赖 `cross-spawn` 7.0.6 → 7.1.2。新增间接依赖 `@opentelemetry/api` 1.9.1，是新版 MCP 包带进来的。
- 用 MCP 的，先退出 MCP 客户端（MCP 服务器是它启动的，重启网关不会换掉），在 `app` 目录重跑一次 `npm ci`，再打开客户端。
- 影响有多大：这个 MCP 服务器只走标准输入输出，不开 HTTP，所以那几条 HTTP 和 OAuth 的漏洞用不上；`client` 和 `cross-spawn` 只给 `scripts/smoke-mcp.mjs` 和 MCP 测试用，启动的是写死的命令。`zod` 那条（超大的输入会吃光内存）只有连着这个 MCP 的程序才触发得了。
- Python 的依赖没有变，仍是 `wechatauto-replica` 1.1.9。

## 1.0.0（2026-12-08）

第一个公开版本。
