# 验证网络口径：云端 vs 你自己的网络

同一份验证代码（`src/ghaccel/verify.py`）可以在三种地方跑，结论归属于运行它的那个网络：

| 方式 | 命令 / 入口 | 结论代表谁的网络 | 是否自动 |
| --- | --- | --- | --- |
| 定时任务（默认） | Actions `refresh-data`（cron 每 4h） | GitHub 云端 runner 网络 | 自动提交数据 |
| 手动真网验证 | Actions `refresh-data` → Run workflow → 选 `self-hosted-win` | **你家 / 你机器的网络** | 手动触发，自动提交 |
| 本地复验 | `ghaccel verify`（CLI）或 GUI「运行诊断」 | 当前电脑网络 | 手动 |

## 部署 self-hosted runner（Windows）

前提：机器常开、能访问 GitHub。令牌从仓库 Settings → Actions → Runners → New self-hosted runner 复制（有效期 24h；也可用仅本仓库权限的 fine-grained PAT）。

```powershell
./scripts/setup_selfhosted_runner.ps1 -Token <registration-token> -Label self-hosted-win
```

脚本会下载 runner、以 Windows 服务常驻并注册到本仓库。装好后 Actions 页面能看到在线。之后在 `refresh-data` 页面手动运行、runner 选 `self-hosted-win`，验证与提交就在你家网络完成；报告里的 `environment.hostname/os` 会如实标注执行环境。

## 常见问题

- 定时任务一直用云端？默认如此（保证不断更）。想让每次定时都走你家网络，把 `.github/workflows/refresh.yml` 里 `runs-on` 改成 `self-hosted-win` 即可，代价是你机器关机时任务会失败。
- fork 仓库不会触发 schedule：GitHub 对 fork 的定时 workflow 默认不运行；本仓库是独立仓库，无此问题。
- 仓库设置需允许 workflow 写权限：Settings → Actions → General → Workflow permissions 选 “Read and write permissions”（本仓库 workflow 顶部已声明 `permissions: contents: write`）。
