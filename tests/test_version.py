"""版本号一致性：包版本与配置版本必须一致，避免界面/报告/UA 各说各话。"""
from ghaccel import __version__, config


def test_version_matches_config():
    assert __version__ == config.VERSION
    assert config.USER_AGENT.startswith(f"ghaccel/{__version__}")
