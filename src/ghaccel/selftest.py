"""一键自动化测试（开发者模式的「开始测试」核心）。

点一次按钮/一条命令，按 ``data/selftest.json`` 的清单依次跑完十项检查，
产出固定 schema 的报告（``ghaccel.selftest.v1``）：

* JSON 可直接贴给维护者或 agent（结构稳定，字段可解析）；
* :func:`render_text` 打印人读版，含每个数据源的 **HTTP 状态码**、
  取数与解析结果、以及全部报错的原文。

覆盖的四类问题：能不能正常使用 / 能不能拿到数据 / 状态码是不是 200 / 有哪些报错。
所有可调项（期望状态码、抽样数量、检查项开关）都在数据文件里，本模块只做通用执行。
"""
from __future__ import annotations

import json
import platform
import shutil
import socket
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, config, hosts_io, net, parsers, rescue, verify

SCHEMA = "ghaccel.selftest.v1"

CHECK_TITLES = {
    "environment": "环境与权限",
    "files": "数据文件完整性",
    "source_http": "数据源 HTTP 状态码",
    "fetch_parse": "数据获取与解析",
    "doh_probe": "DoH 端点抽样",
    "dns_probe": "公共 DNS 抽样",
    "tls_verify": "IP+TLS 连通性抽样",
    "hosts_io": "hosts 写入链路演练（临时目录，不动真 hosts）",
    "rescue_config": "紧急恢复配置自检",
    "report_summary": "最近验证报告摘要",
}

STATUS_MARKS = {"pass": "PASS", "fail": "FAIL", "warn": "WARN"}  # nosec B105 - 报告显示文案，非凭据


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check(cid: str, status: str, details: dict, error: str | None = None) -> dict:
    return {"id": cid, "title": CHECK_TITLES.get(cid, cid), "status": status,
            "details": details, "error": error}


def _gen_dir(generated_dir=None) -> Path:
    return Path(generated_dir) if generated_dir else config.GENERATED_DIR


# ------------------------------------------------------------------ 各检查项
def _check_environment(dev: bool) -> dict:
    admin = hosts_io.is_admin()
    details = {
        "os": platform.platform(),
        "hostname": socket.gethostname(),
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "admin": admin,
        "cwd": str(Path.cwd()),
        "mode": "developer" if dev else "release",
    }
    if admin:
        return _check("environment", "pass", details)
    details["note"] = "未获得管理员/root 权限：写系统 hosts、结束进程、改系统代理会失败"
    return _check("environment", "warn", details)


def _check_files(gen: Path) -> dict:
    required = (("github_hosts", "github_hosts.txt"), ("steam_hosts", "steam_hosts.txt"),
                ("doh", "doh_servers.json"), ("dns", "dns_servers.json"),
                ("report", "validation_report.json"))
    optional = (("steam_upstreams", "steam_upstreams.json"),)
    rows, missing, optional_missing = {}, [], []
    for key, name in required + optional:
        p = gen / name
        age = round(time.time() - p.stat().st_mtime, 1) if p.exists() else None
        rows[key] = {"name": name, "exists": p.exists(),
                     "size": p.stat().st_size if p.exists() else None, "age_sec": age,
                     "optional": (key, name) in optional}
        if not p.exists():
            if (key, name) in optional:
                optional_missing.append(key)
                rows[key]["missing_note"] = "可选产物：由 fetch 的 Steam 地址池探测生成，缺失不影响基本使用"
            else:
                missing.append(key)
    err = ("缺失产物: " + ", ".join(missing)) if missing else None
    status = "fail" if missing else ("warn" if optional_missing else "pass")
    return _check("files", status, rows, err)


def _http_verdict(status, expected, accept_range) -> str:
    if status is None:
        return "fail"
    if status in expected:
        return "pass"
    lo, hi = accept_range
    return "warn" if lo <= status <= hi else "fail"


