"""管线层测试：替换网络与验证为打桩，验证产物落盘与 changed 判定。"""
import json
from pathlib import Path

from ghaccel import pipeline

FIX = Path(__file__).parent / "fixtures"


def _fake_fetch(urls, **kwargs):
    joined = urls[0]
    if "hosts520" in joined:
        return (FIX / "github520_sample.txt").read_bytes(), joined
    if "Hosts_steam" in joined:
        return (FIX / "steam_sample.txt").read_bytes(), joined
    raise AssertionError(f"unexpected url: {urls}")


def _fake_verify_all(cfg, entries, checked, doh, dns, **kwargs):
    return {
        "generated_at": "2027-01-01T00:00:00+00:00",
        "environment": {"os": "test"},
        "hosts": {"checked": len(checked), "reachable": len(checked),
                  "failed": 0, "results": []},
        "doh": {"total": 1, "ok": 1,
                "results": [{"id": "fake-doh", "ok": True, "answers": ["1.2.3.4"],
                             "latency_ms": 5.0, "error": None}]},
        "dns": {"total": 1, "ok": 1,
                "results": [{"id": "fake-dns", "ok": True, "ips": ["1.2.3.4"],
                             "rcode": 0, "latency_ms": 9.0, "error": None}]},
        "summary": {"hosts_reachable_ratio": 1.0, "doh_ok_ratio": 1.0, "dns_ok_ratio": 1.0},
    }


def test_refresh_writes_products_and_detects_change(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.net, "fetch_first", _fake_fetch)
    monkeypatch.setattr(pipeline.verify, "verify_all", _fake_verify_all)

    src = FIX / "sources_min.json"
    out = tmp_path / "generated"

    result = pipeline.refresh(src, out, run_verify=True, log=lambda *a: None)
    assert result["ok"] is True
    assert result["missing_required"] == []
    assert result["changed"] is True

    gh = (out / "github_hosts.txt").read_text(encoding="utf-8")
    assert "github.com" in gh and "raw.githubusercontent.com" in gh
    assert "invalid.example.com" not in gh
    st = (out / "steam_hosts.txt").read_text(encoding="utf-8")
    assert "steamcommunity.com" in st

    report = json.loads((out / "validation_report.json").read_text(encoding="utf-8"))
    assert report["summary"]["dns_ok_ratio"] == 1.0
    doh_doc = json.loads((out / "doh_servers.json").read_text(encoding="utf-8"))
    assert doh_doc["verified"] is True and doh_doc["endpoints"][0]["id"] == "fake-doh"

    # 第二次执行：内容不变 → changed=False
    again = pipeline.refresh(src, out, run_verify=True, log=lambda *a: None)
    assert again["changed"] is False


def test_refresh_marks_missing_required(tmp_path, monkeypatch):
    def only_steam(urls, **kwargs):
        return (FIX / "steam_sample.txt").read_bytes(), urls[0]

    monkeypatch.setattr(pipeline.net, "fetch_first", only_steam)
    monkeypatch.setattr(pipeline.verify, "verify_all", _fake_verify_all)
    src = FIX / "sources_min.json"
    result = pipeline.refresh(src, tmp_path, run_verify=False, log=lambda *a: None)
    assert result["ok"] is False
    assert "github.com" in result["missing_required"]


# ------------------------------------------------------------ Steam 地址池（类 Steam++）
def _fake_build_pool(cfg, seed_entries, previous=None, log_fn=None):
    return {
        "schema": "ghaccel.steam_upstreams.v1",
        "generated_at": "2027-01-02T00:00:00+00:00",
        "environment": {"os": "test"},
        "config": {},
        "domains": {
            "steamcommunity.com": {
                "candidates": 2, "usable_hosts": 1, "usable_upstreams": 1,
                "selected_hosts": [{"ip": "203.0.113.9", "latency_ms": 12.0, "status": 200}],
                "selected_upstreams": [{"ip": "203.0.113.9", "latency_ms": 15.0, "status": 200}],
                "fallback": False}},
        "doh": {},
        "summary": {"domains": 1, "hosts_selected": 1, "upstreams_selected": 1,
                    "fallback_domains": [], "sni_blocking_suspected": [], "ok": True},
    }


def test_refresh_runs_steam_probe_and_prefers_verified_ip(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.net, "fetch_first", _fake_fetch)
    monkeypatch.setattr(pipeline.probe, "build_pool", _fake_build_pool)

    out = tmp_path / "generated"
    result = pipeline.refresh(FIX / "sources_probe.json", out, run_verify=False,
                              log=lambda *a: None)

    step = [s for s in result["steps"] if s["kind"] == "steam-probe"][0]
    assert step["ok"] is True and step["hosts_selected"] == 1
    doc = json.loads((out / "steam_upstreams.json").read_text(encoding="utf-8"))
    assert doc["summary"]["hosts_selected"] == 1
    st = (out / "steam_hosts.txt").read_text(encoding="utf-8")
    line = [l for l in st.splitlines()
            if l.strip() and not l.startswith("#") and "steamcommunity.com" in l][0]
    assert line.startswith("203.0.113.9")  # 真网验证过的 IP 排在源站 IP 之前


def test_refresh_probe_failure_keeps_previous_product(tmp_path, monkeypatch):
    def boom(cfg, seed_entries, previous=None, log_fn=None):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(pipeline.net, "fetch_first", _fake_fetch)
    monkeypatch.setattr(pipeline.probe, "build_pool", boom)

    out = tmp_path / "generated"
    out.mkdir(parents=True)
    prev_file = out / "steam_upstreams.json"
    prev_file.write_text('{"schema": "old"}\n', encoding="utf-8")

    result = pipeline.refresh(FIX / "sources_probe.json", out, run_verify=False,
                              log=lambda *a: None)
    step = [s for s in result["steps"] if s["kind"] == "steam-probe"][0]
    assert step["ok"] is False
    assert prev_file.read_text(encoding="utf-8") == '{"schema": "old"}\n'
    assert result["generated"].get("steam_upstreams") is None
