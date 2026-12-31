"""管理画面 /admin の合言葉を表示する。.env.local の鍵が Vercel と同じなら、本番の合言葉と同じになる。

    .venv/bin/python scripts/show_admin_password.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bot.config import get_settings  # noqa: E402

print(get_settings().admin_passphrase or "合言葉を作れません。.env.local に SUPABASE_SERVICE_ROLE_KEY か ADMIN_PASSWORD を入れてください")