def _check_source_http(cfg: dict, http_cfg: dict) -> dict:
    urls = []
    for group in ("hosts", "steam"):
        for src in cfg.get(group, {}).get("sources", []):
            urls.extend([src["url"]] + list(src.get("mirrors") or []))
    expected = http_cfg.get("expected", [200])
    accept_range = http_cfg.get("accept_range", [200, 399])
    timeout = float(http_cfg.get("timeout_sec", 6))
    max_redirects = int(http_cfg.get("max_redirects", 5))

    results = []
    with ThreadPoolExecutor(max_workers=min(8, len(urls) or 1)) as pool:
        futs = [pool.submit(net.probe, u, timeout, max_redirects) for u in urls]
        for fut in futs:
            r = fut.result()
            r["verdict"] = _http_verdict(r["status"], expected, accept_range)
            results.append(r)

    bad = [r for r in results if r["verdict"] == "fail"]
    warn = [r for r in results if r["verdict"] == "warn"]
    status = "fail" if bad else ("warn" if warn else "pass")
    detail = (f"{len(bad)} 个状态码异常" if bad else
              (f"{len(warn)} 个非预期但可用" if warn else "全部命中期望状态码"))
    if bad:
        detail += ": " + "; ".join(f"{r['url']} → {r['status'] or r['error']}" for r in bad[:4])
    return _check("source_http", status,
                  {"expected": expected, "ok": sum(1 for r in results if r["verdict"] == "pass"),
                   "warn": len(warn), "fail": len(bad), "results": results},
                  detail if bad else None)


def _check_fetch_parse(cfg: dict, http_cfg: dict) -> dict:
    timeout = float(http_cfg.get("timeout_sec", 6))
    rows = []
    for src in cfg.get("hosts", {}).get("sources", []):
        urls = [src["url"]] + list(src.get("mirrors") or [])
        try:
            body, used = net.fetch_first(urls, timeout=timeout, retries=2)
            entries = parsers.parse_hosts(body.decode("utf-8", errors="replace"))
            missing = parsers.validate_required(entries, src.get("required_domains") or [])
            rows.append({"kind": "hosts", "id": src["id"], "ok": not missing,
                         "url": used, "bytes": len(body),
                         "entries": parsers.count_entries(entries), "missing_required": missing})
        except Exception as exc:  # noqa: BLE001
            rows.append({"kind": "hosts", "id": src["id"], "ok": False,
                         "error": repr(exc)[:200]})
    steam_cfg = cfg.get("steam", {})
    for src in steam_cfg.get("sources", []):
        urls = [src["url"]] + list(src.get("mirrors") or [])
        try:
            body, used = net.fetch_first(urls, timeout=timeout, retries=2)
            entries = parsers.parse_steam_hosts(
                body.decode("utf-8", errors="replace"), steam_cfg.get("domains") or [],
                steam_cfg.get("start_marker"), steam_cfg.get("end_marker"))
            missing = parsers.validate_required(entries, src.get("required_domains") or [])
            rows.append({"kind": "steam", "id": src["id"], "ok": not missing,
                         "url": used, "bytes": len(body),
                         "entries": parsers.count_entries(entries), "missing_required": missing})
        except Exception as exc:  # noqa: BLE001
            rows.append({"kind": "steam", "id": src["id"], "ok": False,
                         "error": repr(exc)[:200]})

    bad = [r for r in rows if not r.get("ok")]
    err = None
    if bad:
        err = "; ".join(f"{r.get('id')}: 缺必需域名 {r.get('missing_required')} "
                        f"{r.get('error') or ''}".strip() for r in bad[:4])
    return _check("fetch_parse", "fail" if bad else "pass", {"sources": rows}, err)


def _check_doh(cfg: dict, st_cfg: dict, timeout: float) -> dict:
    eps = cfg.get("doh", {}).get("endpoints", [])[: int(st_cfg.get("doh_sample", 4))]
    domain = cfg.get("doh", {}).get("probe_domain", "github.com")
    results = []
    with ThreadPoolExecutor(max_workers=min(8, len(eps) or 1)) as pool:
        futs = {e["id"]: pool.submit(verify.check_doh, e["url_template"], domain, timeout + 4)
                for e in eps}
        for k, f in futs.items():
            results.append({"id": k, **f.result()})
    ok = sum(1 for r in results if r["ok"])
    status = "pass" if ok == len(results) else ("warn" if ok else "fail")
    err = None if ok == len(results) else f"DoH 可用 {ok}/{len(results)}"
    return _check("doh_probe", status, {"ok": ok, "total": len(results), "results": results}, err)


def _check_dns(cfg: dict, st_cfg: dict, timeout: float) -> dict:
    srvs = cfg.get("dns", {}).get("servers", [])[: int(st_cfg.get("dns_sample", 4))]
    domains = cfg.get("dns", {}).get("probe_domains", ["github.com"])[:1]
    results = []
    jobs = [(s, d) for s in srvs for d in domains]
    with ThreadPoolExecutor(max_workers=min(8, len(jobs) or 1)) as pool:
        futs = {f"{s['id']}@{d}": pool.submit(verify.dns_query, s["server"], d, 1, timeout)
                for s, d in jobs}
        for k, f in futs.items():
            results.append({"id": k, **f.result()})
    ok = sum(1 for r in results if r["ok"])
    status = "pass" if ok == len(results) else ("warn" if ok else "fail")
    err = None if ok == len(results) else f"DNS 可用 {ok}/{len(results)}"
    return _check("dns_probe", status, {"ok": ok, "total": len(results), "results": results}, err)


