"""Steam 本地反代测试：配置默认值、请求解析/改写、上游选择、测速排序、hosts 注入还原。

全部离线：TLS/网络/证书均打桩或走临时目录，不触网、不需要 openssl。
"""
import json

from ghaccel import steam_proxy


def _cfg(tmp_path, **over):
    cfg = {
        "listen_host": "127.0.0.1", "listen_port": 8443,
        "domains": ["steamcommunity.com", "store.steampowered.com"],
        "hosts_block_start": "# ghaccel-steam:start",
        "hosts_block_end": "# ghaccel-steam:end",
        "timeout_sec": 1.0, "speed_path": "/",
    }
    cfg.update(over)
    p = tmp_path / "steam_proxy.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg, p


def test_load_config_fills_defaults(tmp_path):
    cfg, path = _cfg(tmp_path, cert_valid_days=None)
    del cfg["cert_valid_days"]
    p = tmp_path / "minimal.json"
    p.write_text(json.dumps({"domains": ["x.test"]}), encoding="utf-8")
    loaded = steam_proxy.load_config(p)
    assert loaded["listen_port"] == 443
    assert loaded["hosts_block_start"].startswith("# ")
    assert loaded["domains"] == ["x.test"]


def test_parse_request_head_origin_form():
    raw = (b"GET /index.php?x=1 HTTP/1.1\r\nHost: steamcommunity.com\r\n"
           b"User-Agent: t\r\nContent-Length: 3\r\n\r\nabc")
    req = steam_proxy.parse_request_head(raw)
    assert req["method"] == "GET" and req["target"] == "/index.php?x=1"
    assert req["body"] == b"abc"
    assert steam_proxy.header_value(req["headers"], "host") == "steamcommunity.com"


def test_build_upstream_request_host_and_close():
    req = {"method": "POST", "target": "https://steamcommunity.com/api/x?q=1",
           "version": "HTTP/1.1",
           "headers": [("Host", "old"), ("Proxy-Connection", "keep-alive"),
                       ("X-Test", "1"), ("Content-Length", "2")],
           "body": b"hi"}
    out = steam_proxy.build_upstream_request(req, "steamcommunity.com").decode("latin-1")
    assert out.startswith("POST /api/x?q=1 HTTP/1.1\r\n")
    assert "Host: steamcommunity.com\r\n" in out
    assert "Connection: close\r\n" in out
    assert "Proxy-Connection" not in out and "Keep-Alive" not in out
    assert out.endswith("\r\n\r\nhi")


class _Srv:
    pass


def test_candidates_prefer_last_speed_winner_then_pool_order():
    srv = steam_proxy.SteamProxyServer.__new__(steam_proxy.SteamProxyServer)
    srv.pool = {"a.test": ["1.1.1.1", "2.2.2.2"], "b.test": []}
    srv.best = {"a.test": "2.2.2.2"}
    assert srv.candidates_for("a.test") == ["2.2.2.2", "1.1.1.1"]
    assert srv.candidates_for("b.test") == []


def test_speed_picks_fastest_ok_and_writes_state(tmp_path, monkeypatch):
    cfg, _ = _cfg(tmp_path)
    monkeypatch.setattr(steam_proxy, "load_upstream_pool",
                        lambda *a, **k: {"steamcommunity.com": ["9.9.9.9", "1.1.1.1"]})
    monkeypatch.setattr(steam_proxy, "state_path", lambda: tmp_path / "state.json")

    def fake_get(ip, host, **kw):
        lat = {"9.9.9.9": 120.0, "1.1.1.1": 40.0}[ip]
        status = 200 if ip == "1.1.1.1" else 500
        return {"ok": True, "status": status, "latency_ms": lat, "body_len": 10,
                "sample": "", "error": None}

    monkeypatch.setattr(steam_proxy.probe, "http_get_probe", fake_get)
    doc = steam_proxy.speed(cfg, log_fn=lambda *a: None)
    assert doc["best"]["steamcommunity.com"] == "1.1.1.1"
    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert saved["best"]["steamcommunity.com"] == "1.1.1.1"
    assert len(saved["rows"]) == 2


def test_hosts_inject_and_restore_roundtrip(tmp_path, monkeypatch):
    cfg, _ = _cfg(tmp_path)
    hp = tmp_path / "hosts"
    hp.write_text("127.0.0.1 localhost\n# 我的自定义条目\n10.0.0.5 intranet\n", encoding="utf-8")
    monkeypatch.setattr(steam_proxy.hosts_io, "system_hosts_path", lambda: str(hp))

    inj = steam_proxy.inject_hosts(cfg, log_fn=lambda *a: None)
    assert inj["ok"]
    text = hp.read_text(encoding="utf-8")
    assert "127.0.0.1 steamcommunity.com" in text
    assert "127.0.0.1 store.steampowered.com" in text
    assert "10.0.0.5 intranet" in text  # 用户内容不动

    off = steam_proxy.restore_hosts(cfg, log_fn=lambda *a: None)
    assert off["ok"] and off["removed"]
    after = hp.read_text(encoding="utf-8")
    assert "ghaccel-steam" not in after
    assert "10.0.0.5 intranet" in after


def test_status_flags_hosts_block_and_ca(tmp_path, monkeypatch):
    cfg, _ = _cfg(tmp_path)
    monkeypatch.setattr(steam_proxy.hosts_io, "read_system_hosts",
                        lambda *a, **k: "x\n# ghaccel-steam:start\n127.0.0.1 steamcommunity.com\n"
                                       "# ghaccel-steam:end\n")
    monkeypatch.setattr(steam_proxy, "cert_dir", lambda: tmp_path / "certs")
    rep = steam_proxy.status(cfg)
    assert rep["hosts_block_present"] is True
    assert rep["ca_ready"] is False
    assert rep["domains"] == cfg["domains"]
