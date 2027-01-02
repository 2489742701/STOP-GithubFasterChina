"""Steam 本地反代：类 Steam++ 的最小闭环（TLS 终止 + Host 路由 + 剥 SNI）。

原理（与社区方案一致，但只用标准库 + openssl 命令行实现）：

1. 把白名单域名的系统 hosts 条目指向 ``127.0.0.1``（先备份原文件）；
2. 本程序在 ``127.0.0.1:<port>`` 起 TLS 服务，客户端（浏览器 / Steam）
   与本地这条连接完成握手——证书由本机生成的 CA 签发，需要系统信任该 CA；
3. 终止 TLS 后读取 HTTP 请求，按 **Host** 选一个干净的上游 IP，向上游发起
   新连接时 **不发送 SNI**（只带 Host 头），从而绕开 SNI 层阻断；
4. 把上游响应原样写回客户端。

与「窄隧道」的关系：窄隧道只改 DNS 解析结果（不接管连接）；本模块进一步接管
TCP/TLS，是可选的更强档，改动面也更大（写 hosts、需要本地 CA 被系统信任），
因此做成**显式开关、默认关闭**，停用即还原 hosts、停监听。

边界（如实说明，别当商业软件承诺）：

- 只代理白名单域名，其他流量一律不碰；
- CA 私钥只落在本机配置目录（**不进仓库**）；Windows 下可用 ``--trust-ca``
  尝试导入根存储（需管理员），否则客户端需手动信任；
- v1 只处理 HTTP/1.1 请求（GET/POST 等，按 ``Content-Length`` 读 body），
  **不支持 WebSocket Upgrade 透传**——依赖 WS 的功能（社区聊天等）会失败；
- 上游地址来自 ``data/generated`` 的地址池 / 固定表，测速结果缓存在本地
  状态文件（同样不进仓库）。
"""
from __future__ import annotations

import json
import logging
import re
import socket
import socketserver
import ssl
import subprocess  # nosec B404 - 仅用于调用 openssl/powershell 固定命令
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import config, hosts_io, probe

log = logging.getLogger(__name__)

HOP_BY_HOP = {"connection", "proxy-connection", "keep-alive", "te", "trailer",
              "transfer-encoding", "upgrade"}
DEFAULT_MARKERS = ("# ghaccel-steam:start", "# ghaccel-steam:end")


# ------------------------------------------------------------------ 配置与路径
def config_path() -> Path:
    return Path(config.ROOT) / "data" / "steam_proxy.json"


def load_config(path: Path | str | None = None) -> dict:
    p = Path(path) if path else config_path()
    cfg = json.loads(p.read_text(encoding="utf-8"))
    cfg.setdefault("listen_host", "127.0.0.1")
    cfg.setdefault("listen_port", 443)
    cfg.setdefault("timeout_sec", 15.0)
    cfg.setdefault("max_body_bytes", 8 * 1024 * 1024)
    cfg.setdefault("cert_valid_days", 3650)
    cfg.setdefault("ca_name", "ghaccel-steam-ca")
    cfg.setdefault("speed_path", "/")
    cfg.setdefault("hosts_block_start", DEFAULT_MARKERS[0])
    cfg.setdefault("hosts_block_end", DEFAULT_MARKERS[1])
    return cfg


def cert_dir() -> Path:
    d = Path(config.RUNTIME_DIR) / "steam_certs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path() -> Path:
    return Path(config.RUNTIME_DIR) / "steam_proxy_speed.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, doc: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# ------------------------------------------------------------------ 证书
def _openssl(args: list[str], cwd: Path, timeout: float = 60.0) -> str:
    proc = subprocess.run(["openssl", *args], cwd=str(cwd), capture_output=True,  # nosec B603 B607 - 固定程序与参数，无外部输入
                          text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)} 失败: {proc.stderr.strip()}")
    return proc.stdout


