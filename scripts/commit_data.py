"""提交 data/generated 的变更（定时任务专用，跨平台）。

用法：``python scripts/commit_data.py``。无变更时静默退出。
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

GENERATED = Path(__file__).resolve().parents[1] / "data" / "generated"


def run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if check and proc.returncode != 0:
        sys.stderr.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        raise SystemExit(f"命令失败（{proc.returncode}）: {' '.join(cmd)}")
    return proc


def main() -> int:
    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    run(["git", "add", "--", str(GENERATED)])
    if run(["git", "diff", "--cached", "--quiet"], check=False).returncode == 0:
        print("no change to commit")
        return 0
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    message = f"data: refresh clean hosts/DoH/DNS ({stamp})"
    run(["git", "commit", "-m", message])
    run(["git", "push"])
    print(f"committed & pushed: {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
