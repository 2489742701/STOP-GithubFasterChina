"""窄隧道（DNS/IP 定向加速）编排层测试：系统 DNS 命令全部打桩，验证安全顺序与还原。"""
import json

from ghaccel import dns_boost


class _FakeResolver:
    def __init__(self, self_test_ok=True):
        self._ok = self_test_ok
        self.stopped = False
        self.started = False

    def is_alive(self):
        return self.started and not self.stopped

    def start(self):
        self.started = True

    def self_test(self, domains):
        return [{"domain": d, "ok": self._ok, "ips": ["1.2.3.4"] if self._ok else [],
                 "source": "pinned" if self._ok else None, "latency_ms": 1.0}
                for d in domains]

    def stop(self, timeout=2.0):
        self.stopped = True


def _exec_factory(calls):
    """按命令关键字返回不同输出；同时记录所有调用。"""
    def exec_fn(cmd, timeout=30):
        calls.append(list(cmd))
        cmd = list(cmd)
        joined = " ".join(cmd)
        if "Get-NetAdapter" in joined:
            return 0, "Ethernet\nWi-Fi"
        if "show dnsservers" in joined:
            if "Ethernet" in joined:
                return 0, "DNS Servers: 223.5.5.5"
            return 0, "DHCP"
        return 0, ""
    return exec_fn


def _cfg():
    return {
        "listen": {"host": "127.0.0.1", "port": 5353},
        "upstream_dns": ["223.5.5.5"],
        "timeout_sec": 0.2,
        "self_test_domains": ["github.com"],
        "extra_pinned": {},
        "state_file": "dns_boost_state.json",
        "dns_backup_file": "dns_boost_backup.json",
    }


def test_enable_switches_dns_after_self_test(tmp_path, monkeypatch):
    monkeypatch.setattr(dns_boost, "is_windows", lambda: True)
    calls = []
    rep = dns_boost.enable(exec_fn=_exec_factory(calls), resolver=_FakeResolver(True),
                          cfg=_cfg(), runtime_dir=tmp_path)
    assert rep["ok"] is True
    names = [s["name"] for s in rep["steps"]]
    assert names == ["resolver_self_test", "dns_backup", "dns_switch_local"]
    # 自检先于切换：第一条非只读命令必须是 set dns static，且之前没有 set dns
    set_calls = [c for c in calls if "set" in c and "dns" in c]
    assert set_calls and all("static" in c and "127.0.0.1" in c for c in set_calls)
    assert len(set_calls) == 2  # Ethernet + Wi-Fi
    state = json.loads((tmp_path / "dns_boost_state.json").read_text(encoding="utf-8"))
    assert state["enabled"] is True and "adapters" in state


def test_enable_aborts_before_touching_dns_when_self_test_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(dns_boost, "is_windows", lambda: True)
    calls = []
    rep = dns_boost.enable(exec_fn=_exec_factory(calls), resolver=_FakeResolver(False),
                          cfg=_cfg(), runtime_dir=tmp_path)
    assert rep["ok"] is False and "自检" in (rep.get("error") or "")
    assert not [c for c in calls if "set" in c and "dns" in c]  # 未动系统 DNS
    assert not (tmp_path / "dns_boost_state.json").exists()


def test_disable_restores_backup_and_cleans_state(tmp_path, monkeypatch):
    monkeypatch.setattr(dns_boost, "is_windows", lambda: True)
    backup = {"created_at": "x", "adapters": {"Ethernet": ["223.5.5.5"], "Wi-Fi": "dhcp"}}
    (tmp_path / "dns_boost_backup.json").write_text(json.dumps(backup), encoding="utf-8")
    (tmp_path / "dns_boost_state.json").write_text('{"enabled": true}', encoding="utf-8")
    calls = []
    res = _FakeResolver(True)
    rep = dns_boost.disable(exec_fn=_exec_factory(calls), resolver=res, cfg=_cfg(),
                            runtime_dir=tmp_path)
    assert rep["ok"] is True and res.stopped is True
    joined = [" ".join(c) for c in calls]
    assert any("dhcp" in j for j in joined)                       # Wi-Fi 恢复 DHCP
    assert any("static" in j and "223.5.5.5" in j for j in joined)  # Ethernet 恢复原地址
    assert not (tmp_path / "dns_boost_backup.json").exists()
    assert not (tmp_path / "dns_boost_state.json").exists()


def test_status_reports_disabled_without_state(tmp_path):
    st = dns_boost.status(cfg=_cfg(), runtime_dir=tmp_path)
    assert st["enabled"] is False and st["supported"] in (True, False)
    assert st["upstream_dns"] == ["223.5.5.5"]


def test_enable_on_non_windows_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(dns_boost, "is_windows", lambda: False)
    rep = dns_boost.enable(exec_fn=_exec_factory([]), resolver=_FakeResolver(True),
                           cfg=_cfg(), runtime_dir=tmp_path)
    assert rep["ok"] is False and "Windows" in (rep.get("error") or "")


def test_render_text_lists_steps():
    rep = {"ok": True, "steps": [{"name": "resolver_self_test", "ok": True,
                                 "results": [{"domain": "github.com", "ips": ["1.2.3.4"],
                                              "source": "pinned"}]},
                                {"name": "dns_switch_local", "ok": True}],
           "error": None}
    text = dns_boost.render_text(rep)
    assert "[OK] resolver_self_test" in text and "结论: OK" in text
