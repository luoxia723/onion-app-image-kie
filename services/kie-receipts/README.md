# KIE 回执中继

已部署服务的健康检查为 [health](https://onion-receipts-8825fe78.haihai-ai.workers.dev/health)。工作台默认只在 KIE 官方接口上使用此服务。通过本机环境变量 `ONION_KIE_RECEIPT_SERVICE` 可指定独立 HTTPS 域名，空值关闭。不要把 URL 填到生图接口或素材上传接口。

- 客户端为每次创建生成独立 256 位随机凭据，向 /v1/ticket 提供其 SHA-256 摘要。签发的回调 URL 只允许写入候选任务号，不能用于读取回执。签名有效期 24 小时。
- KIE 将通知发送至 /v1/callback/… 。Worker 读取 data.taskId，忽略通知里的提示词、状态和下载地址。KV 只保存摘要与任务号，写入 24 小时后过期。没有按账号列出数据的接口。不要记录请求正文与完整回调 URL。
- 工作台在 /v1/lookup 通过 HTTPS 发送本次凭据与票据。Worker 校验后返回候选编号。工作台再通过原 KIE 账号核验提交参数。KV 跨区域同步可能有短暂延迟，空结果只继续等待。
- TICKET_KEY 是 Worker 专用随机签名密钥。不得将它放进客户端。可选的 KIE_WEBHOOK_HMAC_KEY 仅用于核验 [KIE 官方通知签名](https://docs.kie.ai/common-api/webhook-verification)。未配置时按短期回调地址和工作台端任务详情校验处理，不能把收到的通知直接视为由 KIE 签名。不要在 Worker 上配置生图 Key。

## 运维

首次独立部署时，使用自己的 Worker 名、KV 命名空间与限速命名空间，按示例配置绑定 RECEIPTS 和 LIMITS。用 Wrangler 秘密配置上传 TICKET_KEY，建议至少 32 个随机字节。更新现有部署时保持密钥与命名空间不变，以免在途回执失效。源码包不含部署凭据。不要将运行中的生产密钥写进源码或截图。仅在配置了对应官方 Webhook HMAC 时同步设置可选密钥。

本地可执行 `node --test tests_frontend/kie-receipts.test.cjs`。线上健康页只验证运行绑定，不能说明某个 KIE 模型已发送正式回调。
