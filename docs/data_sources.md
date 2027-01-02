# 数据源清单说明（data/*.json）

原则：**新增/替换数据源只改 JSON，不改 Python**。代码里的分支只有通用解析逻辑（hosts 行解析、Steam 段截取、DNS/DoH 探测），不含任何具体域名白名单判断。

## data/steam_proxy.json（Steam 本地反代，可选强档、默认关闭）

`ghaccel steam speed | on | off` 的全部参数：`listen_host` / `listen_port`（默认 127.0.0.1:443）、`timeout_sec`、`max_body_bytes`（请求体读取上限）、`domains[]`（白名单，只代理这些）、`ca_name` / `cert_valid_days`（本机 CA 参数）、`hosts_block_start` / `hosts_block_end`（写入系统 hosts 的自定义标记段，避免与主加速段互相覆盖）、`upstream_source`（预留）、`speed_path`（测速路径）。CA 私钥与证书落在本机运行目录（`config.RUNTIME_DIR`：Windows `%LOCALAPPDATA%\GitHub加速助手`，Linux `~/.config/ghaccel`），**不进仓库**；测速缓存同目录。

## 字段

`hosts`（GitHub 加速）
- `required_domains`：完整性校验清单，拉到的数据缺任一域名则本次 `ok=false`（报告与日志可见）。
- `sources[]`：`id` / `label` / `url` / `mirrors[]`（按顺序回退）/ 可选 `required_domains`。

`steam`
- `start_marker` / `end_marker`：SteamHostSync 源里的段标记；源里没有标记时退化为整文件按 `domains` 过滤。
- `domains[]`：判定"什么算 Steam 条目"的域名表。2027-01-02 依据首轮云端探测取证做过一次清理：`cloud-ops/client-download/cm/content/content1~8` 共 12 个域名在 alidns＋dohpub 双解析下均为权威 NXDOMAIN（`Status=3`，SOA 出自 steampowered.com 权威 NS），已移出列表（证据说明留在 `sources.json` 的 `_domains_pruned_2027-01-02`）。
- `sources[]`：同上。
- `probe`（类 Steam++ 的地址发现，Action 只做这一半）：`enabled` 开关；`doh_endpoints` 参与候选发现的 DoH 端点 id 白名单（留空＝全部）；`concurrency` / `timeout_sec` / `port`；`samples_per_ip` 每候选每态抽样数；`top_k_per_domain` 两个池子各取前 N；`max_candidates_per_domain` 候选总量上限；`per_endpoint_candidates` 每个解析端点的候选限量（防单一解析器挤满候选表——首轮云端产物里 `api.steampowered.com` 的候选全被 alidns 占满，Google/Cloudflare/hosts 源的可用地址被截断在池外）；`sni_modes` 探测态（默认带/不带 SNI 两态）；`accept_status` 可接受状态码区间；`fallback_keep_previous` 全失败时是否沿用上一版（默认 true，保证池子永不为空）。

`doh`
- `probe_domain`：验证时查询的域名。
- `endpoints[]`：`url_template` 中用 `{name}` 占位，验证与 GUI 展示共用。

`dns`
- `probe_domains[]`：对每个 DNS 服务器依次查询这些域。
- `servers[]`：`server` 为 IP。

`verify`
- `concurrency` / `timeout_sec` / `ip_port`：真网验证的并发、超时与 TLS 探测端口。

## 新增一个源

1. 在对应小节加一条 `{"id": ..., "url": ...}`（建议附 `mirrors`，至少一个备用；经验是 GitHub raw 建议配 `https://hub.gitmirror.com/raw.githubusercontent.com/...` 镜像）。
2. 本地验证：`PYTHONPATH=src python -m ghaccel fetch`，检查 `data/generated/validation_report.json` 里该源 `ok=true`。
3. 提交后由定时任务接管；无需改 workflow。

## 读数解读

`validation_report.json` 里的 `summary` 是比率（0~1）：`hosts_reachable_ratio` 只统计源声明了 required 的关键域（每个域取其首个 IP 做 TCP+TLS 证书校验），不是全量域名；`*_ok_ratio` 分别对应 DoH 与 DNS。某项偏低时不代表程序坏，代表**当前网络**下这些节点不可用——这正是要在你自己网络里复验的原因。
