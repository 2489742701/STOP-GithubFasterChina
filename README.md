# GitHub加速助手（STOP-GithubFasterChina）

把「GitHub / Steam 访问加速」重做了一条可验证的数据管线：**定时从公开源拉取干净的 IP、DoH 端点与公共 DNS，在当前网络里真网验证，有变化就自动提交回仓库**。图形客户端只负责使用这些数据（备份 → 写入 hosts → 恢复），构建也全部在云端 Actions 完成。

[![build](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/build.yml/badge.svg)](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/build.yml)
[![security](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/security.yml/badge.svg)](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/security.yml)
[![refresh-data](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/refresh.yml/badge.svg)](https://github.com/2489742701/STOP-GithubFasterChina/actions/workflows/refresh.yml)

仓库地址：<https://github.com/2489742701/STOP-GithubFasterChina>

## 数据是怎么来的

1. 外部数据一律声明在 [`data/sources.json`](data/sources.json)（源站 URL、镜像、解析标记、必需域名、DoH/DNS 清单），代码只做通用解析，不硬编码源地址。
2. [refresh-data](.github/workflows/refresh.yml) 定时任务默认每 4 小时运行一次：`ghaccel fetch` 拉取并验证，然后 `scripts/commit_data.py` 把 `data/generated/` 的变更提交回 main。频率改 2 小时只需把 cron 改为 `0 */2 * * *`。
3. 验证口径是「在哪跑就代表哪个网络」：定时任务默认用云端 runner；需要严格代表**你家网络**的结论时，用手动触发并选择 `self-hosted-win`（在你自己机器上装 runner，见 [docs/runner.md](docs/runner.md)），或在本地跑 `ghaccel verify` / GUI 的「运行诊断」。

产物（每次刷新都会更新，可查阅验证读数）：

| 文件 | 含义 |
| --- | --- |
| `data/generated/github_hosts.txt` | 干净 IP 的 GitHub hosts 段（含来源与时间注释） |
| `data/generated/steam_hosts.txt` | Steam hosts 段（真网验证过的 IP 优先） |
| `data/generated/steam_upstreams.json` | Steam 地址池：候选 IP 的 SNI 两态探测读数 + 选出的 hosts/upstreams（类 Steam++ 的地址发现） |
| `data/generated/doh_servers.json` | DoH 端点清单 + 本次可用性/延迟/解析结果 |
| `data/generated/dns_servers.json` | 公共 DNS 清单 + 每个服务器对各探测域的解析结果 |
| `data/generated/validation_report.json` | 完整验证报告（环境、逐项结果、可达率） |

## 使用

方式一（推荐）：从 [Releases](../../releases) 下载 `GithubFaster.exe` 与 `GithubFaster-Debug.exe`（Windows 单文件），把 `data/` 目录与 exe 放在同一目录后运行。日常用正式版，排查用调试版（见下节）。GUI 会显示验证读数，「应用到系统 hosts」只会替换 `# ghaccel:start/end` 之间的段落，不动你手写的条目。

每次 push 到 main 也会在云端产出同名最新 artifact（含两个 exe 与 `data/`），在本仓库 Actions 页面点开对应 `build` run，在 Artifacts 区直接下载即可（命令行等价：`gh run download <run-id> -n GithubFaster.exe`）。artifact 保留期默认 90 天；需要长期稳定地址时打 `v*` 标签发 Release。

方式二（命令行 / 服务器）：

```bash
pip install -e .
ghaccel status          # 查看系统 hosts 与数据状态
ghaccel fetch           # 拉取并验证（本地也会跑真网验证）
ghaccel apply --dry-run # 预览将要写入的 hosts 段落
ghaccel apply           # 备份后写入系统 hosts（需管理员/root）
ghaccel restore --list  # 查看备份
ghaccel dns status       # 窄隧道状态（DNS/IP 定向加速）
ghaccel dns on           # 启用：先自检解析器，通过后侧系统 DNS 指向本机；Ctrl+C 停用还原
ghaccel steam speed      # Steam 反代测速（状态码/内容长度/延迟）
ghaccel steam on         # Steam 本地反代（hosts 指本机 + TLS 终止转发）；Ctrl+C 停止并还原
```

## hosts 备份与一键还原

写入系统 hosts 之前，程序必然先把当前 hosts 复制到 exe 同目录的 `backup/`（文件名带时间戳），并可记住「安装前原始 hosts」；GUI 顶部有「打开备份目录」，随时可人工取用。命令行：

```bash
ghaccel apply           # 先自动备份，再写入 hosts
ghaccel restore --list  # 列出所有备份与「原始 hosts」
ghaccel restore         # 从备份列表里选一份还原
```

还原同样走原子写（临时文件 + 替换），不会写一半掉链子。

## 紧急恢复（安全模式）

网络被改断时（代理把全局搞挂、DNS 回不来、hosts 写坏），需要一键回到「能上网的安全状态」。GUI 顶栏有 **⚠ 紧急恢复** 按钮（红色），命令行等价 `ghaccel rescue`。它按固定顺序做四件事：

1. **hosts 还原**——优先恢复「安装前原始 hosts」；没有则回退最近一次备份；动文件前还会留一份 `hosts.before_rescue_*` 现场副本。
2. **关闭全部代理进程**——taskkill 常见客户端（clash / mihomo / verge / cfw / sing-box / xray / v2ray 系 / nekoray / hysteria2 / ssr 等）。
3. **关 Windows 系统代理**——注册表 `HKCU\...\Internet Settings` 的 `ProxyEnable=0`。
4. **网络复位**——把所有在线网卡的 IPv4 DNS 改回 DHCP、`netsh winsock reset`、`ipconfig /flushdns`。

动作清单不是硬编码在代码里：进程名、注册表键、命令全部写在 [`data/rescue.json`](data/rescue.json)，增删客户端只需改这个 JSON。执行结果逐项 OK/FAIL 展示（代理进程「没在跑」不算失败）；非 Windows 下是安全空操作，不会乱改东西。需管理员权限。

## 窄隧道（DNS/IP 定向加速）

不做全局代理（也不做 TUN）——那条路容易把整台机器的流量劫走、出问题时难收场。这里的「隧道」只做 **DNS 解析层的定向**：

- GUI 新页「**🌐 DNS 加速**」（正式版也有），命令行 `ghaccel dns status | on | off`；
- 启用后本机起一个 UDP 解析器（默认 `udp://127.0.0.1:53`，见 [`data/dns_boost.json`](data/dns_boost.json)），**GitHub / Steam 域名直接应答「已验证干净 IP」**（固定表来自 `data/generated/`，即云端 Action 真网验证后的产物），其余域名用同样经过验证的公共 DNS 递归解析；
- 然后把在线网卡的系统 DNS 指向 `127.0.0.1`。**安全顺序：先把解析器跑起来并自检（`self_test_domains` 必须全部解析成功）才动系统 DNS**；任何一步失败都不改设置，所以不会出现「切了 DNS 但解析器不可用」的断网窗口；
- 停用时按启用前的备份原样恢复（DHCP 或静态地址列表），并停掉解析器；与「⚠ 紧急恢复」互补（后者会把 DNS 一并拉回 DHCP）。

配置（上游 DNS、端口、自检域名、额外固定域名）全在 `data/dns_boost.json`。如实说明边界：Windows 没有「按进程指定 DNS」的原生能力，所以它影响的是系统 DNS 指向（只改解析结果，不改路由）；「只对 GitHub/Steam 生效」是通过**只有这些域名返回干净 IP** 实现的。Steam 主加速仍由 hosts 段承担（见上）。

## Steam 地址池（类 Steam++：只做地址发现）

参考 [Steam++（Watt Toolkit）](https://steampp.net/) 的思路，但**不照搬它的反代引擎**——那需要常驻本地代理 + 自签根证书做中间人，风险与成本都高一档。这里只做 Action 擅长的这一半：**定时发现、探测、筛选并发布干净地址**，本地按需消费。

每次 `ghaccel fetch`（含定时任务）多做一步：

1. **候选发现**——用多个 DoH 端点解析仍存活的 Steam 域名（首轮云端实测后剔除了 12 个权威 NXDOMAIN 死域，见 [`data/sources.json`](data/sources.json) 的 `_domains_pruned_2027-01-02`），与 hosts 源给出的 IP 取并集；
2. **两态探测**——同一候选 IP 分别以「带 SNI」「不带 SNI」做 TLS 握手，再发 HEAD（带 Host 头）读状态码；握手通且状态码落在可接受区间才算可用；
3. **选优**——产出两个池子：`selected_hosts`（正常带 SNI 直连，用于 hosts/窄隧道固定表）与 `selected_upstreams`（只靠 Host 路由、可剥 SNI，留给未来的本地反代或本地二次测速），各自按延迟取前 N；
4. **阻断指纹**——某候选若「带 SNI 失败、不带 SNI 成功」，该域标记 `sni_blocking_suspected`：这正是 SNI 层阻断的特征信号，也是判断「需不需要上本地反代」的实证依据；
5. **保底**——某域全部候选失败时沿用上一版选择（`fallback: true`），**永不把池子清空**。

产物 `data/generated/steam_upstreams.json`（schema `ghaccel.steam_upstreams.v1`）带环境字段，读数属于跑它的那个网络。消费路径：已验证 IP 会排在 `steam_hosts.txt` 前面（hosts 每域只取首个），并被窄隧道固定表优先采用（`load_pinned_from_generated` 优先级：地址池 > github_hosts > steam_hosts）。

两个如实提醒：Action 出口 IP 测出的最优 IP 未必是你家网络的最优 IP，需要严格代表你家时用手动触发的 `self-hosted-win` 或本地跑 `ghaccel fetch`；如果 `sni_blocking_suspected` 真的出现，才值得进入下一阶段——本地小型反代（白名单 + 动态证书），那是独立一段工程，本版本未实现。探测本身只握手 + 读状态行，不下载内容、不装证书（详见 [SECURITY.md](SECURITY.md)）。所有参数在 [`data/sources.json`](data/sources.json) 的 `steam.probe`：关掉它只需 `"enabled": false`。

## Steam 本地反代（类 Steam++，可选强档）

上面那半是「找到干净地址」，这半是「把连接真的接管过来」——Steam++ 的核心机制，用标准库 + `openssl` 命令行实现，默认关闭、显式开启：

```bash
ghaccel steam speed                    # 先测速：列出每域候选 IP 的状态码/内容长度/延迟
ghaccel steam on                       # 注入 hosts（指向 127.0.0.1）+ 起本地 TLS 监听；Ctrl+C 停止并还原
ghaccel steam off                      # 立刻移除注入段
```

GUI 里也有对应页「**🛡 Steam 代理**」：测速（逐候选 GET，列出状态码/内容长度/延迟与最优 IP）、一键启用（CA→hosts→监听）、一键停用还原；状态行实时显示运行状态、hosts 段与 CA 就绪情况。

工作原理：白名单域名的 hosts 条目指向本机后，本程序在 `127.0.0.1:443` 做 TLS 服务器，用**本机生成的 CA** 为每个域名签发证书完成握手；终止 TLS 后按 **Host** 选一个干净 IP 建上游连接，且**不发送 SNI**（绕开 SNI 层阻断），再把响应原样写回。上游选择优先用上次 `steam speed` 选出的最优 IP，其余候选依次兜底。

沙盒实测（2027-01-02）：经反代访问 `https://steamcommunity.com/` 连续三次返回 **HTTP 200、约 44.8KB 的真实 Steam Community 页面**，TTFB 1.5–2.8s（沙盒网络路径）。

必须先说清楚的边界：CA 私钥只落在本机运行目录（**不进仓库**）；浏览器不报警需要系统信任该 CA（`steam on` 在 Windows 管理员下会尝试导入根存储，其他情况程序会打印手工导入指引；测试用 `curl -k` 可跳过）。v1 只代理 HTTP/1.1 请求，**不支持 WebSocket 透传**（社区聊天这类 WS 功能会失败）；只代理白名单域名，其他流量不碰。配置全在 [`data/steam_proxy.json`](data/steam_proxy.json)。

## 调试模式（供本地排查 / agent 汇报）

构建产物有两个 exe：`GithubFaster.exe`（日常用，无控制台）与 **`GithubFaster-Debug.exe`**（带控制台、DEBUG 级日志、写入 exe 同目录 `debug.log`、不自动提权）。GUI 内建「诊断」页：一键快速自检 / 深度验证，报告可**复制或导出 JSON**（`ghaccel-report-*.json`），直接贴给排查方即可。

命令行等价用法：

```bash
ghaccel doctor                 # 人读版：环境/数据新鲜度/源站可达性/DoH/DNS 抽样
ghaccel doctor --deep          # 追加完整真网验证（IP+TLS、全部 DoH/DNS）
ghaccel doctor --json --output report.json   # 机器可读报告，供 agent 汇报
```

报告包含：OS/主机/Python/是否管理员、五份产物的存在性与年龄、各数据源 HTTP 可达性、DoH 与 DNS 抽样解析结果、最近一次完整验证的 summary。任何一项失败都会原样写出原因（如 `URLError(gaierror(...))`），不做粉饰。

## 两个运行模式：正式版 / 开发者模式

同一个程序，按启动方式区分（三入口任一命中即开发者模式）：

| 模式 | 如何进入 | 界面差异 |
| --- | --- | --- |
| 正式版 | 直接运行 `GithubFaster.exe`（Windows 下自动请求管理员权限） | 标题带「[正式版]」，页签只有 GitHub / Steam / 网络工具 / 诊断 / 关于 |
| 开发者模式 | 运行 `GithubFaster-Debug.exe`，或 `--dev` / `--debug` 参数，或环境变量 `GHACCEL_DEV=1` | 标题带「[开发者模式]」+ 顶栏紫色模式徒章，额外多一个「🧪 开始测试」页 |

## 一键自动化测试（开发者模式）

点「**▶ 开始测试**」（可勾选「追加完整真网验证」），十项检查一次跑完并打印报告，正好覆盖排查时最常问的四件事：

1. **能不能正常使用**——操作系统/权限/运行环境；
2. **能不能拿到数据**——逐个声明源真实取数、解析条目数与必需域名校验；
3. **状态码是不是 200**——每个 URL 逐条列出 HTTP 状态码、跳转链、耗时；非预期状态码单列；
4. **有哪些报错**——报告末尾汇总全部错误原文，直接定位。

报告可「复制文本报告 / 复制 JSON / 导出…」，粘贴给维护者即可；JSON 的 schema 固定为 `ghaccel.selftest.v1`，结构稳定、字段可解析。命令行等价（无 GUI / 服务器场景）：

```bash
ghaccel selftest            # 人读报告
ghaccel selftest --json     # 机器可读 JSON
ghaccel selftest --json --output report.json
ghaccel selftest --deep     # 追加完整真网验证（较慢）
```

测试清单、期望状态码、抽样数量、是否演练 hosts 写入全部软编码在 [`data/selftest.json`](data/selftest.json)：关掉某项检查、改抽样数、放宽状态码范围，都只改这个文件不动代码。hosts 写入演练默认在临时目录进行（`mode: dry_run`），绝不碰真实系统 hosts。

## 怎么测试（拉到仓库后）

拿到代码或 exe 后，按你想测的深度选一条：

1. **最快**——双击 `GithubFaster-Debug.exe`（开发者模式），点「**🧪 开始测试**」→ 等它跑完十项 → 「复制文本报告」，把整段发给维护者/agent。报告里逐条有状态码、取数结果和报错原文。
2. **命令行**——解压/克隆后 `pip install -e .`，然后 `ghaccel selftest --json --output report.json`（无 GUI 环境同样适用）。退出码 0 = 无失败项。
3. **代码级回归**——`pytest -q`（69 项离线单元测试，不触网）；云端每次 push/PR 自动跑同一套，并额外做 Windows 双 exe 打包与 CodeQL/bandit 扫描，结论看顶部徽章或 Actions 页。

一句话判据：**「开始测试」结论行显示 `OK（无失败项）` 即全通**；出现 FAIL/WARN 时，报告末尾「报错信息汇总」直接给出定位原文。

## 开发（本地只做测试）

```bash
pip install -e ".[dev]"
pytest -q                # 69 项单元测试，全部离线（网络/平台/注册表均打桩）
python -m compileall src scripts
```

打包与回归门禁都在云端：[build.yml](.github/workflows/build.yml) 在 push/PR 跑 pytest 与语法门禁，push main 或手动触发时在 `windows-latest` 用 PyInstaller 打出单文件 exe 并上传 artifact；打 `v*` 标签时自动发 Release。本地不保留任何二进制（旧版 v2.0 的源码存档在 `_legacy/GithubFaster.py`）。

## 安全评估（GitHub 原生）

「代码安全性」可以直接由 GitHub 托管评估，本仓库已配好三层自动化，结果都汇总在仓库 **Security** 标签页：

- **CodeQL**（静态分析，含 `security-and-quality` 查询集）：每次 push/PR 与每周一自动跑，SARIF 结果进 Code scanning alerts。
- **bandit**（Python SAST）：同样每次 push/PR 跑，扫描结果以 SARIF 上传，与 CodeQL 并排展示。
- **Dependabot**：每周检查 `pip` 依赖与 GitHub Actions 的已知漏洞并自动开修复 PR（[.github/dependabot.yml](.github/dependabot.yml)）。

另有仓库级开关：secret scanning / push protection 用于拦截误提交的凭据，可在 Settings → Code security 查看（公开库默认策略见 [SECURITY.md](SECURITY.md)）。

需要说清边界：CI 里的 pytest、CodeQL、bandit 回答的是「代码写得对不对、有没有常见漏洞」；而 hosts 写入、紧急恢复是否真的把网络救回来，属于**功能行为**，只能在 Windows 真机上验证——云端 build 只保证打包与语法门禁通过，实机回归仍是验收的最后一步。

## 许可

MIT，见 [LICENSE](LICENSE)。
