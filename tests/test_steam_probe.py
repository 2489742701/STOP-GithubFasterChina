"""Steam 地址池探针测试：候选发现、SNI 两态判据、选优、保底回落，全部打桩离线。"""
from ghaccel import probe


PCFG = {"top_k_per_domain": 2, "samples_per_ip": 2, "sni_modes": ["with_sni", "no_sni"],
        "accept_status": [200, 399], "timeout_sec": 4.0, "port": 443,
        "concurrency": 4, "max_candidates_per_domain": 8}


def _row(ip, hosts_ok=False, upstream_ok=False, lat=100.0, s_sni=None, s_no=None):
    """构造一条 probe_ip 形状的探测行。"""
    return {
        "ip": ip,
        "modes": {
            "with_sni": {"ok": hosts_ok, "latency_ms": lat if hosts_ok else None,
                         "status": s_sni, "samples": 2, "errors": []},
            "no_sni": {"ok": upstream_ok, "latency_ms": lat if upstream_ok else None,
                       "status": s_no, "samples": 2, "errors": []},
        },
        "hosts_ok": hosts_ok, "upstream_ok": upstream_ok, "latency_ms": lat,
    }


# ------------------------------------------------------------------ 候选发现
def test_resolve_candidates_unions_and_dedupes():
    def doh(url_template, name, timeout=8.0):
        answers = {"https://a/resolve?name={name}": ["1.1.1.1"],
                   "https://b/resolve?name={name}": ["1.1.1.1", "2.2.2.2"]}[url_template]
        return {"ok": True, "answers": answers, "latency_ms": 5.0, "error": None}

    eps = [{"id": "a", "url_template": "https://a/resolve?name={name}"},
           {"id": "b", "url_template": "https://b/resolve?name={name}"}]
    ips, rows = probe.resolve_candidates("x.test", eps, doh_fn=doh)
    assert ips == ["1.1.1.1", "2.2.2.2"]
    assert [r["id"] for r in rows] == ["a", "b"]


def test_resolve_candidates_survives_endpoint_failure():
    def doh(url_template, name, timeout=8.0):
        if url_template.startswith("https://bad"):
            raise RuntimeError("boom")
        return {"ok": True, "answers": ["9.9.9.9"], "latency_ms": 1.0, "error": None}

    eps = [{"id": "bad", "url_template": "https://bad/resolve?name={name}"},
           {"id": "good", "url_template": "https://good/resolve?name={name}"}]
    ips, rows = probe.resolve_candidates("x.test", eps, doh_fn=doh)
    assert ips == ["9.9.9.9"] and rows[0]["ok"] is False


# ------------------------------------------------------------------ 单 IP 探测
def test_probe_ip_marks_two_states(monkeypatch):
    def tls_fn(ip, host, port=443, timeout=4.0, sni_mode="with_sni"):
        ok = (sni_mode == "no_sni") or ip == "5.5.5.5"
        return {"ip": ip, "host": host, "sni_mode": sni_mode, "handshake_ok": ok,
                "status": 200 if ok else None, "ok": ok, "error": None,
                "latency_ms": 10.0}

    # 带 SNI 失败、不带 SNI 成功 → upstream_ok 单独成立（SNI 阻断指纹）
    row = probe.probe_ip("1.1.1.1", "x.test", modes=("with_sni", "no_sni"),
                         samples=2, accept=(200, 399), tls_fn=tls_fn)
    assert row["hosts_ok"] is False and row["upstream_ok"] is True

    row2 = probe.probe_ip("5.5.5.5", "x.test", modes=("with_sni", "no_sni"),
                          samples=1, accept=(200, 399), tls_fn=tls_fn)
    assert row2["hosts_ok"] is True and row2["upstream_ok"] is True


def test_probe_ip_rejects_status_out_of_range(monkeypatch):
    def tls_fn(ip, host, port=443, timeout=4.0, sni_mode="with_sni"):
        return {"ip": ip, "host": host, "sni_mode": sni_mode, "handshake_ok": True,
                "status": 500, "ok": True, "error": None, "latency_ms": 5.0}

    row = probe.probe_ip("1.1.1.1", "x.test", samples=1, accept=(200, 399), tls_fn=tls_fn)
    assert row["hosts_ok"] is False and row["upstream_ok"] is False


def test_capped_union_spreads_across_endpoints_and_seeds():
    """防单一解析器挤满候选表：每端点限量，余量给其他端点和 hosts 源。"""
    rows = [{"id": "a", "answers": ["1.1.1.1", "1.1.1.2", "1.1.1.3", "1.1.1.4", "1.1.1.5", "1.1.1.6"]},
            {"id": "b", "answers": ["2.2.2.1", "2.2.2.2", "2.2.2.3"]}]
    seeds = ["3.3.3.3", "3.3.3.4"]
    got = probe.capped_union(rows, seeds, max_total=8, per_endpoint=4)
    assert got == ["1.1.1.1", "1.1.1.2", "1.1.1.3", "1.1.1.4",
                   "2.2.2.1", "2.2.2.2", "2.2.2.3", "3.3.3.3"]


