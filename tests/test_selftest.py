"""一键自动化测试（selftest）单元测试：全部打桩，不触网、不动真实系统配置。"""
import json
import sys
import urllib.error
from pathlib import Path

from ghaccel import config, net, selftest

FIX = Path(__file__).parent / "fixtures"
HOSTS_TEXT = ("140.82.114.4 github.com\n"
              "151.101.1.4 raw.githubusercontent.com\n"
              "13.107.4.5 steamcommunity.com\n")


def _patch_all(monkeypatch, *, status=200, fetch_body=HOSTS_TEXT.encode(),
               fetch_error=None):
    def fake_probe(url, timeout=6.0, max_redirects=5, headers=None):
        return {"url": url, "status": status, "final_url": url, "redirects": [],
                "bytes": len(fetch_body), "elapsed_ms": 3.0, "error": None}

    def fake_fetch_first(urls, **kwargs):
        if fetch_error:
            raise fetch_error
        return fetch_body, urls[0]

    monkeypatch.setattr(selftest.net, "probe", fake_probe)
    monkeypatch.setattr(selftest.net, "fetch_first", fake_fetch_first)
    monkeypatch.setattr(selftest.verify, "check_doh",
                        lambda *a, **k: {"ok": True, "answers": ["140.82.114.4"],
                                         "latency_ms": 5.0, "error": None})
    monkeypatch.setattr(selftest.verify, "dns_query",
                        lambda *a, **k: {"ok": True, "ips": ["140.82.114.4"], "rcode": 0,
                                         "latency_ms": 9.0, "error": None})
    monkeypatch.setattr(selftest.verify, "verify_ip_for_domain",
                        lambda ip, d, port, t, **k: {"ip": ip, "domain": d, "tcp_ok": True,
                                                     "tls_ok": True, "cert_names": [], "error": None})


def _gen_dir(tmp_path):
    gen = tmp_path / "generated"
    gen.mkdir()
    (gen / "github_hosts.txt").write_text(HOSTS_TEXT, encoding="utf-8")
    (gen / "steam_hosts.txt").write_text("#steam Start\n13.107.4.5 steamcommunity.com\n#steam End\n",
                                         encoding="utf-8")
    (gen / "doh_servers.json").write_text('{"servers": []}\n', encoding="utf-8")
    (gen / "dns_servers.json").write_text('{"servers": []}\n', encoding="utf-8")
    (gen / "validation_report.json").write_text(
        json.dumps({"generated_at": "2027-01-02T00:00:00+00:00",
                    "summary": {"hosts_reachable_ratio": 1.0}}), encoding="utf-8")
    return gen


def _run(tmp_path, monkeypatch, **kwargs):
    return selftest.run_selftest(sources_file=FIX / "sources_min.json",
                                 generated_dir=_gen_dir(tmp_path), progress=None, **kwargs)


def test_full_suite_ok_when_all_green(tmp_path, monkeypatch):
    _patch_all(monkeypatch)
    rep = _run(tmp_path, monkeypatch, dev=True)
    assert rep["schema"] == "ghaccel.selftest.v1"
    assert rep["mode"] == "developer"
    assert rep["summary"]["failed"] == 0 and rep["summary"]["ok"] is True
    assert rep["summary"]["total"] == len(config.load_selftest_config()["checks"])
    http = next(c for c in rep["checks"] if c["id"] == "source_http")
    assert all(r["status"] == 200 and r["verdict"] == "pass" for r in http["details"]["results"])
    fetch = next(c for c in rep["checks"] if c["id"] == "fetch_parse")
    assert all(s["ok"] for s in fetch["details"]["sources"])
    assert rep["errors"] == []
    text = selftest.render_text(rep)
    assert "结论: OK" in text and "[PASS]" in text
    # 机器可读：可直接贴给 agent
    assert json.loads(selftest.to_json(rep))["schema"] == rep["schema"]


def test_non_200_status_is_reported(tmp_path, monkeypatch):
    _patch_all(monkeypatch, status=503)
    rep = _run(tmp_path, monkeypatch)
    http = next(c for c in rep["checks"] if c["id"] == "source_http")
    assert http["status"] == "fail"
    assert all(r["verdict"] == "fail" for r in http["details"]["results"])
    text = selftest.render_text(rep)
    assert "503" in text and "状态码异常" in text


def test_fetch_failure_records_original_error(tmp_path, monkeypatch):
    _patch_all(monkeypatch, fetch_error=RuntimeError("offline"))
    rep = _run(tmp_path, monkeypatch)
    fetch = next(c for c in rep["checks"] if c["id"] == "fetch_parse")
    assert fetch["status"] == "fail"
    assert any("offline" in (s.get("error") or "") for s in fetch["details"]["sources"])
    assert any("offline" in e["message"] for e in rep["errors"])
    assert "报错信息汇总" in selftest.render_text(rep)


def test_deep_flag_adds_full_verification(tmp_path, monkeypatch):
    _patch_all(monkeypatch)
    sentinel = {"summary": {"hosts_reachable_ratio": 1.0}}
    monkeypatch.setattr(selftest.verify, "verify_all", lambda *a, **k: sentinel)
    rep = _run(tmp_path, monkeypatch, deep=True)
    assert rep["deep_verification"] is sentinel


def test_release_mode_by_default(tmp_path, monkeypatch):
    _patch_all(monkeypatch)
    rep = _run(tmp_path, monkeypatch, dev=False)
    assert rep["mode"] == "release"


# --------------------------------------------------------------- 模式判定
def test_dev_mode_detection(monkeypatch):
    monkeypatch.delenv(config.DEV_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert config.dev_mode([]) is False
    assert config.dev_mode(["--dev"]) is True
    assert config.dev_mode(["--debug"]) is True
    monkeypatch.setenv(config.DEV_ENV_VAR, "1")
    assert config.dev_mode([]) is True
    monkeypatch.delenv(config.DEV_ENV_VAR)
    monkeypatch.setenv(config.DEV_ENV_VAR, "false")
    assert config.dev_mode([]) is False


# --------------------------------------------------------------- HTTP 探测
class _Resp:
    def __init__(self, url, status=200, body=b"ok"):
        self._url, self.status, self._body = url, status, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def geturl(self):
        return self._url


def _patch_opener(monkeypatch, resp=None, exc=None):
    class _Opener:
        def open(self, req, timeout=None):
            if exc is not None:
                raise exc
            return resp

    monkeypatch.setattr(net.urllib.request, "build_opener", lambda *a, **k: _Opener())


def test_probe_returns_status_and_final_url(monkeypatch):
    _patch_opener(monkeypatch, resp=_Resp("https://x.test/final", 200, b"hello"))
    r = net.probe("https://x.test/start", timeout=1.0)
    assert r["status"] == 200 and r["bytes"] == 5 and r["error"] is None
    assert r["elapsed_ms"] >= 0


def test_probe_records_http_error_as_reading(monkeypatch):
    err = urllib.error.HTTPError("https://x.test", 404, "Not Found", {}, None)
    _patch_opener(monkeypatch, exc=err)
    r = net.probe("https://x.test", timeout=1.0)
    assert r["status"] == 404 and r["error"] == "HTTP 404 Not Found"


def test_probe_records_transport_error(monkeypatch):
    _patch_opener(monkeypatch, exc=TimeoutError("boom"))
    r = net.probe("https://x.test", timeout=1.0)
    assert r["status"] is None and "boom" in r["error"]
