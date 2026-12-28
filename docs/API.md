# 微信本地 API 网关

本服务把当前 Windows 微信本机 profile 和已登录的 Weixin 进程包装成一个 Agent 可调用的 REST/MCP 接口。服务只绑定 `127.0.0.1:3211`；其他电脑如需访问，请自行用 SSH 隧道转发到这个本机端口，并只使用只读密钥。

API 使用 `Authorization: Bearer <api-key>` 或 `X-API-Key`。完整密钥只从网关目录的 `api-key.txt` 读取，不写日志、不进入返回值；网关同时生成 `read-api-key.txt`，该密钥只能读取，适合配置到 其他电脑上的 Agent。MCP 也接受环境变量 `WECHAT_GATEWAY_API_KEY`，没有设置时才回退到 `api-key.txt`。

## 运行状态

- `connected`：本机 profile 可读；已登录的原生 Weixin UI 可供后台 UIA/窗口消息执行文本和建群写入。实现不调用宿主鼠标、键盘、剪贴板或 `SendInput`。
- `profile_cached`：Weixin 进程仍在运行，但当前原生聊天窗口不可用；profile 读取继续可用，所有写入会安全拒绝并返回明确原因。
- `awaiting_scan` / `error`：读取和写入都不宣称可用。

所有写入都要通过已登录的微信窗口完成。网关不会绕过微信登录，也不会伪造“已发送”。

## REST API

只读：

