# 安全策略

## 项目安全边界（先说清楚这个软件做什么）

本工具会在**获得管理员/root 权限**的前提下修改系统 hosts 文件，并可选择结束代理客户端进程、关闭 Windows 系统代理、重置 Winsock。它：

- 不收集任何用户数据，不上报任何遥测；所有网络请求仅用于拉取公开的 hosts/DoH/DNS 数据与连通性验证；
- 所有外部数据源地址列在 `data/sources.json`，可审计；
- 写入 hosts 前必定先备份到 exe 同目录 `backup/`，并可用「恢复原始 hosts」或「紧急恢复」一键还原；
- 紧急恢复的动作清单（进程名、注册表键、网络操作）同样软编码在 `data/rescue.json`，可审查、可增删。
- 「窄隧道（DNS 加速）」会临时把系统 DNS 指向本机解析器（127.0.0.1），仅此一项系统级改动；启用前有强制自检，停用/紧急恢复均可还原。它不转发流量、不设置系统代理、不改路由表。
- 「Steam 地址池」会定时对候选 CDN IP 做 **TCP/TLS 握手与 HEAD 状态行**探测（区分带 SNI / 不带 SNI 两种握手），用于判断「带 SNI 失败、只靠 Host 路由成功」这类阻断指纹。它**不下载内容、不转发流量、不做中间人、不安装任何证书**；本版本不包含常驻反代引擎。全部探测参数（并发、超时、抽样数、可接受状态码、回落策略）在 [`data/sources.json`](data/sources.json) 的 `steam.probe` 中声明。

## 支持的版本

仅 `main` 分支与最新 Release（`v*` 标签）接收安全修复。旧版本（含 `_legacy/GithubFaster.py` 存档的 v2.0）不再维护。

## 报告渠道

请勿在公开 issue 里直接贴令牌等敏感信息。安全漏洞请通过 GitHub Security Advisories（Privately report a security vulnerability）提交；一般问题走 Discussions/Issues。

## 自动化评估

每次 push/PR 与每周一定时运行：CodeQL 静态分析、bandit SAST（结果见 Security → Code scanning）、Dependabot 依赖漏洞告警。CodeQL 通过 [`.github/codeql/codeql-config.yml`](.github/codeql/codeql-config.yml) 限定扫描范围，`_legacy/` 旧存档不参与，避免噪音淹没真实信号。仓库同时启用 secret scanning 与 push protection，防止凭据入库。
