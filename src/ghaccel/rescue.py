"""紧急恢复（安全模式）：把系统从"误改断网"状态拉回可用。

动作（全部可在 data/rescue.json 开关/增删，代码只做通用执行与留痕）：
1. hosts 还原为原始备份（找不到原始备份则取最近一次备份）；
2. 结束常见代理客户端进程；
3. 关闭 Windows 系统代理（Internet Settings 的 ProxyEnable=0）；
4. 活动网卡 DNS 恢复为 DHCP 自动获取；
5. 重置 Winsock + 刷新 DNS 缓存。

每步记录 ok/error，返回报告；非 Windows 平台返回 supported=False，不执行任何破坏性动作。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .config import DATA_DIR, ORIGINAL_BACKUP_NAME
from .hosts_io import backup_dir, system_hosts_path

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:  # 非 Windows
    winreg = None  # type: ignore[assignment]


def load_rescue_config(path: Path | str | None = None) -> dict:
    """默认读 exe 同目录（打包）或仓库根的 data/rescue.json，与 sources.json 同一套路径规则。"""
    target = Path(path) if path else (DATA_DIR / "rescue.json")
    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)


def _is_windows() -> bool:
    return os.name == "nt"


def _exec_win(command: list[str], timeout: float = 60.0) -> tuple[int, str]:
    proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _latest_backup(bdir: Path) -> Path | None:
    backups = sorted(bdir.glob("hosts.backup_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    return backups[0] if backups else None


def _restore_hosts(cfg: dict, hosts_path: str | None, log) -> dict:
    bdir = backup_dir()
    original = bdir / ORIGINAL_BACKUP_NAME
    target = original
    used = "original"
    if not target.exists():
        fallback = None
        if cfg.get("hosts", {}).get("fallback_to_latest_backup", True):
            fallback = _latest_backup(bdir)
        if fallback is not None:
            target, used = fallback, "latest_backup"
    step = {"name": "hosts_restore", "target": str(target), "source": used, "ok": False, "error": None}
    if not target.exists():
        step["error"] = "无原始备份，也无历史备份可回退"
        log(f"[rescue] hosts 未还原: {step['error']}")
        return step
    try:
        import shutil
        hosts_path = hosts_path or system_hosts_path()
        shutil.copy2(hosts_path, bdir / f"hosts.before_rescue_{datetime.now():%Y%m%d_%H%M%S}")
        shutil.copy2(target, hosts_path)
        step["ok"] = True
        log(f"[rescue] hosts 已还原自 {used}: {target}")
    except Exception as exc:  # noqa: BLE001
        step["error"] = repr(exc)
    return step


def _kill_proxies(cfg: dict, exec_fn, log) -> list[dict]:
    results = []
    for entry in cfg.get("proxy_processes", []):
        name = entry["name"]
        code, out = exec_fn(["taskkill", "/F", "/IM", name])
        results.append({"name": name, "label": entry.get("label", ""), "killed": code == 0,
                        "output": out[:200]})
        log(f"[rescue] taskkill {name} -> {code}")
    return results


def _disable_system_proxy(cfg: dict, log) -> dict:
    step = {"name": "system_proxy_off", "ok": False, "error": None}
    sp = cfg.get("system_proxy", {})
    if not sp.get("disable", True):
        step.update(ok=True, error="disabled_by_config")
        return step
    if winreg is None:
        step["error"] = "winreg 不可用"
        return step
    try:
        key_path = sp.get("registry_key",
                          r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        value_name = sp.get("value_name", "ProxyEnable")
        hive, _, sub = key_path.partition("\\")
        root = winreg.HKEY_CURRENT_USER if hive.upper().endswith("HKCU") else winreg.HKEY_LOCAL_MACHINE
        with winreg.CreateKey(root, sub) as key:
            winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, 0)
        step["ok"] = True
        log(f"[rescue] 系统代理已关闭: {key_path}\\{value_name}=0")
    except Exception as exc:  # noqa: BLE001
        step["error"] = repr(exc)
    return step


def _reset_dns(exec_fn, log) -> dict:
    """把在线网卡的 IPv4 DNS 恢复为 DHCP。先用 PowerShell 枚举在线适配器名。"""
    step = {"name": "dns_dhcp", "ok": False, "error": None, "adapters": []}
    code, out = exec_fn([
        "powershell", "-NoProfile", "-Command",
        "Get-NetAdapter | Where-Object Status -eq 'Up' | Select-Object -ExpandProperty Name"])
    names = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
    step["adapters"] = names
    if code != 0 or not names:
        step["error"] = f"无法枚举在线适配器: {out[:120]}"
        return step
    errors = []
    for name in names:
        c, o = exec_fn(["netsh", "interface", "ipv4", "set", "dns", f"name={name}", "dhcp"])
        if c != 0:
            errors.append(f"{name}: {o[:80]}")
    step["ok"] = not errors
    step["error"] = "; ".join(errors) if errors else None
    log(f"[rescue] DNS 恢复 DHCP: {names} errors={errors}")
    return step


def run_rescue(cfg: dict | None = None, *, hosts_path: str | None = None,
               exec_fn=None, log=None) -> dict:
    """执行完整安全模式流程，返回逐项报告。"""
    log = log or logging.getLogger(__name__).info
    exec_fn = exec_fn or _exec_win
    cfg = cfg or load_rescue_config()
    rep: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "supported": _is_windows(),
        "steps": [],
        "proxy_kills": [],
    }
    if not rep["supported"]:
        rep["error"] = "当前平台非 Windows，安全模式动作未执行"
        rep["ok"] = False
        log("[rescue] 非 Windows，跳过")
        return rep

    net_cfg = cfg.get("network", {})
    if cfg.get("hosts", {}).get("restore_original", True):
        rep["steps"].append(_restore_hosts(cfg, hosts_path, log))
    rep["proxy_kills"] = _kill_proxies(cfg, exec_fn, log)
    rep["steps"].append(_disable_system_proxy(cfg, log))
    if net_cfg.get("dns_dhcp", True):
        rep["steps"].append(_reset_dns(exec_fn, log))
    if net_cfg.get("winsock_reset", True):
        code, out = exec_fn(["netsh", "winsock", "reset"])
        rep["steps"].append({"name": "winsock_reset", "ok": code == 0, "output": out[:200],
                             "error": None if code == 0 else f"exit={code}"})
    if net_cfg.get("flush_dns", True):
        code, out = exec_fn(["ipconfig", "/flushdns"])
        rep["steps"].append({"name": "flush_dns", "ok": code == 0, "output": out[:200],
                             "error": None if code == 0 else f"exit={code}"})
    # 代理进程"未在运行"不算失败（taskkill 找不到目标返回非 0）
    rep["ok"] = bool(rep["steps"]) and all(s.get("ok") for s in rep["steps"])
    log(f"[rescue] 完成 ok={rep['ok']} steps={len(rep['steps'])}")
    return rep


def render_text(rep: dict) -> str:
    lines = [f"紧急恢复（安全模式） @ {rep['generated_at']}  支持平台={rep['supported']}"]
    for s in rep.get("steps", []):
        mark = "OK  " if s.get("ok") else "FAIL"
        extra = s.get("error") or s.get("output") or ""
        lines.append(f"  [{mark}] {s['name']}: {extra}")
    if rep.get("proxy_kills"):
        killed = [k["name"] for k in rep["proxy_kills"] if k["killed"]]
        missed = [k["name"] for k in rep["proxy_kills"] if not k["killed"]]
        lines.append(f"  代理进程: 已结束={killed or '无'} 未在运行={missed or '无'}")
    if rep.get("error"):
        lines.append(f"  提示: {rep['error']}")
    return "\n".join(lines) + "\n"