- `GET /health`、`GET /v1/status`：不用密钥；登录账号已打码
- `GET /v1/capabilities`：当前读写能力矩阵，Agent 应先读取此接口
- `GET /v1/self`：登录账号自己的资料；`username` 就是要填进 `ownerWxid` 的值
- `GET /v1/contacts?q=&limit=`
- `GET /v1/chats?limit=&includeCounts=`
- `GET /v1/groups?limit=&includeMembers=`：默认不返回大群成员数组；返回 `memberCoverage`
- `GET /v1/groups/members?groupId=<exact chatroom id>`：单群成员快照及覆盖标记
- `GET /v1/history?chatId=&q=&before=&after=&cursor=&limit=`：本机 profile 历史。指定精确 `chatId` 后，可用返回的 `nextCursor`（每个会话独立的 `sort_seq`）增量读取；响应包含 `hasMore`、`coverage`。
- `GET /v1/recent?chatId=&q=&limit=`：网关上线后观察到的新消息
- `GET /v1/media?chatId=<exact chat id>&cursor=&limit=`：只读附件元数据（类型、localId、可识别的 md5/文件名）；不返回原始二进制、数据库 blob 或本机路径。
- `GET /v1/messages/changes?chatId=<exact chat id>&afterSeq=&limit=`：按每个会话的 `sort_seq` 增量读取，返回 `nextCursor`、`watermark`、`hasMore`。
- `GET /v1/attachments?chatId=<exact chat id>&afterSeq=&limit=`：附件元数据增量别名，额外返回存储消息列大小和 `payloadSha256`（明确标注为数据库列哈希）；仍不返回原始二进制或本机路径。
- `GET /v1/files?chatId=<exact chat id>&localId=<n>`：取回该会话里一条 appmsg type=6 文件消息在本机 `msg\file\<消息月份及相邻月份>\` 下已下载的文件字节。只在文件 md5（消息无 md5 时退回 totallen 精确大小）与消息一致时返回；`Content-Disposition` 带 RFC 5987 文件名，响应头 `X-File-Sha256`、`X-File-Md5`、`X-File-Matched-By`、`X-File-Stored-Name`（本机实际文件名，百分号编码）；上限 50 MB（413）。未下载 / 校验不符 / 多份内容不同 / 非文件消息 均返回 404 JSON，带 `reason`（`not_downloaded`、`checksum_mismatch`、`ambiguous`、`not_file_message`、`message_not_found`、`unsafe_file_name` 等）。只读密钥即可。`/v1/attachments` 中能本机校验通过的文件条目会带 `downloadable: true`、`fileName` 和 `file{fileName,storedName,sizeBytes,md5,matchedBy,fetch}`（条目原有的 `sizeBytes` 仍是数据库消息列大小）。
- `GET /v1/databases`
- `GET /v1/search?q=&sender=&chatId=&after=&before=&limit=`（2026-10-27）：在时间窗内（默认近 30 天，最长 366 天）扫描全部本机会话做关键词/发送人检索，匹配文本、文件名、卡片标题、引用和合并转发 XML；返回 `chatId`、`chatName`、`sender_username`（按所在分库 Name2Id 解析）、`complete`、`scannedTables`、`scannedRows`。只读密钥即可，约 6–9 秒。
- `GET /v1/media/file` 响应头 `X-Media-Variant: original|thumbnail`：原图没在微信里下载过时只能给缩略图，会明确标出。

微信助理只读视图（2026-10-27，代码 `agentx_reads.py`，读 key 可用；所有统计跨全部 `message_N.db` 分库，系统消息/撤回/拍一拍不计）：

- `GET /v1/people?q=&username=&limit=20&friendsOnly=0&withStats=1`：联系人画像。`q` 对备注、昵称、微信号、wxid、描述及全拼/首字母做不区分大小写的子串匹配，精确命中排前，再按好友→群→企业微信→其他、最近会话时间排序。每条含 `remark`、`nickName`、`alias`、`description`、`labels`/`labelIds`（`contact.extra_buffer` protobuf 第 30 字段，按 `contact_label` 解析；解不出为 `null`，顶层 `labelsDecoded:false`）、`isFriend`、`isGroup`、`pinned`（`flag & 0x800`）、`muted`、`profile{gender,signature,country,province,city}`、`stats`。`username=` 精确查单人时另给 `commonGroups`（≤30，按最近会话排序）和 `commonGroupCount`。不带 `q`/`username` 时列出全部（可配 `friendsOnly=1`），`matched` 为命中总数。
- `GET /v1/pins`：全部置顶会话（`flag & 0x800`），按 `lastTime` 降序，含 `stats`、`unread`、`muted`、`sessionHidden`。
- `GET /v1/unreplied?minHours=2&maxDays=14&includeGroups=1&limit=100`：私聊=最后一条有效消息是对方发的且在 `[minHours, maxDays]` 内（排除公众号、系统号、隐藏会话、从没回过的非好友）；群聊=自己最后一次发言之后有人 @ 我（`atuserlist` 含本人 wxid，或正文含 `@昵称`/本人群昵称）或引用我的消息。每条给 `lastInTime`、`lastOutTime`、`pendingCount`、`mentionsMe`、`lastMessages`（最后 6 条，正文截 300 字）；群另给 `mentionKinds`（at/text/quote）和 `mentions`。顶层 `complete`、`skipped`（各类排除计数）。
- `GET /v1/stats?chatId=`：单会话统计 `{chatId, stats, data:{chatId:stats}}`；不给 `chatId` 返回全部会话 `{data:{chatId:stats}, count}`（约 4 秒）。`stats` 字段：`n,nSelf,n30,n30Self,n90,n90Self,n365,n365Self,first,last,lastIn,lastOut,lastFromSelf,lastType`（时间为 Unix 秒，未知为 0；无消息时 `lastFromSelf:null`）。
- `GET /v1/history` 的 `chatId` 模式现在跨全部分库按 `sort_seq` 合并（以前只读一个分库，往前翻会漏掉更早年份的分库）。`cursor=`（往后翻）语义不变；新增 `beforeSeq=`：返回 `sort_seq < beforeSeq` 的 `limit` 条（降序），带 `prevCursor`（下一次的 `beforeSeq`）和 `hasMore`。不带游标的最新页也给 `prevCursor`。

微信助理界面写入（2026-10-27，完整 key，界面操作在 `agentx_ui.py`，与发消息共用 bridge 锁、走窗口消息不占用宿主鼠标键盘；`allowLegacyUiWrites=false` 或原生界面不可用时安全拒绝）：

- `POST /v1/sessions/pin` `{chatId, pinned:true|false}` + `Idempotency-Key`：置顶/取消置顶，读回 `contact.flag & 0x800` 判定。已是目标状态直接返回 `changed:false`，不碰界面。
- `POST /v1/contacts/remark` `{username, remark, description?, expectedRemark?, allowMarkRead?}` + `Idempotency-Key`：改备注（及描述），读回 `contact.remark/description` 判定。`expectedRemark` 与当前备注不一致返回 409，不覆盖。`remark` ≤100 字、`description` ≤500 字（可换行）。
- 幂等账本（Archive 表 `agentx_ops`）：同 key 同内容直接返回原结果（`replayed:true`）；同 key 不同内容 409；`failed_retryable`（界面动作前失败）可用同 key 重试。HTTP：`verified` 200、`indeterminate` 200（`verified:false`，已点过菜单/完成，勿盲目重试）、`conflict` 409、`rejected` 422（参数/对象不合法）、`failed_retryable` 503。
- `GET /v1/ops?key=`：查询上述账本记录。

写入：

- `POST /v1/messages/text`：JSON `{receiver,text}`，必须带 `Idempotency-Key` 和 `X-Text-SHA256`（`text` 的 SHA-256 十六进制：先把换行统一成 `\n`、去掉末尾的换行，再按 UTF-8 算；也可以写成正文里的 `textSha256`），缺了或对不上返回 400；发到群（`…@chatroom`）时正文还要有 `confirmation`（1–64 个字）。发送完成前后都会做本地消息回读，状态可用 `GET /v1/outbound?key=` 查询
- `POST /v1/groups`：JSON `{members:[{username,query,expectedName}],confirmation:"EXECUTE"}`，必须带 `Idempotency-Key`；成员以本机 wxid 精确绑定，完成后要求群成员集合精确回读。没有每日上限。界面动作开始前失败（包括 `allowLegacyUiWrites` 没打开）返回 503 和 `failed_retryable`，可以用同一个 key 重试
- `GET /v1/groups/status?key=`：读取建群幂等状态，不会重复建群
- `POST /v1/sessions/pin`、`POST /v1/contacts/remark`、`GET /v1/ops?key=`：见上文「微信助理界面写入」

- `POST /v1/messages/file`：发送一个文档或图片，JSON `{receiver, fileName, contentBase64, fileSha256?, confirmation?}`，必须带 `Idempotency-Key`（16–200 字符）和 `X-File-SHA256`（也可写成正文里的 `fileSha256` 或 `sha256`，为解码后原始字节的 SHA-256 十六进制）。支持文档 `pdf / zip / docx / xlsx / pptx / txt / csv / md` 与图片 `png / jpg / jpeg / gif / webp / bmp`，单文件上限 50 MB（请求体上限 70 MB，超限返回 413）。发到群（`…@chatroom`）时正文还要带 `confirmation`（1–64 个字）。支持 `Prefer: respond-async`（202 + `Location: /v1/outbound?key=...`），发后回读确认服务端已落库（图片按 `local_type=3`，文档按 `local_type=49` appmsg type 6），状态可用 `GET /v1/outbound?key=` 查询。
- `POST /v1/messages/image`：与 `POST /v1/messages/file` 相同的鉴权、配额、幂等与回读机制，但只允许图片扩展名（`png / jpg / jpeg / gif / webp / bmp`），传非图片扩展名返回 400。
- 能力矩阵 `GET /v1/capabilities` 中 `write.files`、`write.images` 在原生 UI 就绪且允许写入时为 `true`，并附带 `write.fileExtensions` 与 `write.imageExtensions`。

## 微信助理 wave 2（2026-10-28）

模块：`agentx_admin.py`、`agentx_events.py`、`agentx_contacts.py`、`agentx_search.py`、`agentx_ui.py`。`bridge_worker.execute()` 按操作名转发，模块缺失只影响自己的接口。

**写入闸（所有改微信的 POST）**：`/v1/messages/text`、`/v1/groups`、`/v1/sessions/pin`、`/v1/contacts/remark`、`/v1/contacts/labels`、`/v1/contacts/phone`（别名 `/phones`）、`/v1/labels`、`/v1/sessions/mute`、`/v1/messages/text-at` 一律：完整 key → 参数校验（400，不占额度）→ 同 key 不同内容 409 → `agentx_admin` 闸 → 执行 → 写账本。闸的结果：写入暂停，或者登录账号不是 `config.json` 里的 `ownerWxid`（`ownerWxid` 留空时以当前登录的账号为准）423；超额/限速 429 + `Retry-After`；缺 `Idempotency-Key` 400。`agentx_admin` 加载失败时所有写接口 503（fail closed）。`bridge_worker` 在界面写和发消息前再查一次 `state\WRITES_PAUSED`。

**写队列**：`POST /v1/jobs`（完整 key）收 `send`、`pin`、`remark`、`labels`、`phone`、`labelCreate`。写入总闸关着时返回 503，不存。总闸开着时返回 202 并存在本机，重启后还在；轮到执行时才过上面的闸：暂停中（发给文件传输助手的除外）或账号不对就留着，条件恢复后自动执行。`ownerWxid` 留空时，任务还要和排队时记下的登录账号一致，否则继续排队；升级前没有记下账号的旧任务不会自动执行；到了每日上限的那条记为 `rejected`，不再执行。`GET /v1/jobs?status=queued` 查看，`POST /v1/jobs/control {"action":"cancel"}` 取消全部排队的，加 `id`、`batch` 或 `lane` 只取消一部分。

每日上限按伦敦时间零点重新计，`config.json` 的 `agentxAdmin` 里可以改：

| 设置 | 默认 | 算哪些写入 |
|---|---|---|
| `sendDailyLimit` | 20 | 发消息，含群里 @ 人；发给文件传输助手的不算 |
| `contactDailyLimit` | 200 | 备注、标签、电话、新建标签；两次之间至少隔 8 秒 |
| `pinDailyLimit` | 120 | 置顶、免打扰 |

三项都必须是 1 以上的整数，否则网关照常启动，但所有写接口返回 503。建群不受这三项限制。`contactWriteKinds` 决定哪些写入算进 `contactDailyLimit`，不要写成空的，否则备注、标签、电话、新建标签的每日上限和 8 秒间隔都不起作用。

**只由用户命令触发**：`/v1/sessions/mute` 与 `/v1/messages/text-at` 必须带 `confirmation:"USER_COMMAND"`（否则 400）；mute 另需 `userCommandSeq`（触发它的命令编号）。两者都不进 `/v1/jobs` 队列。text-at 未经现场验证，界面模块默认 503（`acceptUnverifiedUi:true` 才执行）。

**标签白名单**：`/v1/contacts/labels {username, add[], remove[], expectedLabels?, allowExisting?}` 只放行托管标签 id（`state\agentx-managed-labels.json` + 配置 `agentxLabels.managedIds`，原有 12 个标签 id 1–12 永不托管）；碰非托管标签返回 403，除非直接请求带 `allowExisting:true`（完整 key；队列任务一律不认）。`POST /v1/labels {name, viaUsername}` 新建成功后自动登记为托管。`GET /v1/labels/managed` 查看。

只读（读 key）：

- `GET /v1/health[?fresh=1]`、`/v1/quota`、`/v1/admin/writes`、`/v1/agent/heartbeat`、`/v1/messages/readback?chatId=&textSha256=`、`/v1/jobs?...`、`/v1/ops?key=|batch=|since=`（现由 agentx_admin 提供，`key=` 兼容旧账本）。
- `GET /v1/events?afterSeq=&wait=0..50&chatId=&kinds=&fromSelf=&commandsOnly=`：跨分库增量事件，长轮询不占 bridge 锁。
- `GET /v1/filehelper/commands?afterSeq=&limit=&all=&wait=0..50`：只返回本人手打的文件传输助手文本（排除网关自己发的）；带 `wait` 时挂在事件流上等新消息。
- `GET /v1/unreplied?ext=1&includeTransfers=&includeAtAll=`：扩展字段；不带 `ext` 时与 wave 1 相同。`GET /v1/history?enrich=1`：每行加 msgId、atUserList、quote 等。
- `GET /v1/groups/nicknames[?chatId=]`：群昵称。
- `GET /v1/people` 带 `offset|cursor|all|order|tz|tzOffsetMinutes|withGroups|groupsLimit|page` 之一或 `limit>500` 时走全量分页版（days7、addedAt、addScene）；否则与 wave 1 相同。
- `GET /v1/contacts/export|diff|changes|origins`、`/v1/contacts/origin?username=`、`/v1/contacts/{username}/origin`。
- `GET /v1/search`：FTS5 全文索引（进程内查询，不需微信在线）；索引未就绪时退回逐条扫描（`complete:false`），`forceLegacy=1` 走旧扫描；结果里网关自己发到文件传输助手的推送按发送账本 hash 剔除（`gatewaySentExcluded`）。`GET /v1/search/status`。
- `GET /v1/contacts/remark/capabilities[?live=1&username=]`：`live=1` 会打开资料对话框试填再取消，要完整 key、不在暂停中。

其他 POST：`/v1/admin/writes {paused, reason}`（完整 key）、`/v1/jobs`、`/v1/jobs/control`、`/v1/agent/heartbeat`（读 key 即可）、`/v1/contacts/snapshot`（只写网关自己的账本）、`/v1/admin/search/reindex`。

**常驻线程**（`GatewayState.initialize_async` 启动，`main()` 退出时停）：AgentxJobRunner + AgentxWatchdog（写队列、心跳看门狗、每 120 秒 DB 探针）、AgentxEventFeed（源库变化即扫描，最少间隔 2 秒）、AgentxContactsWatcher（每 300 秒快照）、AgentxSearchIndexer（每 30 秒增量）。后台线程调用 worker 不写逐条 INFO 日志，计时放在 `/v1/status.lastHookTiming`。配置开关：`eventsEnabled`、`contactsSnapshotEnabled`、`search.enabled`、`agentxAdmin.watchdogEnabled`。

**语义修正**：群免打扰 = `contact.chat_room_notify == 0`（实测切换验证），个人免打扰 = `flag & 0x200`；wave 1 的 `agentx_reads` 把群的情况写反了，`/v1/people`、`/v1/pins`、`/v1/unreplied` 的 `muted` 从 wave 2 起按新口径。联系人变更账本为此重建基线（旧账本留作 `ledger.sqlite3.pre-wave2-20261027`）。

**发送后的回读**：bridge 自带回读约 8 秒；没找到时网关再用 `agentx_send_readback` 按 hash 找约 7 秒（`sendReadbackExtraSeconds`），找到才算 verified，响应顶层给 `seq/localId/serverId/messageTime/messageShard`。



## 加好友和邀请进群

`POST /v1/contacts/friend-requests`（从聊天里的名片加好友）和 `POST /v1/groups/invite`（邀请进已有的群）默认关闭，要先在 `state/social-limits.json` 里打开开关，并把允许的名片、昵称、群和成员列进去。除了上面的写入闸，它们另有自己的每日上限和间隔。正文里的 `mode`：

- `plan`：只查本机数据库，不碰界面。
- `preflight`：走到最后一屏再取消，不提交。
- `execute`：还要 `confirmation:"USER_COMMAND"` 和 `userCommandSeq`，也就是本人 600 秒内在文件传输助手里手打的 `/加好友 …` 或 `/拉群 …` 那条消息的编号。

`GET` 同一路径加 `?key=` 查结果。微信提示操作频繁时，加好友自动停 24 小时。

## MCP

`app/src/mcp-server.mjs` 提供 `wechat_status`、`wechat_capabilities`、`wechat_self`、联系人/会话/历史/最近消息/附件元数据读取、`wechat_list_groups`、`wechat_group_members` 和幂等文本发送工具 `wechat_send_text`（发到群时要带 `confirmation`，写明谁同意发的）。wave 2 起另有只读工具 `wechat_health`、`wechat_people`、`wechat_pins`、`wechat_unreplied`、`wechat_stats`、`wechat_events`、`wechat_filehelper_commands`、`wechat_group_nicknames`、`wechat_contacts_changes`、`wechat_contact_origin`、`wechat_search`、`wechat_search_status`、`wechat_quota`、`wechat_ops`（界面写不经 MCP 暴露）。在其他电脑上运行 MCP 时，把 `WECHAT_GATEWAY_URL` 指向你自己的隧道地址，并把 `WECHAT_GATEWAY_API_KEY` 配置成 `read-api-key.txt` 中的只读密钥即可复用同一个 API；需要写入时才使用完整 `api-key.txt`。

本机 profile 的历史范围取决于 Windows 微信实际同步和保留的数据；接口会返回 `coverage`，不会把本地快照表述成云端完整历史。

## 解密缓存（2026-10-27）

`wechatauto` 1.1.x 把源库 mtime 以 `%f`（微秒）写进 `.stamp`，却拿原始浮点数比较；NTFS mtime 精确到 100 ns，所以末位不为 0 的分库（当时是 400 MB 级的 `message_1.db`、`message_2.db`）每次打开都整库重新解密（各约 3.5 秒）。`bridge_worker.database()` 现在先按微秒精度比较同样的信号（源库与 WAL 的 mtime/size），未变化就直接打开已解密副本，否则仍走库自己的重建/合并。发送回读只轮询当前写入分库（各分库 `TimeStamp` 表起始时间最新者）。
