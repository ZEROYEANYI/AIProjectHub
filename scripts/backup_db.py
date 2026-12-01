"""SQLite 在线备份辅助脚本（供 scripts/backup.ps1 调用）。

用法：python scripts/backup_db.py <source.db> <target.db>
"""

from __future__ import annotations

import sqlite3
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("用法：python backup_db.py <source.db> <target.db>", file=sys.stderr)
        return 2
    source_path, target_path = argv[1], argv[2]
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        with target:
            source.backup(target)
    finally:
        source.close()
        target.close()
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
