"""rescue（安全模式）测试：平台判断与外部执行全部打桩，不触碰真实系统。"""
from ghaccel import rescue


class _FakeKey:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def __enter__(self):
        return self.key

    def __exit__(self, *exc):
        return False


class _FakeWinreg:
    HKEY_CURRENT_USER = 1
    HKEY_LOCAL_MACHINE = 2
    REG_DWORD = 4

    def __init__(self):
        self.store = {}

    def CreateKey(self, root, sub):
        key = (root, sub)
        return _FakeKey(self.store, key)

    def SetValueEx(self, key, name, reserved, typ, value):
        self.store[key] = (name, typ, value)


def _cfg():
    return {
        "hosts": {"restore_original": True, "fallback_to_latest_backup": True},
        "proxy_processes": [{"name": "clash.exe", "label": "Clash"},
                            {"name": "mihomo.exe", "label": "Mihomo"}],
        "system_proxy": {"disable": True, "registry_key": r"HKCU\Software\Test",
                         "value_name": "ProxyEnable"},
        "network": {"dns_dhcp": True, "winsock_reset": True, "flush_dns": True},
    }


def test_rescue_runs_all_steps_in_order(tmp_path, monkeypatch):
    bdir = tmp_path / "backup"
    bdir.mkdir()
    original = bdir / "hosts.original_backup"
    original.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text("broken\n", encoding="utf-8")

    calls = []

    def fake_exec(cmd):
        calls.append(cmd)
        if cmd[:1] == ["powershell"]:
            return 0, "Ethernet\nWi-Fi\n"
        if cmd[:5] == ["netsh", "interface", "ipv4", "set", "dns"]:
            return 0, ""
        return 0, ""

    fake_reg = _FakeWinreg()
    monkeypatch.setattr(rescue, "_is_windows", lambda: True)
    monkeypatch.setattr(rescue, "winreg", fake_reg, raising=False)
    monkeypatch.setattr(rescue, "backup_dir", lambda: bdir)

    rep = rescue.run_rescue(_cfg(), hosts_path=str(hosts_file), exec_fn=fake_exec,
                            log=lambda *a: None)
    names = [s["name"] for s in rep["steps"]]
    assert names == ["hosts_restore", "system_proxy_off", "dns_dhcp", "winsock_reset", "flush_dns"]
    assert rep["supported"] is True and rep["ok"] is True
    assert hosts_file.read_text(encoding="utf-8") == "127.0.0.1 localhost\n"
    killed = {c[3].lower() for c in calls if c[:3] == ["taskkill", "/F", "/IM"]}
    assert killed == {"clash.exe", "mihomo.exe"}
    reg_values = list(fake_reg.store.values())
    assert any(name == "ProxyEnable" and value == 0 for name, _typ, value in reg_values)
    dns_calls = [c for c in calls if c[:5] == ["netsh", "interface", "ipv4", "set", "dns"]]
    assert {c[5] for c in dns_calls} == {"name=Ethernet", "name=Wi-Fi"}
    assert ("netsh", "winsock", "reset") in [tuple(c[:3]) for c in calls]


def test_default_rescue_config_loads_from_data_dir():
    """默认路径必须落在 data/rescue.json（曾误写成 src/data 导致运行期 FileNotFoundError）。"""
    cfg = rescue.load_rescue_config()
    assert len(cfg["proxy_processes"]) >= 10
    assert "system_proxy" in cfg and "network" in cfg


def test_rescue_non_windows_is_noop(monkeypatch):
    monkeypatch.setattr(rescue, "_is_windows", lambda: False)
    rep = rescue.run_rescue(_cfg(), exec_fn=lambda *a: (_ for _ in ()).throw(AssertionError("不应执行")))
    assert rep["supported"] is False and rep["steps"] == [] and rep["ok"] is False


def test_rescue_falls_back_to_latest_backup(tmp_path, monkeypatch):
    bdir = tmp_path / "backup"
    bdir.mkdir()
    (bdir / "hosts.backup_20270101_000000").write_text("latest\n", encoding="utf-8")
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text("broken\n", encoding="utf-8")
    monkeypatch.setattr(rescue, "_is_windows", lambda: True)
    monkeypatch.setattr(rescue, "winreg", _FakeWinreg(), raising=False)
    monkeypatch.setattr(rescue, "backup_dir", lambda: bdir)
    cfg = _cfg()
    cfg["proxy_processes"] = []
    cfg["network"] = {"dns_dhcp": False, "winsock_reset": False, "flush_dns": False}
    rep = rescue.run_rescue(cfg, hosts_path=str(hosts_file), exec_fn=lambda *a: (0, ""),
                            log=lambda *a: None)
    step = rep["steps"][0]
    assert step["name"] == "hosts_restore" and step["source"] == "latest_backup" and step["ok"]
    assert hosts_file.read_text(encoding="utf-8") == "latest\n"
