"""一键自检（doctor）：把"当前这台机器/这个网络"的状态汇总成可读报告。

用途：本地 agent 调试后快速汇报问题——``ghaccel doctor --json --output report.json``
输出的 JSON 可直接贴给用户；``--deep`` 会顺带跑完整真网验证（耗时更长）。

设计为可注入路径，便于离线单测：
    collect(sources_file=..., generated_dir=...)
"""
from __future__ import annotations

import json
import platform
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, config, hosts_io, net, verify

# 产物 key -> 文件名（data/generated 下）
GEN_FILE_NAMES = {
    "github_hosts": "github_hosts.txt",
    "steam_hosts": "steam_hosts.txt",
    "doh": "doh_servers.json",
    "dns": "dns_servers.json",
    "report": "validation_report.json",
    "steam_upstreams": "steam_upstreams.json",
}


def _age_sec(path: Path) -> float | None:
    if not path.exists():
        return None
    return round(time.time() - path.stat().st_mtime, 1)


def _probe_url(url: str, timeout: float = 4.0) -> dict:
    started = time.perf_counter()
    try:
        body = net.fetch(url, timeout=timeout, retries=1)
        return {"url": url, "ok": True, "bytes": len(body),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1), "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "ok": False, "bytes": 0,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": repr(exc)[:200]}


def collect(*, sources_file: Path | str | None = None, generated_dir: Path | str | None = None,
            timeout: float = 4.0, deep: bool = False, log=print) -> dict:
    """采集自检数据。默认只做快速探测；deep=True 追加完整真网验证。"""
    cfg = config.load_sources(sources_file)
    gen = Path(generated_dir) if generated_dir else config.GENERATED_DIR

    rep: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": {"name": config.APP_NAME, "version": __version__, "repo": config.REPO_SLUG},
        "environment": {
            "os": platform.platform(),
            "hostname": socket.gethostname(),
            "python": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
            "executable": sys.executable,
            "admin": hosts_io.is_admin(),
            "cwd": str(Path.cwd()),
        },
        "files": {},
        "sources_declared": {},
        "network": {},
        "last_report_summary": None,
    }

    for key, name in GEN_FILE_NAMES.items():
        path = gen / name
        rep["files"][key] = {"path": str(path), "exists": path.exists(),
                             "size": path.stat().st_size if path.exists() else None,
                             "age_sec": _age_sec(path)}

    rep["sources_declared"] = {
        "hosts": [s.get("id") for s in cfg.get("hosts", {}).get("sources", [])],
        "steam": [s.get("id") for s in cfg.get("steam", {}).get("sources", [])],
        "doh": len(cfg.get("doh", {}).get("endpoints", [])),
        "dns": len(cfg.get("dns", {}).get("servers", [])),
    }

    # ---- 网络探测（并发；快路径只探主 URL，抽样 DoH/DNS）----
    probe_urls = []
    for src in cfg.get("hosts", {}).get("sources", []) + cfg.get("steam", {}).get("sources", []):
        probe_urls.append(src["url"])
    doh_eps = cfg.get("doh", {}).get("endpoints", [])[:2]
    dns_srvs = cfg.get("dns", {}).get("servers", [])[:2]

    with ThreadPoolExecutor(max_workers=8) as pool:
        url_futs = {u: pool.submit(_probe_url, u, timeout) for u in probe_urls}
        doh_probe_domain = cfg.get("doh", {}).get("probe_domain", "github.com")
        doh_futs = {e["id"]: pool.submit(verify.check_doh, e["url_template"], doh_probe_domain, timeout + 4)
                    for e in doh_eps}
        dns_futs = {s["id"]: pool.submit(verify.dns_query, s["server"], doh_probe_domain,
                                         1, timeout) for s in dns_srvs}
        rep["network"]["source_probe"] = [f.result() for f in url_futs.values()]
        rep["network"]["doh_probe"] = [
            {"id": k, **f.result()} for k, f in doh_futs.items()]
        rep["network"]["dns_probe"] = [
            {"id": k, **f.result()} for k, f in dns_futs.items()]

    if deep:
        entries: dict[str, list[str]] = {}
        from . import parsers
        for name in ("github_hosts", "steam_hosts"):
            p = gen / f"{name}.txt"
            if p.exists():
                entries = parsers.merge_entries(entries, parsers.parse_hosts(p.read_text(encoding="utf-8")))
        checked = verify.pick_checked_domains(cfg, entries) if entries else []
        rep["deep_verification"] = verify.verify_all(
            cfg, entries, checked, cfg.get("doh", {}).get("endpoints", []),
            cfg.get("dns", {}).get("servers", []))

    report_path = gen / GEN_FILE_NAMES["report"]
    if report_path.exists():
        try:
            rep["last_report_summary"] = json.loads(
                report_path.read_text(encoding="utf-8")).get("summary")
        except Exception:  # noqa: BLE001
            rep["last_report_summary"] = "unparsable"

    log(f"[doctor] deep={deep} files_ok="
        f"{sum(1 for v in rep['files'].values() if v['exists'])}/{len(rep['files'])} "
        f"src_ok={sum(1 for r in rep['network']['source_probe'] if r['ok'])}"
        f"/{len(rep['network']['source_probe'])}")
    return rep


def render_text(rep: dict) -> str:
    """给人和 agent 看的紧凑文本版。"""
    env = rep["environment"]
    lines = [
        f"{rep['tool']['name']} v{rep['tool']['version']}  自检 @ {rep['generated_at']}",
        f"环境: {env['os']} | host={env['hostname']} | python={env['python']} | "
        f"frozen={env['frozen']} | admin={env['admin']} | cwd={env['cwd']}",
        "数据文件:",
    ]
    for key, info in rep["files"].items():
        if info["exists"]:
            age = info["age_sec"]
            fresh = "新鲜" if (age is not None and age < 6 * 3600) else f"{age}s 前"
            lines.append(f"  {key:<14} {info['size']:>8} B  {fresh}")
        else:
            lines.append(f"  {key:<14} 缺失")
    decl = rep.get("sources_declared", {})
    lines.append("声明数据源: hosts=" + ",".join(decl.get("hosts", [])) +
                 " | steam=" + ",".join(decl.get("steam", [])) +
                 f" | doh端点={decl.get('doh', 0)} | dns服务器={decl.get('dns', 0)}")
    net = rep["network"]
    lines.append("源站可达性:")
    for r in net.get("source_probe", []):
        mark = "OK  " if r["ok"] else "FAIL"
        lines.append(f"  [{mark}] {r['url']}  {r['latency_ms']}ms {r['error'] or ''}")
    lines.append("DoH / DNS 抽样:")
    for r in net.get("doh_probe", []):
        lines.append(f"  DoH {r['id']:<12} ok={r['ok']} answers={r.get('answers')} {r.get('latency_ms')}ms {r.get('error') or ''}")
    for r in net.get("dns_probe", []):
        lines.append(f"  DNS {r['id']:<12} ok={r['ok']} ips={r.get('ips')} {r.get('latency_ms')}ms {r.get('error') or ''}")
    if rep.get("last_report_summary"):
        lines.append(f"最近一次完整验证 summary: {json.dumps(rep['last_report_summary'], ensure_ascii=False)}")
    if rep.get("deep_verification"):
        s = rep["deep_verification"].get("summary", {})
        lines.append(f"本次深度验证 summary: {json.dumps(s, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"