def _check_tls(cfg: dict, st_cfg: dict, gen: Path, deep: bool) -> dict:
    entries: dict[str, list[str]] = {}
    for name in ("github_hosts", "steam_hosts"):
        p = gen / f"{name}.txt"
        if p.exists():
            entries = parsers.merge_entries(entries, parsers.parse_hosts(p.read_text(encoding="utf-8")))
    checked = verify.pick_checked_domains(cfg, entries)[: int(st_cfg.get("tls_sample", 4))]
    pairs = [(d, entries[d][0]) for d in checked if entries.get(d)]
    port = int(cfg.get("verify", {}).get("ip_port", 443))
    timeout = float(cfg.get("verify", {}).get("timeout_sec", 4))
    results = []
    with ThreadPoolExecutor(max_workers=min(8, len(pairs) or 1)) as pool:
        futs = [pool.submit(verify.verify_ip_for_domain, ip, d, port, timeout) for d, ip in pairs]
        for f in futs:
            results.append(f.result())
    ok = sum(1 for r in results if r.get("tcp_ok"))
    tls_ok = sum(1 for r in results if r.get("tls_ok"))
    if not pairs:
        return _check("tls_verify", "warn", {"checked": 0},
                      "没有本地 hosts 数据，无法做连通性抽样")
    status = "pass" if ok == len(results) else ("warn" if ok else "fail")
    err = None if ok == len(results) else f"TCP 可达 {ok}/{len(results)}，TLS 证书校验通过 {tls_ok}/{len(results)}"
    details = {"checked": len(results), "tcp_ok": ok, "tls_ok": tls_ok, "results": results}
    if deep:
        details["deep"] = "见报告 deep_verification 段"
    return _check("tls_verify", status, details, err)


