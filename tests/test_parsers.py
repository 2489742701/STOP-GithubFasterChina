"""解析层单元测试（纯离线）。"""
from pathlib import Path

from ghaccel import parsers

FIX = Path(__file__).parent / "fixtures"


def test_parse_hosts_basic():
    text = (FIX / "github520_sample.txt").read_text(encoding="utf-8")
    entries = parsers.parse_hosts(text)
    assert entries["github.com"] == ["140.82.114.4", "140.82.113.5"]
    assert entries["raw.githubusercontent.com"] == ["185.199.108.133"]
    assert "invalid.example.com" not in entries          # 非法 IP 被丢弃
    assert all("." in d for d in entries)


def test_parse_hosts_inline_comment_and_order():
    entries = parsers.parse_hosts("1.2.3.4 a.com b.com   # trailing\n# 5.6.7.8 c.com\n")
    assert entries == {"a.com": ["1.2.3.4"], "b.com": ["1.2.3.4"]}


def test_extract_section():
    text = "head\n#steam Start\n1.1.1.1 x.com\n#steam End\ntail"
    assert parsers.extract_section(text, "#steam Start", "#steam End") == "1.1.1.1 x.com"
    assert parsers.extract_section("no markers", "#steam Start", "#steam End") is None


def test_parse_steam_hosts_markers_and_domain_filter():
    text = (FIX / "steam_sample.txt").read_text(encoding="utf-8")
    entries = parsers.parse_steam_hosts(text, ["steamcommunity.com", "store.steampowered.com"],
                                        "#steam Start", "#steam End")
    assert entries == {"steamcommunity.com": ["216.115.110.92"],
                       "store.steampowered.com": ["23.50.17.211"]}
    assert "api.steampowered.com" not in entries            # 不在域名表内


def test_merge_entries_no_overwrite():
    a = {"x.com": ["1.1.1.1"]}
    b = {"x.com": ["2.2.2.2"], "y.com": ["3.3.3.3"]}
    merged = parsers.merge_entries(a, b)
    assert merged["x.com"] == ["1.1.1.1", "2.2.2.2"]
    assert merged["y.com"] == ["3.3.3.3"]


def test_validate_required():
    entries = {"github.com": ["1.2.3.4"]}
    missing = parsers.validate_required(entries, ["github.com", "raw.githubusercontent.com"])
    assert missing == ["raw.githubusercontent.com"]


def test_hosts_to_text_stable():
    entries = {"b.com": ["2.2.2.2"], "a.com": ["1.1.1.1", "9.9.9.9"]}
    first = parsers.hosts_to_text(entries, "t")
    second = parsers.hosts_to_text(dict(reversed(list(entries.items()))), "t")
    assert first == second
    assert "1.1.1.1" in first and "a.com" in first
    lines = [l for l in first.splitlines() if l and not l.startswith("#")]
    assert len(lines) == 2                                # 每域只取首个 IP