def openssl_available() -> bool:
    try:
        proc = subprocess.run(["openssl", "version"], capture_output=True, timeout=10)  # nosec B603 B607 - 固定探测命令
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_ca(cfg: dict, log_fn=None) -> dict:
    """生成本地 CA（ecdsa P-256）。返回 {ok, dir, ca_cert, error}。"""
    log_fn = log_fn or log.info
    out = {"ok": False, "dir": str(cert_dir()), "ca_cert": None, "error": None}
    if not openssl_available():
        out["error"] = "未找到 openssl 可执行文件；请安装后重试（或手动提供 CA）"
        return out
    d = cert_dir()
    ca_key, ca_crt = d / "ca.key", d / "ca.crt"
    try:
        if not ca_key.exists():
            _openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout",
                      "-out", ca_key.name], d)
            log_fn(f"[steam-proxy] 已生成 CA 私钥: {ca_key}")
        if not ca_crt.exists():
            days = int(cfg.get("cert_valid_days", 3650))
            _openssl(["req", "-x509", "-new", "-key", ca_key.name, "-sha256",
                      "-days", str(days), "-subj", f"/CN={cfg['ca_name']}",
                      "-out", ca_crt.name], d)
            log_fn(f"[steam-proxy] 已生成 CA 证书: {ca_crt}")
        out.update(ok=True, ca_cert=str(ca_crt))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        out["error"] = repr(exc)
        log.warning("[steam-proxy] CA 准备失败: %r", exc)
    return out


def ensure_server_cert(domain: str, cfg: dict, log_fn=None) -> dict:
    """为单个域名签发证书（SAN=DNS:domain），返回 {ok, cert, key, error}。"""
    log_fn = log_fn or log.info
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", domain)
    d = cert_dir()
    crt, key = d / f"{safe}.crt", d / f"{safe}.key"
    out = {"ok": False, "cert": None, "key": None, "error": None}
    if crt.exists() and key.exists():
        return {"ok": True, "cert": str(crt), "key": str(key), "error": None}
    ca = ensure_ca(cfg, log_fn=log_fn)
    if not ca["ok"]:
        return {"ok": False, "cert": None, "key": None, "error": ca["error"]}
    try:
        csr = d / f"{safe}.csr"
        ext = d / f"{safe}.ext"
        _openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout",
                  "-out", key.name], d)
        _openssl(["req", "-new", "-key", key.name, "-subj", f"/CN={domain}",
                  "-out", csr.name], d)
        ext.write_text(f"subjectAltName=DNS:{domain}\n", encoding="utf-8")
        days = int(cfg.get("cert_valid_days", 3650))
        _openssl(["x509", "-req", "-in", csr.name, "-CA", "ca.crt", "-CAkey",
                  "ca.key", "-CAcreateserial", "-out", crt.name, "-days", str(days),
                  "-sha256", "-extfile", ext.name], d)
        out.update(ok=True, cert=str(crt), key=str(key))
        log_fn(f"[steam-proxy] 已签发证书: {domain}")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        out["error"] = repr(exc)
        log.warning("[steam-proxy] 签发 %s 证书失败: %r", domain, exc)
    return out


def trust_ca(cfg: dict, log_fn=None) -> dict:
    """尽力把 CA 公钥装进系统根存储（Windows 需管理员；其他平台给出手工指引）。"""
    log_fn = log_fn or log.info
    ca = ensure_ca(cfg, log_fn=log_fn)
    if not ca["ok"]:
        return {"ok": False, "installed": False, "hint": ca["error"]}
    msg = (f"CA 证书在 {ca['ca_cert']}；\n"
           f"  Windows（管理员）: Import-Certificate -FilePath '{ca['ca_cert']}' "
           f"-CertStoreLocation Cert:\\LocalMachine\\Root\n"
           f"  Linux: sudo cp '{ca['ca_cert']}' /usr/local/share/ca-certificates/ghaccel-steam-ca.crt "
           f"&& sudo update-ca-certificates\n"
           f"  测试也可直接用 curl -k 跳过校验。")
    if sys.platform.startswith("win"):
        try:
            ps = ["powershell", "-NoProfile", "-Command",
                  f"Import-Certificate -FilePath '{ca['ca_cert']}' "
                  f"-CertStoreLocation Cert:\\LocalMachine\\Root | Out-Null"]
            proc = subprocess.run(ps, capture_output=True, text=True, timeout=60)  # nosec B603 B607 - 固定 PowerShell 命令，路径来自本机 CA 文件
            if proc.returncode == 0:
                return {"ok": True, "installed": True, "hint": "已尝试导入 LocalMachine\\Root"}
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("[steam-proxy] 导入 CA 失败: %r", exc)
    return {"ok": True, "installed": False, "hint": msg}


