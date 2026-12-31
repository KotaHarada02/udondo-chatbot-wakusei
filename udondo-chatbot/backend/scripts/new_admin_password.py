"""管理画面 /admin の合言葉を新しく作る。ハッシュを tenant.yaml に、合言葉を .env.local に書く。合言葉は表示しない。

    .venv/bin/python scripts/new_admin_password.py
"""
import base64
import os
import re
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bot.admin import hash_password  # noqa: E402
from src.bot.config import BACKEND_DIR, TENANTS_DIR  # noqa: E402


def put(path: Path, pattern: str, line: str) -> None:
    """pattern に合う行を差し替える。なければ末尾に足す。"""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    text, n = re.subn(pattern, lambda _: line, text, count=1, flags=re.M)
    if not n:
        text = text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    path.write_text(text, encoding="utf-8")


# 100ビットの乱数。ハッシュを公開しても総当たりでは割り出せない
raw = base64.b32encode(secrets.token_bytes(13)).decode().lower()[:20]
password = "-".join(raw[i:i + 5] for i in range(0, 20, 5))
put(TENANTS_DIR / "udondo" / "tenant.yaml", r'^  password_hash: .*$', f'  password_hash: "{hash_password(password, secrets.token_bytes(16))}"')
env_path = BACKEND_DIR.parent / ".env.local"
put(env_path, r"^ADMIN_PASSWORD=.*$", f"ADMIN_PASSWORD={password}")
os.chmod(env_path, 0o600)
print("合言葉を .env.local の ADMIN_PASSWORD に書いた。tenant.yaml をコミットして本番に出すと有効になる")
