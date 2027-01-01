"""doctor 自检模块测试（全部打桩，不触网）。"""
import json
from pathlib import Path

from ghaccel import doctor

FIX = Path(__file__).parent / "fixtures"


def _patch_network(monkeypatch):
    def fake_fetch(url, timeout=4.0, retries=1):
        return b"# stub hosts\n140.82.114.4 github.com\n"

    monkeypatch.setattr(doctor.net, "fetch", fake_fetch)
    monkeypatch.setattr(doctor.verify, "check_doh",
                        lambda *a, **k: {"ok": True, "answers": ["140.82.114.4"],
                                         "latency_ms": 5.0, "error": None})
    monkeypatch.setattr(doctor.verify, "dns_query",
                        lambda *a, **k: {"ok": True, "ips": ["140.82.114.4"], "rcode": 0,
                                         "latency_ms": 9.0, "error": None})


def test_collect_reports_files_and_probes(tmp_path, monkeypatch):
    _patch_network(monkeypatch)
    gen = tmp_path / "generated"
    gen.mkdir()
    (gen / "github_hosts.txt").write_text("140.82.114.4 github.com\n", encoding="utf-8")

    rep = doctor.collect(sources_file=FIX / "sources_min.json", generated_dir=gen,
                         log=lambda *a: None)
    assert rep["tool"]["version"]
    assert rep["files"]["github_hosts"]["exists"] is True
    assert rep["files"]["report"]["exists"] is False
    assert rep["environment"]["python"]
    assert all(r["ok"] for r in rep["network"]["source_probe"])
    assert rep["network"]["doh_probe"][0]["ok"] is True
    assert rep["network"]["dns_probe"][0]["ok"] is True
    # 机器可读 JSON 可完整序列化（供 agent 汇报）
    assert json.loads(json.dumps(rep))["tool"]["name"] == rep["tool"]["name"]


def test_render_text_contains_key_sections(tmp_path, monkeypatch):
    _patch_network(monkeypatch)
    rep = doctor.collect(sources_file=FIX / "sources_min.json", generated_dir=tmp_path,
                         log=lambda *a: None)
    text = doctor.render_text(rep)
    assert "环境:" in text and "源站可达性:" in text and "DoH / DNS 抽样:" in text
    assert "github520" in text and "steamhostsync" in text


def test_collect_survives_probe_failure(tmp_path, monkeypatch):
    def boom(url, timeout=4.0, retries=1):
        raise RuntimeError("offline")

    monkeypatch.setattr(doctor.net, "fetch", boom)
    rep = doctor.collect(sources_file=FIX / "sources_min.json", generated_dir=tmp_path,
                         log=lambda *a: None)
    assert all(r["ok"] is False for r in rep["network"]["source_probe"])
    assert "FAIL" in doctor.render_text(rep)
