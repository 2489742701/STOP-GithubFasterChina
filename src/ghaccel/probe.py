"""Steam 地址池探针：复刻 Steam++「干净地址发现」的那一半。

Steam++（Watt Toolkit）的加速能力来自**本地反代 + 上游 CDN IP**；GitHub Action 能自动化的
是「地址的发现、筛选与发布」，而不是代理本身。本模块实现前者，口径与仓库既有验证一致：
在哪跑就代表哪个网络（环境字段随产物落盘），不把云端读数伪装成用户网络的结论。

做法（全部参数软编码在 ``data/sources.json`` 的 ``steam.probe``）：

1. **候选发现**——用多个 DoH 端点解析各 Steam 域名，与 hosts 源给出的 IP 取并集；
2. **两态探测**——同一候选 IP 分别以「带 SNI」「不带 SNI」做 TLS 握手，再发 HEAD
   （带 Host 头）读状态码；握手通且状态码落在可接受区间才算可用；
3. **选优**——``hosts`` 池（正常带 SNI 直连，喂给 hosts/固定表）与 ``upstreams`` 池
   （只靠 Host 路由、可剥 SNI，留给未来的本地反代或本地二次测速）分别按延迟取 top_k；
4. **指纹**——若某候选「带 SNI 失败、不带 SNI 成功」，标记该域 ``sni_blocking_suspected``，
   这正是 SNI 层阻断的特征信号；
5. **保底**——某域全部候选失败时沿用上一版选择（``fallback=True``），永不把池子清空；
   整体异常时由调用方保留旧文件（本模块只在成功后产出新文档）。

边界（如实说明）：只做 TCP/TLS 握手与单字节级 HEAD 状态行，不下载内容、不转发流量、
不做 MITM、不安装任何证书。本版本**不包含**本地反代引擎——那需要常驻进程与自签根证书，
属于另一段工程；这里产出的 ``upstreams`` 池只是它的原料。
"""
from __future__ import annotations

import logging
import platform
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import verify
from .config import USER_AGENT

log = logging.getLogger(__name__)

SCHEMA = "ghaccel.steam_upstreams.v1"
DEFAULT_MODES = ("with_sni", "no_sni")
DEFAULT_ACCEPT = (200, 399)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _environment() -> dict:
    return {"os": platform.platform(), "hostname": socket.gethostname(),
            "python": sys.version.split()[0]}


# ------------------------------------------------------------------ 候选发现
def resolve_candidates(domain: str, endpoints: list[dict], timeout: float = 8.0,
                       doh_fn=None) -> tuple[list[str], list[dict]]:
    """多 DoH 端点解析同一域名，返回 (去重 IP 列表, 逐端点读数)。"""
    doh_fn = doh_fn or verify.check_doh
    ips: list[str] = []
    rows: list[dict] = []
    for ep in endpoints:
        try:
            r = doh_fn(ep.get("url_template", ""), domain, timeout)
        except Exception as exc:  # noqa: BLE001 - 单点失败不能拖垮整轮发现
            r = {"ok": False, "answers": [], "error": repr(exc)}
        rows.append({"id": ep.get("id"), **r})
        for answer in r.get("answers") or []:
            if answer and answer not in ips:
                ips.append(answer)
    return ips, rows