def build_tls_contexts(domains: list[str], cfg: dict, log_fn=None) -> tuple:
    """每个域名一个 SSLContext（证书不同），返回 (默认上下文, {domain: ctx})。"""
    contexts: dict[str, ssl.SSLContext] = {}
    for d in domains:
        r = ensure_server_cert(d, cfg, log_fn=log_fn)
        if not r["ok"]:
            continue
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(r["cert"], r["key"])
        contexts[d.lower().rstrip(".")] = ctx
    if not contexts:
        raise RuntimeError("没有可用证书（openssl 生成失败？），无法启动 TLS 监听")
    default_ctx = next(iter(contexts.values()))
    default_ctx.sni_callback = lambda ssock, name, _c: _on_sni(ssock, name, contexts)
    return default_ctx, contexts


def _on_sni(ssock, server_name: str | None, contexts: dict):
    if server_name:
        ctx = contexts.get(server_name.lower().rstrip("."))
        if ctx is not None:
            ssock.context = ctx
    return None


# ------------------------------------------------------------------ 上游池与测速
def load_upstream_pool(gen_dir=None) -> dict[str, list[str]]:
    """候选上游 IP：地址池（selected_hosts，其次 upstreams）→ 固定表兜底。"""
    pool: dict[str, list[str]] = {}
    from .dns_server import load_pinned_from_generated
    try:
        pinned = load_pinned_from_generated(gen_dir)
    except Exception:  # noqa: BLE001 - 探测产物缺失不该让测速崩溃
        pinned = {}
    gen = Path(gen_dir) if gen_dir else Path(config.GENERATED_DIR)
    doc_path = gen / "steam_upstreams.json"
    if doc_path.exists():
        try:
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
            for domain, block in (doc.get("domains") or {}).items():
                ips = [r["ip"] for r in (block.get("selected_hosts") or []) if r.get("ip")]
                ips += [r["ip"] for r in (block.get("selected_upstreams") or []) if r.get("ip")]
                if ips:
                    pool[domain.lower().rstrip(".")] = ips
        except (OSError, ValueError) as exc:
            # 旧产物损坏不该让测速/代理崩溃，留痕即可
            log.debug("[steam-proxy] 读取地址池产物失败（忽略）: %r", exc)
    for domain, ip in pinned.items():
        pool.setdefault(domain.lower().rstrip("."), [])
        if ip not in pool[domain.lower().rstrip(".")]:
            pool[domain.lower().rstrip(".")].append(ip)
    return pool


def load_best() -> dict:
    p = state_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("best") or {}
        except (OSError, ValueError):
            return {}
    return {}


def speed(cfg: dict, domains: list[str] | None = None, log_fn=None) -> dict:
    """对候选 IP 逐个做 GET 实测（状态码 + 是否取到内容 + 延迟），结果落盘并给出每域最优。"""
    log_fn = log_fn or log.info
    targets = [d for d in (domains or cfg["domains"])]
    pool = load_upstream_pool()
    rows: list[dict] = []
    for domain in targets:
        for ip in pool.get(domain.lower().rstrip("."), []):
            try:
                r = probe.http_get_probe(ip, domain, path=cfg.get("speed_path", "/"),
                                         timeout=float(cfg.get("timeout_sec", 15.0)),
                                         sni_mode="with_sni")
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "status": None, "latency_ms": None, "error": repr(exc)}
            row = {"domain": domain, "ip": ip, "path": cfg.get("speed_path", "/"), **r}
            rows.append(row)
            log_fn(f"[steam-speed] {domain} via {ip}: status={row.get('status')} "
                   f"body_len={row.get('body_len')} {row.get('latency_ms')}ms")
    best: dict[str, str] = {}
    for domain in targets:
        cands = sorted((r for r in rows if r["domain"] == domain and r.get("ok")),
                       key=lambda r: r.get("latency_ms") if r.get("latency_ms") is not None else 1e12)
        if cands:
            best[domain] = cands[0]["ip"]
    doc = {"measured_at": _now(), "path": cfg.get("speed_path", "/"), "best": best, "rows": rows}
    _atomic_write_json(state_path(), doc)
    return doc


