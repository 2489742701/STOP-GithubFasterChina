"""路径与常量集中地。

约定：外部 URL、探测域名、并发/超时等可配置项一律来自 ``data/sources.json``，
本文件只保留与本项目身份相关的固定常量和路径推导，不在业务代码里散落硬编码 URL。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_NAME = "GitHub加速助手"
VERSION = "2.7.0"
REPO_SLUG = "2489742701/STOP-GithubFasterChina"
USER_AGENT = f"ghaccel/{VERSION} (+https://github.com/{REPO_SLUG})"

CONFIG_FILE_NAME = "github520_config.json"
BACKUP_DIR_NAME = "backup"
ORIGINAL_BACKUP_NAME = "hosts.original_backup"


def project_root() -> Path:
    """定位仓库根：允许环境变量覆盖，否则向上查找 data/sources.json。"""
    env = os.environ.get("GHACCEL_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data" / "sources.json").exists():
            return parent
    return Path.cwd()


ROOT = project_root()


def _bundled_data_dir() -> Path | None:
    """打包（PyInstaller）后优先使用 exe 同目录的 data/，便于免安装分发。"""
    if getattr(sys, "frozen", False):
        candidate = Path(sys.executable).resolve().parent / "data"
        if (candidate / "sources.json").exists():
            return candidate
    return None


DATA_DIR = _bundled_data_dir() or (ROOT / "data")


def _default_runtime_dir() -> Path:
    """CA 私钥/本地状态等**运行期机密与缓存**的落点：绝不放进仓库（防误提交）。"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "ghaccel"


RUNTIME_DIR = Path(os.environ["GHACCEL_RUNTIME_DIR"]) \
    if os.environ.get("GHACCEL_RUNTIME_DIR") else _default_runtime_dir()

GENERATED_DIR = DATA_DIR / "generated"
SOURCES_FILE = DATA_DIR / "sources.json"
SELFTEST_FILE = DATA_DIR / "selftest.json"

# 由定时任务维护的产物
GENERATED_FILES = {
    "github_hosts": GENERATED_DIR / "github_hosts.txt",
    "steam_hosts": GENERATED_DIR / "steam_hosts.txt",
    "doh": GENERATED_DIR / "doh_servers.json",
    "dns": GENERATED_DIR / "dns_servers.json",
    "report": GENERATED_DIR / "validation_report.json",
    "steam_upstreams": GENERATED_DIR / "steam_upstreams.json",
}

# 写入系统 hosts 时使用的包裹标记：重复应用只替换本段，不碰用户其它内容
BLOCK_START = "# ghaccel:start"
BLOCK_END = "# ghaccel:end"


def system_hosts_path() -> str:
    if os.name == "nt":
        return r"C:\Windows\System32\drivers\etc\hosts"
    return "/etc/hosts"


def load_sources(path: Path | str | None = None) -> dict:
    with open(path or SOURCES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


DEV_ENV_VAR = "GHACCEL_DEV"
DEV_FLAGS = ("--dev", "--debug")


def dev_mode(argv: list[str] | None = None, env: dict | None = None,
             executable: str | None = None) -> bool:
    """开发者模式判定（三入口任一命中）：命令行 --dev/--debug、环境变量 GHACCEL_DEV=1、
    打包 exe 名含 debug。正式版不带这些标记，界面更干净、不显示自动化测试页。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    if any(a in DEV_FLAGS for a in argv):
        return True
    if str(env.get(DEV_ENV_VAR, "")).strip().lower() in ("1", "true", "yes", "on"):
        return True
    if getattr(sys, "frozen", False):
        exe = sys.executable if executable is None else executable
        return "debug" in Path(exe).stem.lower()
    return False


def load_selftest_config(path: Path | str | None = None) -> dict:
    """自动化测试的配置：期望状态码、抽样数量、开关的检查项，全部数据化。"""
    with open(path or SELFTEST_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def releases_api_url(slug: str = REPO_SLUG) -> str:
    return f"https://api.github.com/repos/{slug}/releases/latest"


def releases_page_url(slug: str = REPO_SLUG) -> str:
    return f"https://github.com/{slug}/releases"
