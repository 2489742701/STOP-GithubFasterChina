"""系统 hosts 读写工具测试（临时目录，不碰真实 hosts）。"""
from pathlib import Path

from ghaccel import config, hosts_io


def test_strip_and_insert_block():
    original = "user line\n# my own\n"
    block = hosts_io.build_block(("GitHub", "1.1.1.1 github.com\n"))
    once = hosts_io.insert_block(original, block)
    assert hosts_io.analyze(once)["has_block"] is True
    assert "user line" in once and "# my own" in once          # 用户内容保留
    twice = hosts_io.insert_block(once, hosts_io.build_block(("GitHub", "2.2.2.2 github.com\n")))
    assert twice.count(config.BLOCK_START) == 1                 # 旧段被替换而非叠加
    assert "2.2.2.2" in twice and "1.1.1.1" not in twice
    stripped = hosts_io.strip_block(twice)
    assert stripped == original
    assert hosts_io.analyze(stripped)["has_block"] is False


def test_atomic_write_and_backup(tmp_path):
    target = tmp_path / "hosts"
    target.write_text("old content\n", encoding="utf-8")
    hosts_io.atomic_write(target, "new content\n")
    assert target.read_text(encoding="utf-8") == "new content\n"
    assert not list(tmp_path.glob("*.tmp"))                      # 无残留临时文件

    backup = hosts_io.backup(str(target), tmp_path)
    assert backup.exists() and backup.read_text(encoding="utf-8") == "new content\n"


def test_analyze_counts_block_entries():
    content = "# top\n1.1.1.1 a.com\n" + config.BLOCK_START + "\n2.2.2.2 b.com\n" + config.BLOCK_END + "\n"
    info = hosts_io.analyze(content)
    assert info["has_block"] and info["block_entries"] == 1 and info["total_lines"] == 2


def test_history_roundtrip(tmp_path):
    path = tmp_path / "cfg.json"
    hosts_io.append_history({"time": "t1", "count": 1, "type": "apply"}, path)
    hosts_io.append_history({"time": "t2", "count": 2, "type": "restore"}, path)
    history = hosts_io.load_history(path)
    assert [h["time"] for h in history] == ["t1", "t2"]