def _check_hosts_io(st_cfg: dict, cfg: dict) -> dict:
    mode = st_cfg.get("hosts_write", {}).get("mode", "dry_run")
    sim: dict = {}
    tmp = Path(tempfile.mkdtemp(prefix="ghaccel-selftest-"))
    try:
        hosts = tmp / "hosts"
        hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
        bdir = tmp / "backup"
        bak = hosts_io.backup(str(hosts), bdir=bdir)
        orig = hosts_io.save_original_once(str(hosts), original_path=bdir / "hosts.original_backup")
        block = hosts_io.build_block(("GitHub", "1.2.3.4 github.com"))
        new_content = hosts_io.insert_block(hosts_io.read_system_hosts(str(hosts)), block)
        hosts_io.atomic_write(hosts, new_content)
        info = hosts_io.analyze(hosts_io.read_system_hosts(str(hosts)))
        stripped = hosts_io.strip_block(new_content)
        sim = {"mode": mode, "backup_created": bool(bak), "original_saved": bool(orig),
               "block_entries_after_apply": info["block_entries"],
               "markers_removed_by_strip": config.BLOCK_START not in stripped}
        if mode != "dry_run":
            raise RuntimeError(f"未知 hosts_write.mode: {mode}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    system = {}
    try:
        content = hosts_io.read_system_hosts()
        info = hosts_io.analyze(content)
        bdir = hosts_io.backup_dir()
        backups = sorted(bdir.glob("hosts.*")) if bdir.exists() else []
        system = {"path": hosts_io.system_hosts_path(), "has_block": info["has_block"],
                  "block_entries": info["block_entries"], "backup_count": len(backups)}
    except Exception as exc:  # noqa: BLE001
        system = {"error": repr(exc)[:160]}
    ok = sim.get("block_entries_after_apply") == 1 and sim.get("markers_removed_by_strip")
    return _check("hosts_io", "pass" if ok else "fail",
                  {"simulated": sim, "system_hosts": system},
                  None if ok else "临时目录演练未通过：备份/标记段/原子写链路异常")


def _check_rescue_config() -> dict:
    rcfg = rescue.load_rescue_config()
    procs = rcfg.get("proxy_processes") or []
    steps = [s for s in rcfg.keys() if isinstance(rcfg.get(s), (dict, list))]
    return _check("rescue_config", "pass",
                  {"proxy_process_count": len(procs),
                   "sections": steps,
                   "windows_only": not rescue._is_windows()})


def _check_report_summary(gen: Path) -> dict:
    p = gen / "validation_report.json"
    if not p.exists():
        return _check("report_summary", "warn", {"exists": False},
                      "尚未生成验证报告（先运行一次刷新/验证）")
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
        summary = payload.get("summary", {})
        return _check("report_summary", "pass",
                      {"exists": True, "generated_at": payload.get("generated_at"),
                       "summary": summary}, None)
    except Exception as exc:  # noqa: BLE001
        return _check("report_summary", "fail", {"exists": True}, repr(exc)[:200])


# ------------------------------------------------------------------ 主入口
def run_selftest(*, sources_file: Path | str | None = None, selftest_file: Path | str | None = None,
                 generated_dir: Path | str | None = None, deep: bool = False,
                 dev: bool | None = None, progress=None) -> dict:
    """按 data/selftest.json 的顺序跑完全部检查，返回 ghaccel.selftest.v1 报告。"""
    started = time.perf_counter()
    if dev is None:
        dev = config.dev_mode()
    cfg = config.load_sources(sources_file)
    st_cfg = config.load_selftest_config(selftest_file)
    gen = _gen_dir(generated_dir)
    http_cfg = st_cfg.get("http_status", {})
    vcfg = cfg.get("verify", {})
    timeout = float(vcfg.get("timeout_sec", 4))

    def emit(msg: str) -> None:
        if progress:
            progress(msg)

    emit(f"[开始测试] 模式={'开发者' if dev else '正式版'} 共 {len(st_cfg.get('checks', []))} 项")
    checks = []
    runners = {
        "environment": lambda: _check_environment(dev),
        "files": lambda: _check_files(gen),
        "source_http": lambda: _check_source_http(cfg, http_cfg),
        "fetch_parse": lambda: _check_fetch_parse(cfg, http_cfg),
        "doh_probe": lambda: _check_doh(cfg, st_cfg, timeout),
        "dns_probe": lambda: _check_dns(cfg, st_cfg, timeout),
        "tls_verify": lambda: _check_tls(cfg, st_cfg, gen, deep),
        "hosts_io": lambda: _check_hosts_io(st_cfg, cfg),
        "rescue_config": _check_rescue_config,
        "report_summary": lambda: _check_report_summary(gen),
    }
    for cid in st_cfg.get("checks", list(CHECK_TITLES)):
        if cid not in runners:
            checks.append(_check(cid, "warn", {}, f"未知检查项: {cid}"))
            continue
        try:
            item = runners[cid]()
        except Exception as exc:  # noqa: BLE001 - 单测失败不能中断整套测试
            item = _check(cid, "fail", {}, repr(exc)[:200])
        checks.append(item)
        emit(f"  [{item['status'].upper()}] {item['title']}")

    deep_rep = None
    if deep:
        try:
            entries: dict[str, list[str]] = {}
            for name in ("github_hosts", "steam_hosts"):
                p = gen / f"{name}.txt"
                if p.exists():
                    entries = parsers.merge_entries(
                        entries, parsers.parse_hosts(p.read_text(encoding="utf-8")))
            checked = verify.pick_checked_domains(cfg, entries)
            deep_rep = verify.verify_all(cfg, entries, checked,
                                         cfg.get("doh", {}).get("endpoints", []),
                                         cfg.get("dns", {}).get("servers", []))
            emit("  [DEEP] 完整真网验证完成")
        except Exception as exc:  # noqa: BLE001
            emit(f"  [DEEP] 深度验证失败: {exc!r}")

    passed = sum(1 for c in checks if c["status"] == "pass")
    failed = sum(1 for c in checks if c["status"] == "fail")
    warned = sum(1 for c in checks if c["status"] == "warn")
    errors = [{"check": c["title"], "message": c["error"]} for c in checks if c["error"]]
    rep = {
        "schema": SCHEMA,
        "generated_at": _now(),
        "mode": "developer" if dev else "release",
        "tool": {"name": config.APP_NAME, "version": __version__, "repo": config.REPO_SLUG},
        "summary": {"passed": passed, "failed": failed, "warned": warned, "total": len(checks),
                    "ok": failed == 0, "duration_sec": round(time.perf_counter() - started, 2)},
        "checks": checks,
        "errors": errors,
    }
    if deep_rep is not None:
        rep["deep_verification"] = deep_rep
    emit(f"[完成] 通过 {passed} / 失败 {failed} / 警告 {warned}（{rep['summary']['duration_sec']}s）")
    return rep


def to_json(rep: dict) -> str:
    return json.dumps(rep, ensure_ascii=False, indent=2) + "\n"


def render_text(rep: dict) -> str:
    """人读版报告：逐项状态 + 状态码明细 + 全部报错原文。"""
    s = rep["summary"]
    head = [
        f"{rep['tool']['name']} v{rep['tool']['version']}  自动测试报告 @ {rep['generated_at']}",
        f"模式: {'开发者模式' if rep['mode'] == 'developer' else '正式版'} | "
        f"仓库: {rep['tool']['repo']} | schema={rep['schema']}",
        f"结论: {'OK（无失败项）' if s['ok'] else '存在问题'}｜通过 {s['passed']} / 失败 {s['failed']} / "
        f"警告 {s['warned']} / 共 {s['total']} 项，耗时 {s['duration_sec']}s",
        "",
    ]
    lines = list(head)
    for c in rep["checks"]:
        mark = STATUS_MARKS[c["status"]]
        lines.append(f"[{mark}] {c['title']}")
        d = c["details"]
        if c["id"] == "environment":
            lines.append(f"       OS={d['os']} host={d['hostname']} python={d['python']} "
                         f"admin={d['admin']} frozen={d['frozen']} cwd={d['cwd']}")
            if d.get("note"):
                lines.append(f"       说明: {d['note']}")
        elif c["id"] == "files":
            for k, v in d.items():
                if v["exists"]:
                    lines.append(f"       {k:<14} {v['size']:>8} B  {v['age_sec']}s 前")
                else:
                    lines.append(f"       {k:<14} 缺失")
        elif c["id"] == "source_http":
            lines.append(f"       期望状态码 {d.get('expected')}｜命中 {d.get('ok')} / "
                         f"可用但非预期 {d.get('warn')} / 状态码异常 {d.get('fail')}")
            for r in d.get("results", []):
                hops = "->".join(str(h["code"]) for h in r.get("redirects", []))
                chain = f" 跳转[{hops}]" if hops else ""
                status_txt = str(r["status"]) if r["status"] is not None else "-"
                lines.append(f"       [{r['verdict'].upper():<4}] {status_txt:<4} {r['elapsed_ms']:>7}ms "
                             f"{r['url']}{chain}")
                if r.get("error") and r["status"] is None:
                    lines.append(f"              错误: {r['error']}")
        elif c["id"] == "fetch_parse":
            for r in d.get("sources", []):
                if r.get("ok"):
                    lines.append(f"       [OK]   {r['kind']}/{r['id']} {r['bytes']} B "
                                 f"条目={r['entries']} 命中={r['url']}")
                else:
                    lines.append(f"       [FAIL] {r['kind']}/{r['id']} {r.get('error') or ''} "
                                 f"{('缺失域名=' + ','.join(r['missing_required'])) if r.get('missing_required') else ''}".rstrip())
        elif c["id"] in ("doh_probe", "dns_probe"):
            lines.append(f"       可用 {d.get('ok')}/{d.get('total')}")
            for r in d.get("results", []):
                lines.append(f"       {'OK  ' if r['ok'] else 'FAIL'} {r['id']:<16} "
                             f"{r.get('latency_ms')}ms {r.get('answers') or r.get('ips') or ''} "
                             f"{r.get('error') or ''}")
        elif c["id"] == "tls_verify":
            lines.append(f"       抽样 {d.get('checked')} 个域名：TCP 可达 {d.get('tcp_ok')}，"
                         f"TLS 证书校验通过 {d.get('tls_ok')}")
            for r in d.get("results", []):
                lines.append(f"       {r['domain']:<32} {r['ip']:<16} tcp={r['tcp_ok']} "
                             f"tls={r['tls_ok']} {r.get('error') or ''}")
        elif c["id"] == "hosts_io":
            sim, sys_ = d.get("simulated", {}), d.get("system_hosts", {})
            lines.append(f"       演练: 备份={sim.get('backup_created')} 原始备份={sim.get('original_saved')} "
                         f"写入后条目={sim.get('block_entries_after_apply')} "
                         f"去标记段干净={sim.get('markers_removed_by_strip')}")
            lines.append(f"       系统 hosts: {json.dumps(sys_, ensure_ascii=False)}")
        elif c["id"] == "rescue_config":
            lines.append(f"       代理进程清单 {d.get('proxy_process_count')} 项；"
                         f"配置节={d.get('sections')}；当前非 Windows={d.get('windows_only')}")
        elif c["id"] == "report_summary":
            lines.append(f"       {json.dumps(d, ensure_ascii=False)}")
        if c.get("error"):
            lines.append(f"       说明: {c['error']}")
    if rep.get("errors"):
        lines.append("")
        lines.append("报错信息汇总（可直接粘贴给维护者/agent）:")
        for e in rep["errors"]:
            lines.append(f"  - {e['check']}: {e['message']}")
    return "\n".join(lines) + "\n"
