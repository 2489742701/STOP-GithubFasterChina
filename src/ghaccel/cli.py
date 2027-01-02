"""命令行入口：``python -m ghaccel <command>`` / 安装后 ``ghaccel <command>``。

子命令：
  fetch    拉取干净 IP/DoH/DNS（含 Steam 地址池 SNI 两态探测），验证并更新 data/generated（定时任务用）
  verify   对当前网络做一次真网验证（可重复运行，结果落盘）
  status   查看系统 hosts 与数据产物状态
  apply    把生成的 hosts 段写入系统 hosts（自动备份、只替换本工具段落）
  restore  恢复备份 / 原始 hosts
  rescue   紧急恢复（安全模式），网络被搞断时一键拉回
  dns      窄隧道（DNS/IP 定向加速）：status / on / off，不转发流量、不设全局代理
  steam    Steam 本地反代（类 Steam++）：status / speed / on / off
  selftest 一键自动化测试（可用性/取数/状态码/报错），打印报告
  gui      启动图形界面（正式版 / 开发者模式）
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import __version__, config, hosts_io, parsers, pipeline, verify


def _print_step(result: dict) -> None:
    for step in result.get("steps", []):
        mark = "OK " if step.get("ok") else "FAIL"
        if step.get("kind") == "steam-probe":
            extra = (f" domains={step.get('domains')} hosts={step.get('hosts_selected')} "
                     f"upstreams={step.get('upstreams_selected')} "
                     f"fallback={step.get('fallback_domains') or '-'}")
            print(f"  [{mark}] {step['kind']}{extra}")
            continue
        extra = f" entries={step['entries']}" if step.get("ok") else f" error={step.get('error')}"
        print(f"  [{mark}] {step['kind']}/{step.get('id')} <- {step.get('url', '')}{extra}")
    missing = result.get("missing_required") or []
    if missing:
        print(f"  [WARN] 缺少必需域名: {', '.join(missing)}")
    summary = result.get("report_summary") or {}
    if summary:
        print(f"  [验证] hosts 可达率={summary.get('hosts_reachable_ratio')} "
              f"DoH 可用率={summary.get('doh_ok_ratio')} DNS 可用率={summary.get('dns_ok_ratio')}")
    print(f"  changed={result.get('changed')}")


def cmd_fetch(args) -> int:
    result = pipeline.refresh(run_verify=not args.no_verify)
    _print_step(result)
    return 0 if result["ok"] else 1


def cmd_verify(args) -> int:
    cfg = config.load_sources(args.sources)
    if args.refresh:
        pipeline.refresh(run_verify=False)
    entries: dict[str, list[str]] = {}
    for name in ("github_hosts", "steam_hosts"):
        path = config.GENERATED_FILES[name]
        if path.exists():
            entries = parsers.merge_entries(entries, parsers.parse_hosts(path.read_text(encoding="utf-8")))
    if not entries:
        print("没有本地数据，请先执行 fetch。", file=sys.stderr)
        return 2
    checked = verify.pick_checked_domains(cfg, entries)
    report = verify.verify_all(
        cfg, entries, checked,
        cfg.get("doh", {}).get("endpoints", []),
        cfg.get("dns", {}).get("servers", []))
    out = config.GENERATED_FILES["report"]
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        h = report["hosts"]
        d = report["doh"]
        n = report["dns"]
        print(f"验证环境: {report['environment']['os']} @ {report['environment']['hostname']}")
        print(f"hosts: {h['reachable']}/{h['checked']} 可达 | DoH: {d['ok']}/{d['total']} | "
              f"DNS: {n['ok']}/{n['total']}")
        for r in n["results"]:
            print(f"  DNS {r['id']:<12} ok={r['ok']} ips={r['ips']} {r['latency_ms']}ms {r['error'] or ''}")
        print(f"报告已写入: {out}")
    return 0


def cmd_status(args) -> int:
    print(f"版本: {__version__}  仓库: {config.REPO_SLUG}")
    try:
        content = hosts_io.read_system_hosts(args.hosts_path)
        info = hosts_io.analyze(content)
        print(f"系统 hosts: {info['total_lines']} 条有效行 | 本工具段落: "
              f"{'有' if info['has_block'] else '无'} ({info['block_entries']} 条)")
    except FileNotFoundError:
        print("系统 hosts 不存在或不可读")
    try:
        from . import steam_proxy
        sp = steam_proxy.status(steam_proxy.load_config())
        print(f"Steam 反代段: {'有' if sp['hosts_block_present'] else '无'} | "
              f"CA: {'已生成' if sp['ca_ready'] else '未生成'} | "
              f"白名单 {len(sp['domains'])} 域 | 监听 {sp['listen']['host']}:{sp['listen']['port']}")
    except Exception as exc:  # noqa: BLE001 - 状态展示失败不影响主信息
        print(f"Steam 反代: 配置不可读（{exc!r}）")
    for key, path in config.GENERATED_FILES.items():
        if path.exists():
            mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            size = path.stat().st_size
            print(f"  {key:<14} {size:>8} B   {mtime}   {path.name}")
        else:
            print(f"  {key:<14} 缺失")
    return 0


def cmd_apply(args) -> int:
    if not hosts_io.is_admin():
        print("未获得管理员/root 权限：无法写系统 hosts。请用管理员身份运行。", file=sys.stderr)
        return 3
    wanted = {"github_hosts"} if args.what == "github" else (
        {"steam_hosts"} if args.what == "steam" else {"github_hosts", "steam_hosts"})
    sections = []
    for kind, title in (("github_hosts", "GitHub"), ("steam_hosts", "Steam")):
        if kind not in wanted:
            continue
        path = config.GENERATED_FILES[kind]
        if not path.exists():
            print(f"缺少数据文件: {path}", file=sys.stderr)
            return 2
        sections.append((title, path.read_text(encoding="utf-8")))
    if not sections:
        print("没有可应用的数据。", file=sys.stderr)
        return 2
    block = hosts_io.build_block(*sections)
    hosts_path = args.hosts_path or hosts_io.system_hosts_path()
    current = hosts_io.read_system_hosts(hosts_path)
    new_content = hosts_io.insert_block(current, block)
    if args.dry_run:
        info_old = hosts_io.analyze(current)
        info_new = hosts_io.analyze(new_content)
        print(f"[dry-run] 现有 {info_old['block_entries']} 条 → 将变为 {info_new['block_entries']} 条")
        print(new_content[new_content.find(config.BLOCK_START):])
        return 0
    hosts_io.save_original_once(hosts_path)
    backup_path = hosts_io.backup(hosts_path)
    try:
        hosts_io.atomic_write(hosts_path, new_content)
    except PermissionError:
        print("写入被拒绝：权限不足。", file=sys.stderr)
        return 3
    hosts_io.append_history({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": hosts_io.analyze(new_content)["block_entries"],
        "type": "apply",
        "backup_file": Path(backup_path).name if backup_path else "",
    })
    print(f"已写入 {hosts_path}（备份: {backup_path}）")
    return 0


def cmd_restore(args) -> int:
    bdir = hosts_io.backup_dir()
    hosts_path = args.hosts_path or hosts_io.system_hosts_path()
    if args.list:
        files = sorted(bdir.glob("hosts.*"), reverse=True) if bdir.exists() else []
        for f in files:
            print(f"{f.stat().st_size:>10} B  {f.name}")
        return 0
    target = bdir / "hosts.original_backup" if args.original else Path(args.file)
    try:
        hosts_io.restore(hosts_path, target)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"已恢复: {target}")
    return 0


def cmd_gui(args) -> int:
    from .gui import main as gui_main
    return gui_main()


def cmd_doctor(args) -> int:
    """一键自检：环境/数据文件/源可达性/DNS/DoH；--deep 追加完整验证。"""
    from . import doctor
    rep = doctor.collect(deep=args.deep, log=lambda *a: None)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(doctor.render_text(rep), end="")
    if args.output:
        Path(args.output).write_text(
            json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告已写入: {args.output}")
    return 0


def cmd_rescue(args) -> int:
    """紧急恢复（安全模式）：hosts 回原状 + 关代理进程 + 关系统代理 + DNS 回 DHCP + Winsock。"""
    from . import rescue as rescue_mod
    rep = rescue_mod.run_rescue(hosts_path=args.hosts_path, log=lambda *a: None)
    print(rescue_mod.render_text(rep), end="")
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    if not rep.get("supported"):
        return 0
    return 0 if rep.get("ok") else 1


def cmd_selftest(args) -> int:
    """一键自动化测试（开发者模式核心）：十项检查跑完打印/导出报告。"""
    from . import selftest
    rep = selftest.run_selftest(deep=args.deep,
                                dev=True if args.dev else None,
                                progress=(None if args.quiet else (lambda m: print(m, flush=True))))
    if args.output:
        Path(args.output).write_text(selftest.to_json(rep), encoding="utf-8")
        print(f"JSON 报告已写入: {args.output}")
    if args.text or not args.json:
        print(selftest.render_text(rep), end="")
    if args.json and args.text:
        print(selftest.to_json(rep), end="")
    return 0 if rep["summary"]["ok"] else 1


def cmd_dns(args) -> int:
    """窄隧道（DNS/IP 定向加速）开关：status / on / off。"""
    import time as _time
    from . import dns_boost
    if args.action == "status":
        rep = dns_boost.status()
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "on":
        rep = dns_boost.enable(log_fn=lambda m: print(m, flush=True))
        print(dns_boost.render_text(rep), end="")
        if not rep.get("ok"):
            return 1
        listen = (dns_boost.status() or {}).get("listen", {})
        print(f"窄隧道运行中：udp://{listen.get('host')}:{listen.get('port')}（Ctrl+C 停止并恢复系统 DNS）")
        try:
            while True:
                _time.sleep(1)
        except KeyboardInterrupt:
            print("\n正在停用…")
        off = dns_boost.disable(log_fn=lambda m: print(m, flush=True))
        print(dns_boost.render_text(off), end="")
        return 0 if off.get("ok") else 1
    off = dns_boost.disable(log_fn=lambda m: print(m, flush=True))
    print(dns_boost.render_text(off), end="")
    return 0 if off.get("ok") else 1


def cmd_steam(args) -> int:
    """Steam 本地反代：status / speed / on / off。"""
    import time as _time
    from . import steam_proxy
    cfg = steam_proxy.load_config()
    if getattr(args, "port", None):
        cfg["listen_port"] = int(args.port)
    if args.action == "status":
        print(json.dumps(steam_proxy.status(cfg), ensure_ascii=False, indent=2))
        return 0
    if args.action == "speed":
        domains = [args.domain] if getattr(args, "domain", None) else None
        doc = steam_proxy.speed(cfg, domains=domains,
                                log_fn=lambda m: print(m, flush=True))
        if getattr(args, "json", False):
            print(json.dumps(doc, ensure_ascii=False, indent=2))
        else:
            print(f"[{doc['measured_at']}] path={doc['path']} best:")
            for domain, ip in sorted(doc["best"].items()):
                row = next(r for r in doc["rows"] if r["domain"] == domain and r["ip"] == ip)
                print(f"  {domain:<36} -> {ip:<16} status={row.get('status')} "
                      f"body_len={row.get('body_len')} {row.get('latency_ms')}ms")
            if not doc["best"]:
                print("  （没有可用上游）")
        return 0
    if args.action == "on":
        if not hosts_io.is_admin():
            print("写入系统 hosts 与监听 443 需要管理员/root 权限", file=sys.stderr)
            return 1
        ca = steam_proxy.ensure_ca(cfg, log_fn=lambda m: print(m, flush=True))
        if not ca["ok"]:
            print(f"CA 准备失败: {ca['error']}", file=sys.stderr)
            return 1
        trust = steam_proxy.trust_ca(cfg, log_fn=lambda m: print(m, flush=True))
        print(trust.get("hint") or "")
        inj = steam_proxy.inject_hosts(cfg, log_fn=lambda m: print(m, flush=True))
        if not inj.get("ok"):
            return 1
        try:
            server = steam_proxy.start_server(cfg, log_fn=lambda m: print(m, flush=True))
        except OSError as exc:
            print(f"监听失败: {exc!r}（端口被占用？已还原 hosts）", file=sys.stderr)
            steam_proxy.restore_hosts(cfg, log_fn=lambda m: print(m, flush=True))
            return 1
        print(f"Steam 反代运行中：https://{server.host}:{server.port}/ "
              f"（Ctrl+C 停止并还原 hosts）")
        try:
            while True:
                _time.sleep(1)
        except KeyboardInterrupt:
            print("\n正在停用…")
        finally:
            server.shutdown()
            off = steam_proxy.restore_hosts(cfg, log_fn=lambda m: print(m, flush=True))
        return 0 if off.get("ok") else 1
    off = steam_proxy.restore_hosts(cfg, log_fn=lambda m: print(m, flush=True))
    return 0 if off.get("ok") else 1


def cmd_commit(args) -> int:
    """把 data/generated 的变更提交并推送（供定时任务使用）。"""
    subprocess.run(["git", "add", "--", str(generated)], check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if staged.returncode == 0:
        print("no change to commit")
        return 0
    message = args.message or f"data: refresh clean hosts/DoH/DNS ({datetime.now():%Y-%m-%dT%H:%M:%SZ})"
    subprocess.run(["git", "commit", "-m", message], check=True)
    subprocess.run(["git", "push"], check=True)
    print("committed & pushed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ghaccel", description="GitHub/Steam 加速数据管线与 hosts 管理")
    p.add_argument("--version", action="version", version=f"ghaccel {__version__}")
    sub = p.add_subparsers(dest="command")

    f = sub.add_parser("fetch", help="拉取并验证干净 IP/DoH/DNS")
    f.add_argument("--sources", default=str(config.SOURCES_FILE))
    f.add_argument("--no-verify", action="store_true")
    f.set_defaults(func=cmd_fetch)

    v = sub.add_parser("verify", help="在当前网络做真网验证")
    v.add_argument("--sources", default=str(config.SOURCES_FILE))
    v.add_argument("--refresh", action="store_true", help="先刷新数据再验证")
    v.add_argument("--json", action="store_true")
    v.set_defaults(func=cmd_verify)

    s = sub.add_parser("status", help="查看状态")
    s.add_argument("--hosts-path", default=None)
    s.set_defaults(func=cmd_status)

    a = sub.add_parser("apply", help="写入系统 hosts")
    a.add_argument("--what", choices=["github", "steam", "both"], default="both")
    a.add_argument("--hosts-path", default=None)
    a.add_argument("--dry-run", action="store_true")
    a.set_defaults(func=cmd_apply)

    r = sub.add_parser("restore", help="恢复备份")
    r.add_argument("--list", action="store_true")
    r.add_argument("--original", action="store_true")
    r.add_argument("--file", default=None)
    r.add_argument("--hosts-path", default=None)
    r.set_defaults(func=cmd_restore)

    c = sub.add_parser("commit", help="提交 data/generated 变更并推送")
    c.add_argument("--message", default=None)
    c.set_defaults(func=cmd_commit)

    d = sub.add_parser("doctor", help="一键自检（可导出 JSON 供排查汇报）")
    d.add_argument("--deep", action="store_true", help="追加完整真网验证（较慢）")
    d.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    d.add_argument("--output", default=None, help="把 JSON 报告写入文件")
    d.set_defaults(func=cmd_doctor)

    r = sub.add_parser("rescue", help="紧急恢复（安全模式），网络被搞断时一键拉回")
    r.add_argument("--hosts-path", default=None)
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_rescue)

    d = sub.add_parser("dns", help="窄隧道（DNS/IP 定向加速）：status / on / off")
    d.add_argument("action", choices=["status", "on", "off"])
    d.set_defaults(func=cmd_dns)

    st = sub.add_parser("steam", help="Steam 本地反代（类 Steam++）：status / speed / on / off")
    st.add_argument("action", choices=["status", "speed", "on", "off"])
    st.add_argument("--domain", default=None, help="只测/只代理指定域名（speed）")
    st.add_argument("--port", type=int, default=None, help="覆盖监听端口（on）")
    st.add_argument("--json", action="store_true", help="输出 JSON（status/speed）")
    st.set_defaults(func=cmd_steam)

    t = sub.add_parser("selftest", help="一键自动化测试（可用性/取数/状态码/报错），打印报告")
    t.add_argument("--deep", action="store_true", help="追加完整真网验证（较慢）")
    t.add_argument("--dev", action="store_true", help="以开发者模式身份运行（默认自动判定）")
    t.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    t.add_argument("--text", action="store_true", help="输出人读文本（默认）")
    t.add_argument("--output", default=None, help="把 JSON 报告写入文件")
    t.add_argument("--quiet", action="store_true", help="不打印进度行，只出报告")
    t.set_defaults(func=cmd_selftest)

    g = sub.add_parser("gui", help="启动图形界面")
    g.set_defaults(func=cmd_gui)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