# ------------------------------------------------------------------ 请求处理
def parse_request_head(raw: bytes) -> dict | None:
    """解析请求头字节，返回 {method,target,version,headers,body}；不合法返回 None。"""
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return None
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split()
    if len(parts) != 3:
        return None
    headers = []
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers.append((k.strip(), v.strip()))
    return {"method": parts[0], "target": parts[1], "version": parts[2],
            "headers": headers, "body": body}


def header_value(headers: list[tuple[str, str]], name: str) -> str | None:
    low = name.lower()
    for k, v in headers:
        if k.lower() == low:
            return v
    return None


def build_upstream_request(req: dict, host: str) -> bytes:
    """把客户端请求改写为发往上游 IP 的请求：origin-form + Host + Connection: close。"""
    target = req["target"]
    if target.startswith("http://") or target.startswith("https://"):
        parts = urlsplit(target)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
    lines = [f"{req['method']} {target} {req['version']}"]
    for k, v in req["headers"]:
        if k.lower() in HOP_BY_HOP:
            continue
        lines.append(f"{k}: {v}")
    lines.append(f"Host: {host}")
    lines.append("Connection: close")
    head = "\r\n".join(lines).encode("latin-1") + b"\r\n\r\n"
    return head + req.get("body", b"")


def read_response_all(sock, timeout: float) -> bytes:
    sock.settimeout(timeout)
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(8192)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def forward_once(ip: str, domain: str, req: dict, cfg: dict) -> bytes | None:
    """连上游 IP：TLS 不带 SNI，只靠 Host 路由；返回完整响应字节。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # nosec B323 - 上游证书不适用（无 SNI/直连 IP），只判可达性
    sock = socket.create_connection((ip, 443), timeout=float(cfg.get("timeout_sec", 15.0)))
    try:
        # CodeQL py/insecure-protocol：有意为之——此连接的作用正是「不带 SNI、只带 Host」，
        # 用于绕开 SNI 层阻断；见 SECURITY.md 与本模块 docstring。
        ssock = ctx.wrap_socket(sock)  # 故意不传 server_hostname
        ssock.sendall(build_upstream_request(req, domain))
        return read_response_all(ssock, float(cfg.get("timeout_sec", 15.0)))
    finally:
        try:
            sock.close()
        except OSError as exc:
            log.debug("[steam-proxy] 关闭上游 socket 失败（忽略）: %r", exc)


# ------------------------------------------------------------------ 服务
class _Handler(socketserver.BaseRequestHandler):
    def handle(self):  # noqa: D401
        srv = self.server
        cfg = srv.cfg
        try:
            ssock = srv.tls_context.wrap_socket(self.request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            log.debug("[steam-proxy] TLS 握手失败: %r", exc)
            return
        try:
            ssock.settimeout(float(cfg.get("timeout_sec", 15.0)))
            domain = (getattr(ssock, "server_hostname", None) or "").lower().rstrip(".")
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 65536:
                chunk = ssock.recv(4096)
                if not chunk:
                    return
                raw += chunk
            req = parse_request_head(raw)
            if req is None:
                return
            length = 0
            try:
                length = int(header_value(req["headers"], "Content-Length") or 0)
            except ValueError:
                length = 0
            limit = int(cfg.get("max_body_bytes", 8 * 1024 * 1024))
            while len(req["body"]) < min(length, limit):
                chunk = ssock.recv(min(4096, min(length, limit) - len(req["body"])))
                if not chunk:
                    break
                req["body"] += chunk
            host_hdr = header_value(req["headers"], "Host")
            if not domain and host_hdr:
                domain = host_hdr.split(":")[0].lower().rstrip(".")
            if domain not in srv.allowed:
                log.info("[steam-proxy] 拒绝非白名单域名: %s", domain or "-")
                return
            resp = None
            last_err = None
            for ip in srv.candidates_for(domain):
                try:
                    resp = forward_once(ip, domain, req, cfg)
                    if resp:
                        break
                except Exception as exc:  # noqa: BLE001 - 换下一个上游重试
                    last_err = repr(exc)
                    log.debug("[steam-proxy] 上游 %s 失败，换下一个: %s", ip, last_err)
            if resp is None:
                log.warning("[steam-proxy] %s 全部上游不可用: %s", domain, last_err)
                body = b"ghaccel steam-proxy: all upstreams failed"
                resp = (b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                        b"Content-Length: " + str(len(body)).encode() +
                        b"\r\nConnection: close\r\n\r\n" + body)
            ssock.sendall(resp)
        except (socket.timeout, OSError, ssl.SSLError) as exc:
            log.debug("[steam-proxy] 连接处理结束: %r", exc)
        finally:
            try:
                ssock.close()
            except OSError as exc:
                log.debug("[steam-proxy] 关闭客户端 socket 失败（忽略）: %r", exc)


class SteamProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: dict, log_fn=None):
        self.cfg = cfg
        self.allowed = {d.lower().rstrip(".") for d in cfg["domains"]}
        self.pool = load_upstream_pool()
        self.best = load_best()
        self.tls_context, self.contexts = build_tls_contexts(list(self.allowed), cfg,
                                                             log_fn=log_fn or log.info)
        host = cfg.get("listen_host", "127.0.0.1")
        port = int(cfg.get("listen_port", 443))
        super().__init__((host, port), _Handler)
        self.host, self.port = host, port

    def candidates_for(self, domain: str) -> list[str]:
        """优先上次测速选出的最优 IP，其余候选随后兜底。"""
        ips = list(self.pool.get(domain, []))
        prefer = self.best.get(domain)
        if prefer and prefer in ips:
            ips.remove(prefer)
            ips.insert(0, prefer)
        elif prefer:
            ips.insert(0, prefer)
        return ips


def start_server(cfg: dict, log_fn=None) -> SteamProxyServer:
    server = SteamProxyServer(cfg, log_fn=log_fn)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                              daemon=True)
    thread.start()
    return server


# ------------------------------------------------------------------ hosts 注入 / 还原
def hosts_block_text(cfg: dict) -> str:
    return "\n".join(f"127.0.0.1 {d}" for d in cfg["domains"]) + "\n"


def hosts_block_present(text: str, cfg: dict) -> bool:
    return cfg.get("hosts_block_start", DEFAULT_MARKERS[0]) in text


def inject_hosts(cfg: dict, log_fn=None) -> dict:
    """把白名单域名指向 127.0.0.1（自定义标记段，不动用户其他条目；先备份）。"""
    log_fn = log_fn or log.info
    start = cfg.get("hosts_block_start", DEFAULT_MARKERS[0])
    end = cfg.get("hosts_block_end", DEFAULT_MARKERS[1])
    path = hosts_io.system_hosts_path()
    current = hosts_io.read_system_hosts(path)
    changed = False
    if hosts_block_present(current, cfg):
        current = hosts_io.strip_block(current, start, end)
    backup = hosts_io.backup(path)
    new = hosts_io.insert_block(current, hosts_block_text(cfg), start, end)
    hosts_io.atomic_write(path, new)
    changed = new != current
    log_fn(f"[steam-proxy] hosts 已注入 {len(cfg['domains'])} 个域名"
           f"（备份: {backup}）")
    return {"ok": True, "path": path, "backup": str(backup) if backup else None,
            "changed": changed}


def restore_hosts(cfg: dict, log_fn=None) -> dict:
    log_fn = log_fn or log.info
    start = cfg.get("hosts_block_start", DEFAULT_MARKERS[0])
    end = cfg.get("hosts_block_end", DEFAULT_MARKERS[1])
    path = hosts_io.system_hosts_path()
    current = hosts_io.read_system_hosts(path)
    new = hosts_io.strip_block(current, start, end)
    hosts_io.atomic_write(path, new)
    log_fn("[steam-proxy] hosts 段已移除")
    return {"ok": True, "path": path, "removed": new != current}


def status(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    current = ""
    try:
        current = hosts_io.read_system_hosts()
    except OSError as exc:
        log.debug("[steam-proxy] 读取系统 hosts 失败: %r", exc)
    return {
        "listen": {"host": cfg.get("listen_host"), "port": cfg.get("listen_port")},
        "domains": list(cfg["domains"]),
        "hosts_block_present": hosts_block_present(current, cfg),
        "ca_ready": (cert_dir() / "ca.crt").exists(),
        "best_upstreams": load_best(),
    }
