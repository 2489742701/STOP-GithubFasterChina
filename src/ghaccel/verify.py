"""真网验证：干净 IP / 干净 DNS / DoH 可用性。

关键设计：验证在哪个网络执行，结论就属于哪个网络。同一套函数服务于
云端 runner（ubuntu/self-hosted）、定时 Action 和用户本机的 CLI/GUI，
避免"云端测得好好的、用户网络里却不行"的假结论。

仅依赖标准库：DNS 用自写的 UDP 报文构造/解析（支持压缩指针），
不引入 dnspython；DoH 用 urllib 走 JSON API。
"""
from __future__ import annotations

import platform
import random
import socket
import ssl
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

QT_A = 1


# ---------------------------------------------------------------- DNS over UDP
def _encode_qname(domain: str) -> bytes:
    out = bytearray()
    for label in domain.strip(".").split("."):
        raw = label.encode("idna") if any(ord(c) > 127 for c in label) else label.encode()
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def build_dns_query(domain: str, qtype: int = QT_A) -> tuple[int, bytes]:
    """构造递归查询报文，返回 (事务ID, 报文)。"""
    tid = random.randint(0, 0xFFFF)
    header = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)  # RD=1
    return tid, header + _encode_qname(domain) + struct.pack(">HH", qtype, 1)


def _skip_name(data: bytes, pos: int) -> int:
    """跳过域名（含 0xC0 压缩指针），返回结束后位置。"""
    while pos < len(data):
        length = data[pos]
        if length == 0:
            return pos + 1
        if length & 0xC0 == 0xC0:
            return pos + 2
        pos += 1 + length
    raise ValueError("truncated dns name")


def parse_dns_response(data: bytes, tid: int) -> tuple[list[str], int]:
    """解析响应，返回 (A记录IP列表, rcode)。"""
    if len(data) < 12:
        return [], -1
    rid, flags, qdcount, ancount, _nscount, _arcount = struct.unpack(">HHHHHH", data[:12])
    if rid != tid or not flags & 0x8000:
        return [], -2
    rcode = flags & 0x000F
    if rcode != 0:
        # 服务端明确报错（NXDOMAIN 等）：不采信后续答案
        return [], rcode
    pos = 12
    for _ in range(qdcount):
        pos = _skip_name(data, pos)
        pos += 4
    ips: list[str] = []
    for _ in range(ancount):
        pos = _skip_name(data, pos)
        if pos + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        rdata = data[pos:pos + rdlength]
        pos += rdlength
        if rtype == QT_A and rdlength == 4:
            ips.append(socket.inet_ntoa(rdata))
    return ips, rcode


