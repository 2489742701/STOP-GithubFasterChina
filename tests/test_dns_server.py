"""本地 DNS 解析器（窄隧道）测试：报文层做 round-trip，服务层走 loopback UDP，全部离线。"""
import socket
import struct

from ghaccel import dns_server, verify


def test_parse_and_build_roundtrip():
    tid, packet = verify.build_dns_query("github.com")
    parsed = dns_server.parse_question(packet)
    assert parsed is not None
    r_tid, domain, qtype, question_raw = parsed
    assert (r_tid, domain, qtype) == (tid, "github.com", dns_server.QT_A)
    reply = dns_server.build_response(question_raw, tid, ["140.82.114.4"], qtype=qtype)
    ips, rcode = verify.parse_dns_response(reply, tid)
    assert ips == ["140.82.114.4"] and rcode == 0


def test_parse_question_rejects_nonstandard():
    assert dns_server.parse_question(b"") is None
    # 非查询（QR=1）或 QDCOUNT!=1 一律拒绝
    tid, packet = verify.build_dns_query("x.test")
    bad = bytearray(packet)
    bad[2:4] = struct.pack(">H", 0x8100)  # QR=1
    assert dns_server.parse_question(bytes(bad)) is None


def test_aaaa_query_gets_no_answer_but_valid_header():
    tid, packet = verify.build_dns_query("github.com", qtype=dns_server.QT_AAAA)
    parsed = dns_server.parse_question(packet)
    assert parsed is not None
    _, _, qtype, question_raw = parsed
    reply = dns_server.build_response(question_raw, tid, [], qtype=qtype)
    ips, rcode = verify.parse_dns_response(reply, tid)
    assert ips == [] and rcode == 0


def test_resolve_prefers_pinned_then_upstream(monkeypatch):
    res = dns_server.LocalResolver(pinned={"github.com": "1.2.3.4"},
                                   upstream=["223.5.5.5"], timeout=0.1)
    ips, source = res.resolve("github.com")
    assert ips == ["1.2.3.4"] and source == "pinned"

    monkeypatch.setattr(dns_server, "dns_query",
                        lambda *a, **k: {"ok": True, "ips": ["5.6.7.8"]})
    ips, source = res.resolve("example.com")
    assert ips == ["5.6.7.8"] and source == "upstream"


def test_resolve_returns_empty_when_all_upstreams_fail(monkeypatch):
    res = dns_server.LocalResolver(upstream=["223.5.5.5"], timeout=0.1)
    monkeypatch.setattr(dns_server, "dns_query", lambda *a, **k: {"ok": False, "ips": []})
    ips, source = res.resolve("nope.test")
    assert ips == [] and source is None


def test_loopback_udp_answers_pinned_domain(monkeypatch):
    """真实 socket：绑定临时端口起线程，客户端发查询并读应答。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    res = dns_server.LocalResolver(pinned={"github.com": "140.82.114.4"}, upstream=[], port=port)
    res.start()
    try:
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(3)
        tid, packet = verify.build_dns_query("github.com")
        client.sendto(packet, ("127.0.0.1", port))
        data, _addr = client.recvfrom(4096)
        client.close()
        ips, _rcode = verify.parse_dns_response(data, tid)
        assert ips == ["140.82.114.4"]
    finally:
        res.stop()


def test_load_pinned_from_generated(tmp_path):
    (tmp_path / "github_hosts.txt").write_text(
        "# ghaccel:start\n140.82.114.4 github.com\n# ghaccel:end\n", encoding="utf-8")
    (tmp_path / "steam_hosts.txt").write_text(
        "#steam Start\n13.107.4.5 steamcommunity.com\n#steam End\n", encoding="utf-8")
    pinned = dns_server.load_pinned_from_generated(tmp_path)
    assert pinned.get("github.com") == "140.82.114.4"
    assert pinned.get("steamcommunity.com") == "13.107.4.5"
