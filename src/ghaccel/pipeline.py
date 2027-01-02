"""刷新管线：拉取 → 解析 → 验证 → 原子写入 data/generated → 判断是否有变更。

定时任务（GitHub Actions）与本地 CLI 共用这一条管线，保证口径一致：
同一个源清单、同一套解析、同一套验证、同一份产物命名。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import config, net, parsers, probe, verify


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

    # ---------- Steam 地址池（类 Steam++：Action 只做地址发现）----------
    upstreams_doc = None
    probe_cfg = steam_cfg.get("probe") or {}
    changed_up = False
    if probe_cfg.get("enabled"):
        prev_path = out / "steam_upstreams.json"
        previous = None
        if prev_path.exists():
            try:
                previous = json.loads(prev_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                previous = None  # 旧产物损坏时按无上一版处理，不用残缺数据保底
        step = {"kind": "steam-probe", "domains": len(steam_entries)}
        try:
            upstreams_doc = probe.build_pool(cfg, steam_entries, previous=previous, log_fn=log)
            changed_up = _atomic_write(
                prev_path, json.dumps(upstreams_doc, ensure_ascii=False, indent=2) + "\n")
            summary = upstreams_doc.get("summary", {})
            cand_total = sum(int((b or {}).get("candidates") or 0)
                             for b in (upstreams_doc.get("domains") or {}).values())
            step.update(ok=True, candidates=cand_total,
                        hosts_selected=summary.get("hosts_selected"),
                        upstreams_selected=summary.get("upstreams_selected"),
                        fallback_domains=summary.get("fallback_domains"))
        except Exception as exc:  # noqa: BLE001 - 探测失败不动既有产物（原子写只在成功后替换）
            step.update(ok=False, error=repr(exc))
        result["steps"].append(step)
        if upstreams_doc:
            result["steam_probe_summary"] = upstreams_doc.get("summary", {})

    # 真网验证过的 IP 优先：有验证结果的域名把已验证 IP 排在源站 IP 之前
    verified_hosts: dict[str, list[str]] = {}
    for domain, block in (upstreams_doc or {}).get("domains", {}).items():
        ips = [row["ip"] for row in (block.get("selected_hosts") or []) if row.get("ip")]
        if ips:
            verified_hosts[domain] = ips
    steam_entries_text = parsers.merge_entries(verified_hosts, steam_entries)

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
    if verified_hosts:
        notes_st.append(f"verified_by_probe: {','.join(sorted(verified_hosts))}")
    changed_st = _atomic_write(
        out / "steam_hosts.txt",
        parsers.hosts_to_text(steam_entries_text, "Steam Hosts", notes_st))
    result["generated"] = {"github_hosts": str(out / "github_hosts.txt"),
                           "steam_hosts": str(out / "steam_hosts.txt")}
    if upstreams_doc is not None:
        result["generated"]["steam_upstreams"] = str(out / "steam_upstreams.json")
    result["changed"] = changed_gh or changed_st or changed_up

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
        _atomic_write(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        result["generated"]["report"] = str(report_path)
        result["report_summary"] = report.get("summary", {})

    # ---------- DoH / DNS 清单（无论验证与否都提供）----------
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
