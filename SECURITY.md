# 安全策略

## 支持的版本

| 版本 | 是否接收安全修复 |
|---|---|
| 1.5.x | ✅ |
| < 1.5 | ❌ |

## 报告安全问题

如果发现安全问题（例如本地接口越权、XSS、路径穿越、意外联网、读取凭据或正文、只读绕过），请**不要公开提交含敏感细节的 Issue**。请通过 GitHub 仓库的 Security Advisories（私密漏洞报告）联系维护者，或在 Issue 中仅描述风险类别并请求私下联系。

请在报告中尽量包含：

- 受影响版本与运行方式（`TokenLedger.exe` / `ledger-core.exe` / Python 回退）；
- 复现步骤与预期 / 实际行为；
- 是否涉及真实隐私数据（请先脱敏）。

## 设计边界

- HTTP 服务仅绑定 `127.0.0.1`，并校验 `Host` 头，拒绝非本机来源。
- 页面带严格 CSP、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`，且不加载任何外部资源。
- 运行时不联网、不读凭据 / 正文、不写回源应用目录；TraeWork CN 仅做 16 字节文件头探测；Antigravity 不接入。
- 费用仅为 API 标价参考，不是官方账单。

更多细节见 [PRIVACY_AND_SAFETY.md](PRIVACY_AND_SAFETY.md)。