"""刷新管线：拉取 → 解析 → 验证 → 原子写入 data/generated → 判断是否有变更。

定时任务（GitHub Actions）与本地 CLI 共用这一条管线，保证口径一致：
同一个源清单、同一套解析、同一套验证、同一份产物命名。
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import config, net, parsers, verify


def _atomic_write(path: Path, content: str) -> bool:
    """原子写入；返回内容是否发生变化（True=有更新）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else None
    if old == content:
        return False
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def refresh(sources_file: Path | str | None = None, out_dir: Path | str | None = None,
            *, run_verify: bool = True, log=print) -> dict:
    """执行一次完整刷新，返回结果摘要（changed / steps / report）。"""
    cfg = config.load_sources(sources_file)
    out = Path(out_dir) if out_dir else config.GENERATED_DIR
    out.mkdir(parents=True, exist_ok=True)
    result: dict = {"ok": True, "changed": False, "steps": [], "missing_required": [],
                    "generated": {}}

    # ---------- GitHub hosts ----------
    github_entries: dict[str, list[str]] = {}
    for src in cfg.get("hosts", {}).get("sources", []):
        urls = [src["url"]] + list(src.get("mirrors") or [])
        step = {"kind": "hosts", "id": src.get("id"), "urls": urls}
        try:
            body, used = net.fetch_first(urls)
            text = body.decode("utf-8", errors="replace")
            parsed = parsers.parse_hosts(text)
            step.update(ok=True, url=used, entries=len(parsed))
            github_entries = parsers.merge_entries(github_entries, parsed)
        except Exception as exc:  # noqa: BLE001
            step.update(ok=False, error=repr(exc))
        result["steps"].append(step)

    required = cfg.get("hosts", {}).get("required_domains", [])
    missing = parsers.validate_required(github_entries, required)
    result["missing_required"] = missing
    if missing:
        result["ok"] = False

    # ---------- Steam hosts ----------
    steam_entries: dict[str, list[str]] = {}
    steam_cfg = cfg.get("steam", {})
    for src in steam_cfg.get("sources", []):
        urls = [src["url"]] + list(src.get("mirrors") or [])
        step = {"kind": "steam", "id": src.get("id"), "urls": urls}
        try:
            body, used = net.fetch_first(urls)
            text = body.decode("utf-8", errors="replace")
            parsed = parsers.parse_steam_hosts(
                text, steam_cfg.get("domains", []),
                steam_cfg.get("start_marker"), steam_cfg.get("end_marker"))
            step.update(ok=True, url=used, entries=len(parsed))
            steam_entries = parsers.merge_entries(steam_entries, parsed)
        except Exception as exc:  # noqa: BLE001
            step.update(ok=False, error=repr(exc))
        result["steps"].append(step)

    # ---------- 写文本产物 ----------
    notes_gh = [f"sources: {','.join(s.get('id','') for s in cfg['hosts']['sources'])}",
                f"refreshed_at: {_now()}"]
    if missing:
        notes_gh.append(f"WARNING missing required domains: {','.join(missing)}")
    changed_gh = _atomic_write(
        out / "github_hosts.txt",
        parsers.hosts_to_text(github_entries, "GitHub Hosts", notes_gh))
    notes_st = [f"sources: {','.join(s.get('id','') for s in steam_cfg.get('sources', []))}",
                f"refreshed_at: {_now()}"]
    changed_st = _atomic_write(
        out / "steam_hosts.txt",
        parsers.hosts_to_text(steam_entries, "Steam Hosts", notes_st))
    result["generated"] = {"github_hosts": str(out / "github_hosts.txt"),
                           "steam_hosts": str(out / "steam_hosts.txt")}
    result["changed"] = changed_gh or changed_st

    # ---------- 验证 ----------
    report = None
    if run_verify:
        checked = verify.pick_checked_domains(cfg, github_entries)
        try:
            report = verify.verify_all(
                cfg, github_entries, checked,
                cfg.get("doh", {}).get("endpoints", []),
                cfg.get("dns", {}).get("servers", []))
        except Exception as exc:  # noqa: BLE001
            report = {"generated_at": _now(), "error": repr(exc)}
        report_path = out / "validation_report.json"
        import json
        _atomic_write(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        result["generated"]["report"] = str(report_path)
        result["report_summary"] = report.get("summary", {})

    # ---------- DoH / DNS 清单（无论验证与否都提供）----------
    import json
    doh_doc = {"updated_at": _now(), "endpoints": cfg.get("doh", {}).get("endpoints", []),
               "verified": bool(report), "results": (report or {}).get("doh", {}).get("results", [])}
    dns_doc = {"updated_at": _now(), "servers": cfg.get("dns", {}).get("servers", []),
               "verified": bool(report), "results": (report or {}).get("dns", {}).get("results", [])}
    _atomic_write(out / "doh_servers.json", json.dumps(doh_doc, ensure_ascii=False, indent=2) + "\n")
    _atomic_write(out / "dns_servers.json", json.dumps(dns_doc, ensure_ascii=False, indent=2) + "\n")
    result["generated"]["doh"] = str(out / "doh_servers.json")
    result["generated"]["dns"] = str(out / "dns_servers.json")

    log(f"[refresh] github_domains={len(github_entries)} steam_domains={len(steam_entries)} "
        f"missing={missing} changed={result['changed']}")
    return result
