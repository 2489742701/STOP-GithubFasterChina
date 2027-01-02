"""窄隧道（DNS/IP 定向加速）：启用、停用、状态与还原。

机制：本地解析器（dns_server.LocalResolver）+ 系统 DNS 指向 127.0.0.1。
**安全顺序**：先把解析器跑起来并自检（self_test_domains 全部有解析结果），
自检通过才改系统 DNS；任何一步失败都不动系统设置——避免出现"切了 DNS 但
解析器不可用"的断网窗口。停用时按备份原样恢复（DHCP 或静态地址列表）。

不做的事：不转发 TCP/UDP 流量、不设置系统代理、不使用全局/TUN 模式。
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .dns_server import LocalResolver, load_pinned_from_generated

log = logging.getLogger(__name__)

_runtime: dict = {"resolver": None}


def load_config(path=None) -> dict:
    target = Path(path) if path else (config.DATA_DIR / "dns_boost.json")
    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)


def _state_path(cfg=None, runtime_dir=None):
    cfg = cfg or load_config()
    base = Path(runtime_dir) if runtime_dir else config.runtime_base()
    return base / cfg.get("state_file", "dns_boost_state.json")


def _backup_path(cfg=None, runtime_dir=None):
    cfg = cfg or load_config()
    base = Path(runtime_dir) if runtime_dir else config.runtime_base()
    return base / cfg.get("dns_backup_file", "dns_boost_backup.json")


def is_windows() -> bool:
    import os
    return os.name == "nt"


# --------------------------------------------------------------- 系统 DNS 读写
def _exec(command, timeout=30):
    try:
        result = subprocess.run(list(command), capture_output=True, text=True,
                                timeout=timeout, encoding="utf-8", errors="replace")
        return result.returncode, result.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return -1, repr(exc)


def _online_adapters(exec_fn) -> list[str]:
    code, out = exec_fn([
        "powershell", "-NoProfile", "-Command",
        "Get-NetAdapter | Where-Object Status -eq 'Up' | Select-Object -ExpandProperty Name"])
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


def _show_dns(exec_fn, nic: str) -> tuple[bool, list[str]]:
    """读回网卡当前 DNS；返回 (is_dhcp, [地址...])。"""
    code, out = exec_fn(["netsh", "interface", "ipv4", "show", "dnsservers", f"name={nic}"])
    if code != 0:
        return False, []
    text = out.lower()
    if "dhcp" in text:
        return True, []
    addrs = []
    for line in out.splitlines():
        line = line.strip()
        if line and all(part.isdigit() for part in line.replace(".", "").split()):
            if line.count(".") == 3 and " " not in line:
                addrs.append(line)
    return False, addrs


def backup_dns(exec_fn=None, *, cfg=None, runtime_dir=None) -> dict:
    exec_fn = exec_fn or _exec
    cfg = cfg or load_config()
    names = _online_adapters(exec_fn)
    backup = {}
    for nic in names:
        is_dhcp, addrs = _show_dns(exec_fn, nic)
        backup[nic] = "dhcp" if is_dhcp else addrs
    path = _backup_path(cfg, runtime_dir)
    payload = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "adapters": backup}
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("[dns-boost] 备份写入失败 %s: %r", path, exc)
    return payload


def _apply_dns(exec_fn, nic: str, mode: str, addrs=None) -> tuple[int, str]:
    if mode == "dhcp":
        return exec_fn(["netsh", "interface", "ipv4", "set", "dns", f"name={nic}", "dhcp"])
    code, out = exec_fn(["netsh", "interface", "ipv4", "set", "dns",
                         f"name={nic}", "static", addrs[0]])
    if code == 0 and len(addrs) > 1:
        for addr in addrs[1:]:
            code, out = exec_fn(["netsh", "interface", "ipv4", "add", "dns",
                                 f"name={nic}", addr])
    return code, out


# --------------------------------------------------------------- 启停
def status(*, cfg=None, runtime_dir=None) -> dict:
    cfg = cfg or load_config()
    state_path = _state_path(cfg, runtime_dir)
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
    resolver = _runtime.get("resolver")
    enabled = bool(state.get("enabled")) and (resolver is None or resolver.is_alive())
    return {
        "supported": is_windows(),
        "enabled": enabled,
        "listen": cfg.get("listen", {}),
        "pinned_count": len(load_pinned_from_generated()) + len(cfg.get("extra_pinned", {})),
        "upstream_dns": cfg.get("upstream_dns", []),
        "backup_exists": _backup_path(cfg, runtime_dir).exists(),
        "state": state,
    }


def enable(*, exec_fn=None, resolver=None, cfg=None, runtime_dir=None, log_fn=None,
           generated_dir=None) -> dict:
    """启动窄隧道。先起解析器并自检，通过后改系统 DNS；返回逐项报告。"""
    log_fn = log_fn or log.info
    cfg = cfg or load_config()
    exec_fn = exec_fn or _exec
    rep = {"ok": False, "steps": [], "error": None}

    if not is_windows():
        rep["error"] = "仅 Windows 支持修改系统 DNS（非 Windows 下解析器仍可独立运行/测试）"
        log_fn("[dns-boost] 跳过: %s", rep["error"])
        return rep

    pinned = load_pinned_from_generated(generated_dir)
    pinned.update(cfg.get("extra_pinned", {}))
    listen = cfg.get("listen", {})
    res = resolver or LocalResolver(
        pinned=pinned, upstream=cfg.get("upstream_dns", []),
        host=listen.get("host", "127.0.0.1"), port=int(listen.get("port", 53)),
        timeout=float(cfg.get("timeout_sec", 3.0)))
    if not res.is_alive():
        res.start()

    # ① 自检：解析器必须能解析出自检域名，否则不动系统 DNS
    self_rows = res.self_test(cfg.get("self_test_domains", ["github.com"]))
    ok_domains = sum(1 for r in self_rows if r["ok"])
    rep["steps"].append({"name": "resolver_self_test", "ok": ok_domains > 0,
                         "results": self_rows,
                         "error": None if ok_domains else "自检域名全部解析失败"})
    if not ok_domains:
        rep["error"] = "解析器自检未通过，已放弃修改系统 DNS"
        return rep

    # ② 备份 + ③ 切换系统 DNS
    backup = backup_dns(exec_fn, cfg=cfg, runtime_dir=runtime_dir)
    rep["steps"].append({"name": "dns_backup", "ok": bool(backup.get("adapters")),
                         "adapters": backup.get("adapters", {}),
                         "error": None if backup.get("adapters") else "未枚举到在线网卡"})
    if not backup.get("adapters"):
        rep["error"] = "无法备份当前 DNS，已放弃切换"
        return rep

    errors = []
    for nic in backup["adapters"]:
        code, out = exec_fn(["netsh", "interface", "ipv4", "set", "dns",
                             f"name={nic}", "static", str(listen.get("host", "127.0.0.1"))])
        if code != 0:
            errors.append(f"{nic}: {out[:80]}")
    rep["steps"].append({"name": "dns_switch_local",
                         "ok": not errors, "error": "; ".join(errors) or None})
    if errors:
        rep["error"] = "切换系统 DNS 失败，正在回滚"
        _restore_dns(exec_fn, backup)
        return rep

    _runtime["resolver"] = res
    state_path = _state_path(cfg, runtime_dir)
    state_path.write_text(json.dumps({
        "enabled": True, "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "listen": listen, "adapters": list(backup["adapters"]),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    rep["ok"] = True
    log_fn("[dns-boost] 已启用: udp://%s:%s pinned=%d", listen.get("host"), listen.get("port"),
           len(pinned))
    return rep


def disable(*, exec_fn=None, resolver=None, cfg=None, runtime_dir=None, log_fn=None) -> dict:
    """停用窄隧道：停解析器并按备份恢复系统 DNS。"""
    log_fn = log_fn or log.info
    cfg = cfg or load_config()
    exec_fn = exec_fn or _exec
    rep = {"ok": False, "steps": [], "error": None}

    res = resolver or _runtime.get("resolver")
    if res is not None:
        res.stop()
        _runtime["resolver"] = None
    rep["steps"].append({"name": "resolver_stop", "ok": True})

    backup_path = _backup_path(cfg, runtime_dir)
    if backup_path.exists():
        try:
            payload = json.loads(backup_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            payload = {}
        ok = _restore_dns(exec_fn, payload)
        rep["steps"].append({"name": "dns_restore", "ok": ok,
                             "adapters": (payload or {}).get("adapters", {})})
        try:
            backup_path.unlink()
        except OSError as exc:
            log_fn("[dns-boost] 备份文件删除失败（忽略）: %r", exc)
    else:
        rep["steps"].append({"name": "dns_restore", "ok": False, "error": "无备份文件"})

    state_path = _state_path(cfg, runtime_dir)
    try:
        state_path.unlink()
    except OSError as exc:
        log_fn("[dns-boost] 状态文件删除失败（忽略）: %r", exc)
    rep["ok"] = all(s.get("ok") for s in rep["steps"]) and rep["steps"][-1].get("ok", False)
    if rep["error"] is None and not rep["ok"]:
        rep["error"] = "恢复 DNS 失败，请用「⚠ 紧急恢复」或手动检查网络连接属性"
    log_fn("[dns-boost] 已停用: %s", rep["error"] or "ok")
    return rep


def _restore_dns(exec_fn, payload: dict) -> bool:
    adapters = (payload or {}).get("adapters", {})
    errors = []
    for nic, value in adapters.items():
        if value == "dhcp":
            code, out = exec_fn(["netsh", "interface", "ipv4", "set", "dns", f"name={nic}", "dhcp"])
        elif isinstance(value, list) and value:
            code, out = _apply_dns(exec_fn, nic, "static", value)
        else:
            continue
        if code != 0:
            errors.append(f"{nic}: {out[:80]}")
    return not errors


def render_text(rep: dict) -> str:
    lines = ["窄隧道（DNS/IP 定向加速）执行报告"]
    for step in rep.get("steps", []):
        mark = "OK" if step.get("ok") else "FAIL"
        extra = ""
        if step["name"] == "resolver_self_test":
            extra = " | " + ", ".join(f"{r['domain']}={r['ips'] or '解析失败'}({r['source'] or '无来源'})"
                                      for r in step.get("results", []))
        lines.append(f"[{mark}] {step['name']}{extra}")
        if step.get("error"):
            lines.append(f"       {step['error']}")
    lines.append(f"结论: {'OK' if rep.get('ok') else 'FAIL'}")
    if rep.get("error"):
        lines.append(f"说明: {rep['error']}")
    return "\n".join(lines) + "\n"