# ------------------------------------------------------------------ 单 IP 探测
def tls_head_probe(ip: str, host: str, port: int = 443, timeout: float = 4.0,
                   sni_mode: str = "with_sni") -> dict:
    """一次完整探测：TCP 连接 → TLS 握手（按模式决定是否携带 SNI）→ HEAD（带 Host 头）。

    不做证书校验：本模块判断的是「这个 IP 能否抵达、Host 路由是否有效」，
    证书可信度不是判据（宁可如实记下失败，不据此放行）。
    """
    started = time.perf_counter()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # nosec B323 - 探测可达性，不做信任判定
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    out = {"ip": ip, "host": host, "sni_mode": sni_mode, "handshake_ok": False,
           "status": None, "ok": False, "error": None}
    try:
        sock.connect((ip, port))
        if sni_mode == "with_sni":
            # CodeQL py/insecure-protocol 在此为已知有意行为：只判可达性与 SNI 行为，不判证书信任
            # （Security 页按「won't fix」关闭；告警号会随该处代码改动而变，以 dismiss 记录为准，理由见 SECURITY.md）
            ssock = ctx.wrap_socket(sock, server_hostname=host)
        else:
            # 此态即「剥 SNI」探测，判据同上
            ssock = ctx.wrap_socket(sock)
        out["handshake_ok"] = True
        request = (f"HEAD / HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {USER_AGENT}\r\n"
                   f"Accept: */*\r\nConnection: close\r\n\r\n")
        ssock.sendall(request.encode("ascii"))
        first = ssock.recv(512)
        status_line = first.split(b"\r\n", 1)[0].decode("latin-1", "replace").split()
        if len(status_line) >= 2 and status_line[1].isdigit():
            out["status"] = int(status_line[1])
        else:
            out["error"] = f"无法解析状态行: {first[:60]!r}"
        ssock.close()
    except Exception as exc:  # noqa: BLE001 - 探测失败本身就是一种读数
        out["error"] = repr(exc)
    finally:
        try:
            sock.close()
        except OSError as exc:
            # 关闭失败无需中断探测（端口随进程退出释放），留痕即可
            log.debug("[steam-probe] 关闭探测 socket 失败（忽略）: %r", exc)
        out["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return out


def http_get_probe(ip: str, host: str, path: str = "/", port: int = 443, timeout: float = 6.0,
                   sni_mode: str = "with_sni", max_read: int = 8192) -> dict:
    """GET 探测：握手后取状态码与一小段响应体，用于「到底能不能返回内容」的实测。"""
    started = time.perf_counter()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # nosec B323 - 与 tls_head_probe 同口径：只判可达性
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    out = {"ip": ip, "host": host, "path": path, "sni_mode": sni_mode, "ok": False,
           "handshake_ok": False, "status": None, "body_len": 0, "sample": "",
           "error": None}
    try:
        sock.connect((ip, port))
        # CodeQL py/insecure-protocol：与 tls_head_probe 同口径——只判可达性，不判证书信任
        ssock = ctx.wrap_socket(sock, server_hostname=host) if sni_mode == "with_sni" \
            else ctx.wrap_socket(sock)
        out["handshake_ok"] = True
        request = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {USER_AGENT}\r\n"
                   f"Accept: */*\r\nConnection: close\r\n\r\n")
        ssock.sendall(request.encode("ascii"))
        chunks: list[bytes] = []
        total = 0
        while total < max_read:
            try:
                chunk = ssock.recv(min(4096, max_read - total))
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        head, _, body = data.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace").split()
        if len(status_line) >= 2 and status_line[1].isdigit():
            out["status"] = int(status_line[1])
            out["ok"] = True
            out["body_len"] = len(data) - len(head) - 4 if len(data) > len(head) else 0
            out["sample"] = body[:160].decode("utf-8", "replace")
        else:
            out["error"] = f"无法解析状态行: {head[:60]!r}"
        ssock.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = repr(exc)
    finally:
        try:
            sock.close()
        except OSError as exc:
            log.debug("[steam-probe] 关闭 GET 探测 socket 失败（忽略）: %r", exc)
        out["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return out


def probe_ip(ip: str, host: str, *, modes=DEFAULT_MODES, samples: int = 2, port: int = 443,
             timeout: float = 4.0, accept: tuple = DEFAULT_ACCEPT, tls_fn=None) -> dict:
    """对单个候选 IP 做多轮、多 SNI 态探测并汇总。

    ``hosts_ok``＝带 SNI 可用（正常直连）；``upstream_ok``＝不带 SNI 也可用
    （Host 路由有效，可供未来反代剥 SNI 使用）。
    """
    tls_fn = tls_fn or tls_head_probe
    lo, hi = accept
    rows: list[dict] = []
    for mode in modes:
        for _ in range(max(1, int(samples))):
            rows.append(tls_fn(ip, host, port=port, timeout=timeout, sni_mode=mode))

    by_mode: dict[str, dict] = {}
    for mode in modes:
        group = [r for r in rows if r["sni_mode"] == mode]
        good = [r for r in group if r["handshake_ok"] and r["status"] is not None
                and lo <= r["status"] <= hi]
        by_mode[mode] = {
            "ok": bool(good),
            "latency_ms": min((r["latency_ms"] for r in good), default=None),
            "status": good[0]["status"] if good else None,
            "samples": len(group),
            "errors": [r["error"] for r in group if r["error"]][:2],
        }
    latencies = [m["latency_ms"] for m in by_mode.values() if m["latency_ms"] is not None]
    return {"ip": ip, "modes": by_mode,
            "hosts_ok": bool(by_mode.get("with_sni", {}).get("ok")),
            "upstream_ok": bool(by_mode.get("no_sni", {}).get("ok")),
            "latency_ms": min(latencies) if latencies else None}


# ------------------------------------------------------------------ 结果整理
def capped_union(rows: list[dict], seeds: list[str], max_total: int,
                  per_endpoint: int = 4) -> list[str]:
    """按「每端点限量 + 总量上限」合并候选。

    不做限量的话，返回答案多的那个解析器（如 alidns）会挤满整个候选表，
    其他解析器和 hosts 源给出的地址永远轮不到探测——首轮云端产物里
    api.steampowered.com 的 8 个候选全是 alidns 的，Google/Cloudflare 与
    hosts 源的地址被截断在池外，实测那些地址握手是通的。这个函数就是修它。
    """
    out: list[str] = []
    for row in rows:
        for ip in (row.get("answers") or [])[:max(1, int(per_endpoint))]:
            if ip and ip not in out:
                out.append(ip)
    for ip in seeds:
        if ip and ip not in out:
            out.append(ip)
    return out[:max(1, int(max_total))]


def build_domain_block(domain: str, results: list[dict], pcfg: dict,
                       previous_block: dict | None = None) -> dict:
    """把一个域的探测行整理成产物块；无可用时回落到上一版选择。"""
    top_k = int(pcfg.get("top_k_per_domain", 3))
    hosts = sorted((r for r in results if r.get("hosts_ok")),
                   key=lambda r: r.get("latency_ms") if r.get("latency_ms") is not None else 1e12)
    ups = sorted((r for r in results if r.get("upstream_ok")),
                 key=lambda r: r.get("latency_ms") if r.get("latency_ms") is not None else 1e12)
    block = {
        "candidates": len(results),
        "usable_hosts": len(hosts),
        "usable_upstreams": len(ups),
        "selected_hosts": [
            {"ip": r["ip"], "latency_ms": r["modes"].get("with_sni", {}).get("latency_ms"),
             "status": r["modes"].get("with_sni", {}).get("status")} for r in hosts[:top_k]],
        "selected_upstreams": [
            {"ip": r["ip"], "latency_ms": r["modes"].get("no_sni", {}).get("latency_ms"),
             "status": r["modes"].get("no_sni", {}).get("status")} for r in ups[:top_k]],
        "sni_blocking_suspected": any((not r.get("hosts_ok")) and r.get("upstream_ok")
                                      for r in results),
        "fallback": False,
        "probes": [
            {"ip": r["ip"], "hosts_ok": bool(r.get("hosts_ok")),
             "upstream_ok": bool(r.get("upstream_ok")), "latency_ms": r.get("latency_ms"),
             "status_with_sni": r.get("modes", {}).get("with_sni", {}).get("status"),
             "status_no_sni": r.get("modes", {}).get("no_sni", {}).get("status"),
             "errors": [e for m in r.get("modes", {}).values()
                        for e in (m.get("errors") or [])][:3]} for r in results],
    }
    # 保底：本域没有任何可用地址时，沿用上一版（绝不把池子清空）；
    # 仅当上一版确实有选择才记 fallback——上一版也空就不是"沿用"，不冒充。
    if not block["selected_hosts"] and previous_block \
            and pcfg.get("fallback_keep_previous", True):
        prev_hosts = list(previous_block.get("selected_hosts") or [])
        prev_ups = list(previous_block.get("selected_upstreams") or [])
        if prev_hosts or prev_ups:
            block["selected_hosts"] = prev_hosts
            block["selected_upstreams"] = prev_ups
            block["fallback"] = True
    return block


# ------------------------------------------------------------------ 整池
def build_pool(cfg: dict, seed_entries: dict[str, list[str]], *, previous: dict | None = None,
               doh_fn=None, tls_fn=None, log_fn=None) -> dict:
    """跑完整地址池：候选发现（DoH ∪ hosts 源）→ 两态探测 → 选优/回落，返回产物文档。"""
    log_fn = log_fn or log.info
    scfg = cfg.get("steam", {})
    pcfg = scfg.get("probe", {})
    workers = max(1, int(pcfg.get("concurrency", 8)))
    timeout = float(pcfg.get("timeout_sec", 4.0))
    modes = tuple(pcfg.get("sni_modes", DEFAULT_MODES))
    samples = max(1, int(pcfg.get("samples_per_ip", 2)))
    port = int(pcfg.get("port", 443))
    accept = tuple(pcfg.get("accept_status", DEFAULT_ACCEPT))
    max_cand = int(pcfg.get("max_candidates_per_domain", 12))
    per_ep = int(pcfg.get("per_endpoint_candidates", 4))

    endpoint_ids = set(pcfg.get("doh_endpoints") or [])
    endpoints = [e for e in cfg.get("doh", {}).get("endpoints", [])
                 if not endpoint_ids or e.get("id") in endpoint_ids]

    domains = list(dict.fromkeys(list(scfg.get("domains", [])) + list(seed_entries.keys())))
    prev_domains = (previous or {}).get("domains") or {}

    # ① 候选发现：域 × DoH 端点并发，结果与 hosts 源给出的 IP 取并集
    cand_map: dict[str, list[str]] = {}
    lookup_rows: dict[str, list[dict]] = {}
    if endpoints and domains:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(domains)))) as pool:
            futs = {d: pool.submit(resolve_candidates, d, endpoints, timeout, doh_fn)
                    for d in domains}
            for d, fut in futs.items():
                try:
                    _ips, rows = fut.result()
                except Exception as exc:  # noqa: BLE001 - 单域失败按空候选处理
                    rows = [{"id": None, "ok": False, "answers": [],
                             "error": repr(exc)}]
                cand_map[d] = capped_union(rows, seed_entries.get(d, []), max_cand, per_ep)
                lookup_rows[d] = rows
    else:
        for d in domains:
            cand_map[d] = capped_union([], seed_entries.get(d, []), max_cand, per_ep)

    # ② 两态探测：域 × 候选并发
    jobs = [(d, ip) for d in domains for ip in cand_map.get(d, [])]
    probed: dict[tuple[str, str], dict] = {}
    if jobs:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
            futs = [pool.submit(probe_ip, ip, d, modes=modes, samples=samples, port=port,
                                timeout=timeout, accept=accept, tls_fn=tls_fn)
                    for d, ip in jobs]
            for (d, ip), fut in zip(jobs, futs):
                try:
                    probed[(d, ip)] = fut.result()
                except Exception as exc:  # noqa: BLE001 - 单候选失败按不可用处理
                    probed[(d, ip)] = {"ip": ip, "modes": {}, "hosts_ok": False,
                                       "upstream_ok": False, "latency_ms": None,
                                       "error": repr(exc)}

    grouped: dict[str, list[dict]] = {d: [] for d in domains}
    for (d, ip), row in probed.items():
        grouped.setdefault(d, []).append(row)

    blocks: dict[str, dict] = {}
    for d in domains:
        try:
            blocks[d] = build_domain_block(d, grouped.get(d, []), pcfg,
                                           previous_block=prev_domains.get(d))
        except Exception as exc:  # noqa: BLE001 - 单域整理失败也要留痕、走保底
            blocks[d] = {"candidates": 0, "usable_hosts": 0, "usable_upstreams": 0,
                         "selected_hosts": [], "selected_upstreams": [],
                         "sni_blocking_suspected": False, "fallback": True,
                         "error": repr(exc)}

    hosts_sel = sum(len(b.get("selected_hosts") or []) for b in blocks.values())
    ups_sel = sum(len(b.get("selected_upstreams") or []) for b in blocks.values())
    doc = {
        "schema": SCHEMA,
        "generated_at": _now(),
        "environment": _environment(),
        "config": {"top_k_per_domain": pcfg.get("top_k_per_domain", 3),
                   "samples_per_ip": samples, "sni_modes": list(modes),
                   "timeout_sec": timeout, "accept_status": list(accept)},
        "domains": blocks,
        "doh": lookup_rows,
        "summary": {
            "domains": len(blocks),
            "hosts_selected": hosts_sel,
            "upstreams_selected": ups_sel,
            "fallback_domains": [d for d, b in blocks.items() if b.get("fallback")],
            "sni_blocking_suspected": [d for d, b in blocks.items()
                                       if b.get("sni_blocking_suspected")],
            "ok": bool(blocks) and all((b.get("selected_hosts") or []) for b in blocks.values()),
        },
    }
    log_fn("[steam-probe] domains=%d candidates=%d hosts=%d upstreams=%d fallback=%s",
           len(blocks), len(jobs), hosts_sel, ups_sel,
           ",".join(doc["summary"]["fallback_domains"]) or "-")
    return doc
