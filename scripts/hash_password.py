"""生成可写进 .env 的 ADMIN_PASSWORD_HASH。

用法：
    .venv/Scripts/python.exe scripts/hash_password.py "你的强口令"
    .venv/Scripts/python.exe scripts/hash_password.py        # 交互式，不回显

生成后把输出整行填进 .env：
    ADMIN_PASSWORD_HASH=pbkdf2_sha256$600000$...

同时删掉 ADMIN_PASSWORD，避免明文留在配置里。
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.security import PBKDF2_ITERATIONS, hash_password, verify_password  # noqa: E402


def main() -> int:
    if len(sys.argv) > 1:
        password = sys.argv[1]
        print("警告：命令行传参会在进程列表和 shell 历史里留下明文。", file=sys.stderr)
    else:
        password = getpass.getpass("输入新口令（不回显）：")
        confirm = getpass.getpass("再输入一次：")
        if password != confirm:
            print("两次输入不一致", file=sys.stderr)
            return 1

    if len(password) < 12:
        print("口令至少 12 位", file=sys.stderr)
        return 1

    hashed = hash_password(password)
    ok, needs_rehash = verify_password(password, hashed)
    if not ok or needs_rehash:
        print("哈希自检失败", file=sys.stderr)
        return 1

    print("\n把下面这行填进 .env，然后删除 ADMIN_PASSWORD：\n")
    print(f"ADMIN_PASSWORD_HASH={hashed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
