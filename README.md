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

## 调试模式（供本地排查 / agent 汇报）

构建产物有两个 exe：`GithubFaster.exe`（日常用，无控制台）与 **`GithubFaster-Debug.exe`**（带控制台、DEBUG 级日志、写入 exe 同目录 `debug.log`、不自动提权）。GUI 内建「诊断」页：一键快速自检 / 深度验证，报告可**复制或导出 JSON**（`ghaccel-report-*.json`），直接贴给排查方即可。

命令行等价用法：

```bash
ghaccel doctor                 # 人读版：环境/数据新鲜度/源站可达性/DoH/DNS 抽样
ghaccel doctor --deep          # 追加完整真网验证（IP+TLS、全部 DoH/DNS）
ghaccel doctor --json --output report.json   # 机器可读报告，供 agent 汇报
```

报告包含：OS/主机/Python/是否管理员、五份产物的存在性与年龄、各数据源 HTTP 可达性、DoH 与 DNS 抽样解析结果、最近一次完整验证的 summary。任何一项失败都会原样写出原因（如 `URLError(gaierror(...))`），不做粉饰。

## 开发（本地只做测试）

```bash
pip install -e ".[dev]"
pytest -q                # 18 项单元测试，全部离线（网络与验证均打桩）
python -m compileall src scripts
```

打包与回归门禁都在云端：[build.yml](.github/workflows/build.yml) 在 push/PR 跑 pytest 与语法门禁，push main 或手动触发时在 `windows-latest` 用 PyInstaller 打出单文件 exe 并上传 artifact；打 `v*` 标签时自动发 Release。本地不保留任何二进制（旧版 v2.0 的源码存档在 `_legacy/GithubFaster.py`）。

## 许可

MIT，见 [LICENSE](LICENSE)。