def dns_query(server: str, domain: str, qtype: int = QT_A, timeout: float = 4.0,
              retries: int = 1) -> dict:
    """向指定 DNS 服务器查询 A 记录。用于验证"某个公共 DNS 干不干净"。"""
    started = time.perf_counter()
    last_err = None
    for attempt in range(retries + 1):
        tid, packet = build_dns_query(domain, qtype)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            sock.sendto(packet, (server, 53))
            data, _addr = sock.recvfrom(4096)
            ips, rcode = parse_dns_response(data, tid)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            return {
                "ok": bool(ips),
                "ips": ips,
                "rcode": rcode,
                "latency_ms": elapsed,
                "error": None if ips else f"rcode={rcode}",
            }
        except Exception as exc:  # noqa: BLE001
            last_err = repr(exc)
            if attempt < retries:
                time.sleep(0.3)
        finally:
            sock.close()
    return {"ok": False, "ips": [], "rcode": None,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": last_err}


# --------------------------------------------------------------- IP / TLS 探测
def check_tcp(ip: str, port: int = 443, timeout: float = 4.0) -> dict:
    started = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
        return {"ok": True, "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": repr(exc)}
    finally:
        sock.close()


def check_tls(ip: str, domain: str, port: int = 443, timeout: float = 5.0) -> dict:
    """对 IP 发起 TLS 握手并校验证书是否覆盖该域名。

    证书校验失败（过期/域名不匹配）视为"不干净"的一种：要么节点已失效，
    要么是劫持后的假证书。
    """
    started = time.perf_counter()
    ctx = ssl.create_default_context()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
        with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
            cert = ssock.getpeercert()
            names = set()
            for _, san in cert.get("subjectAltName", []):
                if _.lower().startswith("dns"):
                    names.add(san.lower())
            subject = dict(x[0] for x in cert.get("subject", []))
            cn = str(subject.get("commonName", "")).lower()
            if cn:
                names.add(cn)
        return {"ok": True, "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "cert_names": sorted(names), "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "cert_names": [], "error": repr(exc)}
    finally:
        try:
            sock.close()
        except OSError:
            pass


def verify_ip_for_domain(ip: str, domain: str, port: int, timeout: float,
                         check_certificate: bool = True) -> dict:
    tcp = check_tcp(ip, port=port, timeout=timeout)
    out = {"ip": ip, "domain": domain, "tcp_ok": tcp["ok"], "tcp_ms": tcp["latency_ms"],
           "tls_ok": None, "cert_names": [], "error": tcp["error"]}
    if tcp["ok"] and check_certificate:
        tls = check_tls(ip, domain, port=port, timeout=timeout + 1)
        out["tls_ok"] = tls["ok"]
        out["cert_names"] = tls["cert_names"]
        out["tls_ms"] = tls["latency_ms"]
        if not tls["ok"]:
            out["error"] = tls["error"]
    return out


def check_doh(url_template: str, name: str, timeout: float = 8.0) -> dict:
    """通过 DoH JSON API 查询 A 记录，验证端点可用且能正确解析。

    Cloudflare 的 dns-query 只认 ``Accept: application/dns-json``；用通用
    ``application/json`` 会被它 400 掉（首轮云端实测取证），故按域名区分请求头。
    """
    from . import net  # 延迟导入，保持模块可独立测试
    from urllib.parse import urlparse

    url = url_template.format(name=name)
    headers = {"Accept": "application/dns-json"} \
        if urlparse(url).hostname == "cloudflare-dns.com" else None
    started = time.perf_counter()
    try:
        payload = net.http_get_json(url, timeout=timeout, headers=headers)
        answers = [a.get("data") for a in payload.get("Answer", []) if a.get("type") == QT_A]
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return {"ok": bool(answers), "answers": answers, "status": payload.get("Status"),
                "latency_ms": elapsed, "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "answers": [], "status": None, "error": repr(exc),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1)}


# ------------------------------------------------------------------- 汇总验证
def verify_all(cfg: dict, entries: dict[str, list[str]], checked_domains: list[str],
               doh_endpoints: list[dict], dns_servers: list[dict],
               concurrency: int | None = None, timeout: float | None = None) -> dict:
    """并发验证：hosts 关键域、DoH 端点、公共 DNS。

    返回结构化报告，由 pipeline 写入 data/generated/validation_report.json。
    """
    vcfg = cfg.get("verify", {})
    workers = concurrency or int(vcfg.get("concurrency", 12))
    tmo = float(timeout or vcfg.get("timeout_sec", 4))
    port = int(vcfg.get("ip_port", 443))

    host_jobs = [(dom, ip) for dom in checked_domains for ip in entries.get(dom, [])[:1]]
    doh_jobs = [(e, cfg.get("doh", {}).get("probe_domain", "github.com")) for e in doh_endpoints]
    dns_jobs = [(s, d) for s in dns_servers for d in cfg.get("dns", {}).get("probe_domains", ["github.com"])][:]

    host_results: list[dict] = []
    doh_results: list[dict] = []
    dns_results: list[dict] = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for dom, ip in host_jobs:
            futures.append(("host", dom, pool.submit(verify_ip_for_domain, ip, dom, port, tmo)))
        for ep, probe in doh_jobs:
            futures.append(("doh", ep.get("id"), pool.submit(check_doh, ep["url_template"], probe)))
        for srv, probe in dns_jobs:
            futures.append(("dns", srv.get("id"),
                            pool.submit(dns_query, srv["server"], probe, QT_A, tmo)))
        for kind, key, fut in futures:
            value = fut.result()
            if kind == "host":
                host_results.append(value)
            elif kind == "doh":
                doh_results.append({"id": key, **value})
            else:
                dns_results.append({"id": key, **value})

    reachable = sum(1 for r in host_results if r.get("tcp_ok"))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "environment": {
            "os": platform.platform(),
            "hostname": socket.gethostname(),
            "python": sys.version.split()[0],
        },
        "config": {"concurrency": workers, "timeout_sec": tmo, "ip_port": port,
                   "checked_domains": checked_domains},
        "hosts": {"checked": len(host_results), "reachable": reachable,
                  "failed": len(host_results) - reachable, "results": host_results},
        "doh": {"total": len(doh_results), "ok": sum(1 for r in doh_results if r["ok"]),
                "results": doh_results},
        "dns": {"total": len(dns_results), "ok": sum(1 for r in dns_results if r["ok"]),
                "results": dns_results},
        "summary": {
            "hosts_reachable_ratio": round(reachable / max(1, len(host_results)), 3),
            "doh_ok_ratio": round(sum(1 for r in doh_results if r["ok"]) / max(1, len(doh_results)), 3),
            "dns_ok_ratio": round(sum(1 for r in dns_results if r["ok"]) / max(1, len(dns_results)), 3),
        },
    }


def pick_checked_domains(cfg: dict, entries: dict[str, list[str]]) -> list[str]:
    """决定要真网验证的域名集合：源声明的必需域 + DNS 探测域（且在结果里出现）。"""
    wanted: list[str] = []
    for d in cfg.get("hosts", {}).get("required_domains", []):
        if d in entries and d not in wanted:
            wanted.append(d)
    for src in cfg.get("hosts", {}).get("sources", []):
        for d in src.get("required_domains", []):
            if d in entries and d not in wanted:
                wanted.append(d)
    for d in cfg.get("dns", {}).get("probe_domains", []):
        if d in entries and d not in wanted:
            wanted.append(d)
    return wanted
