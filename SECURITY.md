# Security policy / 安全说明

## 报告漏洞 / Reporting

请使用 GitHub 的 **Report a vulnerability** 私下报告，不要在公开 issue 里贴可利用细节。
Please use GitHub's private **Report a vulnerability** feature; do not post exploit details in public issues.

## 设计约束 / Design constraints

- 网关只允许绑定 `127.0.0.1`。不要把端口 `3211` 转发到局域网、VPN、隧道或公网。如需从另一台电脑访问，请用你自己控制的 SSH 隧道，并只给对方 **只读密钥**。
  The gateway must stay bound to `127.0.0.1`. Never expose port `3211` to a LAN, VPN or the internet. If another machine needs access, use your own SSH tunnel and hand out the **read-only key** only.
- `api-key.txt`（读写）和 `read-api-key.txt`（只读）在首次启动时生成在运行目录里，**不要提交、不要贴到聊天里**。
  `api-key.txt` (read/write) and `read-api-key.txt` (read-only) are generated on first start; never commit or share them.
- 本地微信数据库包含你和他人的私人消息。请像对待聊天记录本身一样保护运行目录。
  The local WeChat databases contain your and other people's private messages; protect the runtime folder accordingly.

## 属于漏洞的情况 / What counts

- 不带密钥或只用只读密钥就能写入（发消息、改备注、拉群等）；
- 绕过回环限制从别的机器访问 API；
- API 响应或日志里泄露密钥、数据库原始内容或本机路径。

Write access without the write key, remote access despite the loopback restriction, or leaking keys / raw DB blobs / local paths through responses or logs.
