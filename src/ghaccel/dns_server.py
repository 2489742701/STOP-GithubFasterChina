"""本地 DNS 解析器：窄隧道的「DNS 半层」。

设计目标（回应"不要全局代理，只做 DNS 与 IP 定向加速"）：
- 只接管 **域名解析**，不转发任何 TCP 流量、不设系统代理——所以不会像全局/TUN 那样
  把整台机器的流量劫持走；
- GitHub / Steam 相关域名命中「已验证干净 IP」固定表（来自 data/generated，由云端
  Action 真网验证后产出），直接应答，绕开被污染的 DNS；
- 其余域名用同样经过验证的公共 DNS 递归解析，行为与普通公共 DNS 一致；
- 进程模型是应用内的后台线程，监听 127.0.0.1:<port>（默认 53），可随启用/停用启停。

边界（如实说明）：Windows 没有「按进程指定 DNS」的原生能力——本模块影响的是
系统 DNS 指向，因此对所有程序生效；"只对 GitHub/Steam 生效"是通过**解析结果**
实现的（只有这些域名返回干净 IP），而不是流量层面的选择性。
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from pathlib import Path

from .verify import dns_query

log = logging.getLogger(__name__)

QT_A = 1
QT_AAAA = 28
DEFAULT_TTL = 60


# ---------------------------------------------------------------- 报文工具
def parse_question(data: bytes) -> tuple | None:
    """解析请求的 question 段，返回 (tid, 域名, qtype, question原始字节)；非标准查询返回 None。"""
    if len(data) < 12:
        return None
    tid, flags, qdcount = struct.unpack(">HHH", data[:6])
    if qdcount != 1 or not flags & 0x0100 or flags & 0x8000:
        # 只处理标准查询（RD=1、非响应报文、单问题）
        return None
    pos, labels = 12, []
    try:
        while True:
            length = data[pos]
            if length == 0:
                pos += 1
                break
            if length & 0xC0:
                return None  # 请求里不应出现压缩指针
            labels.append(data[pos + 1:pos + 1 + length].decode("ascii", "replace"))
            pos += 1 + length
        qtype, _qclass = struct.unpack(">HH", data[pos:pos + 4])
    except (IndexError, struct.error):
        return None
    return tid, ".".join(labels), qtype, data[12:pos + 4]


def build_response(question_raw: bytes, tid: int, ips: list[str], rcode: int = 0,
                    qtype: int = QT_A) -> bytes:
    """构造响应：A 记录逐条填充（仅 A 查询带答案），未知/失败给空 NOERROR。"""
    flags = 0x8000 | 0x0100 | 0x0400 | (rcode & 0x0F)  # QR|RD|AA|rcode
    answers = b""
    ancount = 0
    if qtype == QT_A:
        for ip in ips:
            try:
                rdata = socket.inet_aton(ip)
            except OSError:
                continue
            answers += struct.pack(">HHHIH", 0xC00C, QT_A, 1, DEFAULT_TTL, 4) + rdata
            ancount += 1
    header = struct.pack(">HHHHHH", tid, flags, 1, ancount, 0, 0)
    return header + question_raw + answers


# ---------------------------------------------------------------- 解析器
class LocalResolver(threading.Thread):
    """UDP DNS 服务线程：pinned 命中直答，否则转发到经过验证的公共 DNS。"""

    def __init__(self, pinned: dict | None = None, upstream: list | None = None,
                 host: str = "127.0.0.1", port: int = 53, timeout: float = 3.0,
                 sock=None, stop_event: threading.Event | None = None, name: str = "ghaccel-dns"):
        super().__init__(name=name, daemon=True)
        self.pinned = {k.lower().rstrip("."): v for k, v in (pinned or {}).items()}
        self.upstream = list(upstream or [])
        self.host, self.port, self.timeout = host, port, timeout
        # 注意：不能叫 self._stop——threading.Thread 内部同名方法会被覆盖导致 join 崩溃
        self._stop_evt = stop_event or threading.Event()
        # 监听 socket 在构造时就绑定（而不是等到线程跑起来），消除"线程未就绪窗口"：
        # 否则调用方 start() 后立刻发查询，可能打进尚未 bind 的端口而丢包。
        self._bind_error: str | None = None
        self._sock = sock
        if self._sock is None:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((self.host, self.port))
                self._sock = s
            except OSError as exc:
                self._bind_error = f"bind {self.host}:{self.port} 失败: {exc!r}"
                log.error("[dns] %s", self._bind_error)
        self._owns_sock = sock is None
        self.started_at: float | None = None
        self.last_error: str | None = self._bind_error
        self.queries = 0

    # -- 解析策略
    def resolve(self, domain: str, qtype: int = QT_A) -> tuple[list[str], str | None]:
        """返回 (ips, 来源)；来源: pinned / upstream / None。"""
        d = domain.lower().rstrip(".")
        if qtype == QT_A and d in self.pinned:
            return [self.pinned[d]], "pinned"
        for server in self.upstream:
            result = dns_query(server, d, qtype, self.timeout)
            if result.get("ok") and result.get("ips"):
                return result["ips"], "upstream"
        return [], None

    def self_test(self, domains: list[str]) -> list[dict]:
        """启用前的自检：逐个域名试解析，确认解析器可用再改系统 DNS。"""
        rows = []
        for d in domains:
            started = time.perf_counter()
            ips, source = self.resolve(d)
            rows.append({"domain": d, "ok": bool(ips), "ips": ips, "source": source,
                         "latency_ms": round((time.perf_counter() - started) * 1000, 1)})
        return rows

    # -- 线程主体
    def run(self):  # noqa: D401
        if self._bind_error is not None:
            return  # 构造期绑定失败，记录在 last_error
        self._sock.settimeout(0.5)
        self.started_at = time.time()
        log.info("[dns] 解析器已启动 udp://%s:%s pinned=%d upstream=%d",
                 self.host, self.port, len(self.pinned), len(self.upstream))
        while not self._stop_evt.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self.queries += 1
            try:
                parsed = parse_question(data)
                if parsed is None:
                    continue
                tid, domain, qtype, question_raw = parsed
                ips, source = self.resolve(domain, qtype)
                reply = build_response(question_raw, tid, ips, qtype=qtype)
                self._sock.sendto(reply, addr)
                log.debug("[dns] %s -> %s (%s)", domain, ips, source)
            except Exception as exc:  # noqa: BLE001
                log.warning("[dns] 处理查询异常: %r", exc)

    def stop(self, timeout: float = 2.0):
        self._stop_evt.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError as exc:
                # 关闭失败无需中断停用流程（端口会随进程退出释放）
                log.debug("[dns] 关闭监听 socket 失败（忽略）: %r", exc)
        if self.is_alive():
            self.join(timeout)
        log.info("[dns] 解析器已停止")


def load_pinned_from_generated(gen_dir=None) -> dict:
    """从 data/generated 的产物读取「域名 -> 已验证 IP」固定表。

    优先级：``steam_upstreams.json``（真网探测选出的干净地址）> github_hosts >
    steam_hosts——固定表只取每域首个 IP，越靠前越硬。
    """
    import json

    from . import config, parsers
    pinned: dict[str, str] = {}
    gen = Path(gen_dir) if gen_dir is not None else Path(config.GENERATED_DIR)

    upstreams = gen / "steam_upstreams.json"
    if upstreams.exists():
        try:
            doc = json.loads(upstreams.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        for domain, block in (doc.get("domains") or {}).items():
            key = domain.lower().rstrip(".")
            for pool in ("selected_hosts", "selected_upstreams"):
                for row in (block or {}).get(pool) or []:
                    ip = (row or {}).get("ip")
                    if ip:
                        pinned.setdefault(key, ip)
                        break
                if key in pinned:
                    break

    for name in ("github_hosts.txt", "steam_hosts.txt"):
        path = gen / name
        if not path.exists():
            continue
        for domain, ips in parsers.parse_hosts(path.read_text(encoding="utf-8")).items():
            if ips:
                pinned.setdefault(domain, ips[0])
    return pinned
