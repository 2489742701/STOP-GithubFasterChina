"""验证层单元测试：DNS 报文自造自解、DoH 打桩，全程不触网。"""
import socket
import struct

from ghaccel import net, verify


def _response_for(query_packet: bytes, tid: int, ip: str = "93.184.216.34",
                  rcode: int = 0) -> bytes:
    question = query_packet[12:]
    answer_name = b"\xc0\x0c"
    answer = answer_name + struct.pack(">HHIH", 1, 1, 300, 4) + socket.inet_aton(ip)
    header = struct.pack(">HHHHHH", tid, 0x8180 | rcode, 1, 1, 0, 0)
    return header + question + answer


def test_dns_build_and_parse_roundtrip():
    tid, packet = verify.build_dns_query("example.com")
    resp = _response_for(packet, tid)
    ips, rcode = verify.parse_dns_response(resp, tid)
    assert ips == ["93.184.216.34"]
    assert rcode == 0


def test_dns_parse_rejects_wrong_tid_and_rcode():
    tid, packet = verify.build_dns_query("example.com")
    other, _ = verify.build_dns_query("example.com")
    resp = _response_for(packet, tid, ip="1.1.1.1")
    assert verify.parse_dns_response(resp, other)[0] == []      # ID 不匹配
    bad = _response_for(packet, tid, rcode=3)
    ips, rcode = verify.parse_dns_response(bad, tid)
    assert ips == [] and rcode == 3


def test_dns_query_uses_udp(monkeypatch):
    sent = {}

    class FakeSocket:
        def __init__(self, *a, **k):
            pass

        def settimeout(self, t):
            self.timeout = t

        def sendto(self, data, addr):
            sent["data"], sent["addr"] = data, addr
            sent["tid"] = struct.unpack(">H", data[:2])[0]

        def recvfrom(self, bufsize):
            return _response_for(sent["data"], sent["tid"]), ("203.0.113.53", 53)

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", FakeSocket)
    result = verify.dns_query("203.0.113.53", "example.com", timeout=0.5, retries=0)
    assert result["ok"] and result["ips"] == ["93.184.216.34"]
    assert sent["addr"] == ("203.0.113.53", 53)


def test_check_doh_parses_json_api(monkeypatch):
    def fake_get_json(url, timeout=8.0, headers=None):
        return {"Status": 0, "Answer": [{"name": "github.com", "type": 1, "data": "140.82.114.4"}]}

    monkeypatch.setattr(net, "http_get_json", fake_get_json)
    r = verify.check_doh("https://doh.example/resolve?name={name}&type=A", "github.com")
    assert r["ok"] and r["answers"] == ["140.82.114.4"]
    assert r["status"] == 0


def test_check_doh_cloudflare_uses_dns_json_accept(monkeypatch):
    """Cloudflare 只认 Accept: application/dns-json，否则 400（首轮云端取证）。"""
    seen = {}

    def fake_get_json(url, timeout=8.0, headers=None):
        seen["headers"] = headers
        return {"Status": 0, "Answer": [{"type": 1, "data": "1.1.1.1"}]}

    monkeypatch.setattr(net, "http_get_json", fake_get_json)
    r = verify.check_doh("https://cloudflare-dns.com/dns-query?name={name}&type=A", "x.test")
    assert r["ok"] and seen["headers"]["Accept"] == "application/dns-json"


def test_pick_checked_domains_only_present_ones():
    cfg = {
        "hosts": {"required_domains": ["github.com", "missing.com"]},
        "dns": {"probe_domains": ["raw.githubusercontent.com"]},
    }
    picked = verify.pick_checked_domains(cfg, {"github.com": ["1.2.3.4"]})
    assert picked == ["github.com"]
