# GitHub加速助手（STOP-GithubFasterChina）

把「GitHub / Steam 访问加速」重做了一条可验证的数据管线：**定时从公开源拉取干净的 IP、DoH 端点与公共 DNS，在当前网络里真网验证，有变化就自动提交回仓库**。图形客户端只负责使用这些数据（备份 → 写入 hosts → 恢复），构建也全部在云端 Actions 完成。

## 数据是怎么来的

1. 外部数据一律声明在 [`data/sources.json`](data/sources.json)（源站 URL、镜像、解析标记、必需域名、DoH/DNS 清单），代码只做通用解析，不硬编码源地址。
2. [refresh-data](.github/workflows/refresh.yml) 定时任务默认每 4 小时运行一次：`ghaccel fetch` 拉取并验证，然后 `scripts/commit_data.py` 把 `data/generated/` 的变更提交回 main。频率改 2 小时只需把 cron 改为 `0 */2 * * *`。
3. 验证口径是「在哪跑就代表哪个网络」：定时任务默认用云端 runner；需要严格代表**你家网络**的结论时，用手动触发并选择 `self-hosted-win`（在你自己机器上装 runner，见 [docs/runner.md](docs/runner.md)），或在本地跑 `ghaccel verify` / GUI 的「运行诊断」。

产物（每次刷新都会更新，可查阅验证读数）：

| 文件 | 含义 |
| --- | --- |
| `data/generated/github_hosts.txt` | 干净 IP 的 GitHub hosts 段（含来源与时间注释） |
| `data/generated/steam_hosts.txt` | Steam hosts 段 |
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

## 开发（本地只做测试）

```bash
pip install -e ".[dev]"
pytest -q                # 34 项单元测试，全部离线（网络/平台/注册表均打桩）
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
