# 优化说明（optimized fork）

本仓库是 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
（MIT）的复刻优化版，保留原 LICENSE 与作者署名。优化来自 2026-12-11
现网部署的实际故障复盘，全部保持 CLI 与数据格式向后兼容，
`ilink.py` 仍是单文件（现网以单独拷贝方式运行）。

## 优化清单

### 已验证修复吸收（现网已跑通，整理成正式代码）

| 优化 | 解决的实际故障 | 改动文件 |
|---|---|---|
| 审计日志结构化：`IlinkHTTPError` 带 step/status/x-error-message/响应体摘要，审计行新增 `failure_class/step/status` | 发图裸 HTTP 500 时审计只有异常类型名，分不清 getuploadurl / CDN 上传 / sendmessage 哪一步挂 | `ilink.py` |
| 文件互传胶水入仓：入站归档（去重、大小上限、文本预览）、出站发送（owner 校验、格式路由、5 分钟去重、reply→proactive 兜底、venv python 自动发现） | 原仓库只有协议层，worker 无法安全收发文件 | `tools/bridge_media_inbound.py`、`tools/bridge_media_send.py` |
| hook 示例修复：`export ILINK_DATA_DIR` + venv python 发现 + 入站媒体 enrich + 每日 prune | hook 忘 export 数据目录 → poll 找不到 session.json 误报 token 过期、rescan 标记锁死；系统 python3 无 cryptography → 入站 AES 解密失败 | `examples/muse-hook/ilink-watch.sh` |

### 新优化

| 优化 | 解决的实际故障 | 改动文件 |
|---|---|---|
| 失败分类 `classify_send_failure`：`cdn_5xx / prepare_failed / context_stale / token_expired / network / app_error / crypto_missing`，失败输出带 `ADVICE:` | 500、ret=-2、token 过期混在一起，值班时无法判断该等、该换通道还是该重扫码 | `ilink.py` |
| 媒体发送节流：跨进程最小间隔（默认 3s，`ILINK_MEDIA_MIN_INTERVAL_SEC`） | 3 分钟连发近 10 张图后 CDN 持续 500（跨境/限流） | `ilink.py` |
| CDN 上传退避重试：5/15/45s、最多 3 次，只重试上传步（新 filekey、未投递，不会重复）；sendmessage 永不盲重试 | 间歇 500 一次失败即丢图；盲重试 sendmessage 有重复投递风险 | `ilink.py` |
| context_token 新鲜度：<10min fresh、≥13min stale；stale 时 proactive 直接走 tokenless，不烧注定 ret=-2 的一轮，审计记 `ctx_stale_skip` | context_token 约 13 分钟过期，每次先撞 prepare failed 再重试 | `ilink.py` |
| QR 实时刷新：每次 fetch 落时间戳文件 `qrcode-<epoch>.png` 并同步覆盖稳定名，输出 `QR_FETCHED_AT/QR_VALID_HINT_SEC:120` | 服务端约 2 分钟换码，固定 qrcode.png 只写一次被反复发过期码 | `ilink.py` |
| 送达三态：`delivery-status` 命令输出 JSON，`server_ok_pending_echo / delivered_echo_confirmed / unknown_no_echo`；echo 确认也落审计 | 服务端回执 ok 被误报成手机已送达（no_echo 实际未确认） | `ilink.py` |
| 长消息分段：`send/proactive --segment`，约 1500 字/段（段落/句界切分）、段间默认 4s、逐段确认、失败报段号停发、每段独立幂等 key | 长简报整篇硬发易失败且无法定位断点 | `ilink.py` |
| 环境自检：preflight 增加 ILINK_DATA_DIR / session 文件存在性 / 解释器路径警告；cryptography 缺失抛 `CRYPTOGRAPHY_MISSING` 明确报错 | 环境问题伪装成 token 过期，排查绕远路 | `ilink.py` |

### 不做及原因

- 不改协议/不换 CDN：500 是腾讯 CDN 跨境与限流，本地只能节流退避，根治不在客户端。
- 不自动重发 no_echo 消息：可能已送达，重发即重复；只如实报告三态。
- 不做分段上传：协议要求整文件一次 POST，100MB 上限维持原样。
- 出站语音维持原样：通道静默丢弃，上游已注明。

## 测试

- 上游测试 295 个 + 新增 `tests/test_hardening.py` 18 个 = **313 个全过**
  （离线，网络全 mock，不连真实微信）。
- 运行：`ILINK_DATA_DIR=$(mktemp -d) .venv/bin/python -m unittest discover -s tests`

## 部署切换（将来切现网时）

1. 备份现网：`cp ~/wechat-ilink-data/ilink.py ~/wechat-ilink-data/ilink.py.bak-<日期>`
   （hook 脚本同样备份）。
2. 拷贝优化版 `ilink.py` 到数据目录（单文件，无新依赖；
   `tools/` 胶水与 hook 示例按需同步，胶水路径已做通用发现）。
3. 离线验证：`preflight` 看 ILINK_DATA_DIR/session/解释器三行；
   `health --offline`；`delivery-status`。
4. 观察一个轮询周期与一次真实收发，查 `send_audit.jsonl`
   新字段是否正常落行。
5. 回退：把备份的 `ilink.py.bak-<日期>` 拷回即可，数据格式未变，
   无需迁移；新增的 `media_throttle.json` 可留可删。

## 未做事项

- GitHub fork/推送：连接器 App 无 fork/建仓权限（403），
  需仓库主在网页端 fork 或调整 App 安装范围后，再推 `optimized` 分支。
- 现网切换未执行（按要求不动运行中的桥）。