# ------------------------------------------------------------------ 选优与指纹
def test_build_domain_block_splits_pools_by_purpose_and_latency():
    results = [
        _row("1.1.1.1", hosts_ok=True, upstream_ok=True, lat=50.0, s_sni=200, s_no=200),
        _row("2.2.2.2", hosts_ok=True, upstream_ok=False, lat=30.0, s_sni=200),
        _row("3.3.3.3", hosts_ok=False, upstream_ok=True, lat=20.0, s_no=200),
        _row("4.4.4.4", hosts_ok=False, upstream_ok=False, lat=10.0),
    ]
    block = probe.build_domain_block("x.test", results, PCFG)
    assert [r["ip"] for r in block["selected_hosts"]] == ["2.2.2.2", "1.1.1.1"]
    assert [r["ip"] for r in block["selected_upstreams"]] == ["3.3.3.3", "1.1.1.1"]
    assert block["sni_blocking_suspected"] is True   # 3.3.3.3 只在无 SNI 时可用
    assert block["usable_hosts"] == 2 and block["fallback"] is False


def test_build_domain_block_falls_back_to_previous_when_all_fail():
    results = [_row("1.1.1.1"), _row("2.2.2.2")]
    prev = {"selected_hosts": [{"ip": "9.9.9.9", "latency_ms": 12.0, "status": 200}],
            "selected_upstreams": [{"ip": "9.9.9.9", "latency_ms": 12.0, "status": 200}]}
    block = probe.build_domain_block("x.test", results, PCFG, previous_block=prev)
    assert block["fallback"] is True
    assert [r["ip"] for r in block["selected_hosts"]] == ["9.9.9.9"]
    assert block["probes"]  # 探测读数仍保留，便于事后审计


def test_build_domain_block_marks_no_fallback_when_previous_also_empty():
    """上一版也是空池时不许冒充实为『沿用上一版』。"""
    results = [_row("1.1.1.1")]
    prev = {"selected_hosts": [], "selected_upstreams": []}
    block = probe.build_domain_block("x.test", results, PCFG, previous_block=prev)
    assert block["fallback"] is False and block["selected_hosts"] == []


# ------------------------------------------------------------------ 整池
def _cfg():
    return {
        "steam": {"domains": ["a.test", "b.test", "c.test"],
                  "probe": {"enabled": True, "doh_endpoints": ["good"],
                            "top_k_per_domain": 2, "samples_per_ip": 1,
                            "sni_modes": ["with_sni", "no_sni"], "timeout_sec": 1.0,
                            "port": 443, "concurrency": 4,
                            "accept_status": [200, 399], "max_candidates_per_domain": 8}},
        "doh": {"endpoints": [
            {"id": "good", "url_template": "https://good/resolve?name={name}&type=A"},
            {"id": "unused", "url_template": "https://unused/resolve?name={name}&type=A"}]},
    }


def test_build_pool_selects_and_falls_back_per_domain():
    def doh_fn(url_template, name, timeout=8.0):
        answers = {"a.test": ["1.1.1.1", "2.2.2.2"], "b.test": [], "c.test": []}[name]
        return {"ok": bool(answers), "answers": answers, "latency_ms": 3.0, "error": None}

    def tls_fn(ip, host, port=443, timeout=4.0, sni_mode="with_sni"):
        ok = ip == "1.1.1.1"
        return {"ip": ip, "host": host, "sni_mode": sni_mode, "handshake_ok": ok,
                "status": 200 if ok else None, "ok": ok, "error": None, "latency_ms": 7.0}

    previous = {"schema": probe.SCHEMA, "generated_at": "old",
                "domains": {"b.test": {"selected_hosts": [{"ip": "4.4.4.4"}],
                                       "selected_upstreams": [{"ip": "4.4.4.4"}]}}}
    doc = probe.build_pool(_cfg(), {"b.test": ["3.3.3.3"]}, previous=previous,
                           doh_fn=doh_fn, tls_fn=tls_fn, log_fn=lambda *a: None)

    # DoH 端点白名单生效：unused 未被调用
    assert all(r["id"] in {"good", None} for r in doc["doh"]["a.test"])
    assert [r["ip"] for r in doc["domains"]["a.test"]["selected_hosts"]] == ["1.1.1.1"]
    # b.test 候选全挂 → 沿用上一版，不清空
    assert doc["domains"]["b.test"]["fallback"] is True
    assert [r["ip"] for r in doc["domains"]["b.test"]["selected_hosts"]] == ["4.4.4.4"]
    # c.test 无候选也无上一版 → 空选择，summary.ok=False（如实报告，不粉饰）
    assert doc["domains"]["c.test"]["selected_hosts"] == []
    assert doc["summary"]["ok"] is False
    assert doc["summary"]["fallback_domains"] == ["b.test"]
    assert doc["schema"] == "ghaccel.steam_upstreams.v1"


def test_build_pool_without_previous_never_fabricates():
    doc = probe.build_pool({"steam": {"domains": [], "probe": {}}}, {},
                           doh_fn=lambda *a: {"ok": False, "answers": []},
                           tls_fn=lambda *a, **k: {"ok": False}, log_fn=lambda *a: None)
    assert doc["domains"] == {}
    assert doc["summary"]["hosts_selected"] == 0 and doc["summary"]["ok"] is False


# ------------------------------------------------------------------ 固定表消费
def test_pinned_loader_prefers_verified_upstreams(tmp_path):
    from ghaccel import dns_server
    (tmp_path / "steam_upstreams.json").write_text(
        '{"domains": {"steamcommunity.com": {"selected_hosts": [{"ip": "13.107.4.5"}],'
        ' "selected_upstreams": [{"ip": "20.40.60.80"}]}}}', encoding="utf-8")
    (tmp_path / "steam_hosts.txt").write_text("1.2.3.4 steamcommunity.com\n", encoding="utf-8")
    pinned = dns_server.load_pinned_from_generated(tmp_path)
    assert pinned["steamcommunity.com"] == "13.107.4.5"
