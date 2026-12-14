"""Создаёт настройки только при первом запуске"""

import secrets
from pathlib import Path

root = Path(__file__).resolve().parent
env = root / ".env"
if not env.exists():
    template = (root / ".env.example").read_text()
    with env.open("x") as f:
        env.chmod(0o600)
        f.write(
            template.replace(
                "SECRET_KEY=", "SECRET_KEY=" + secrets.token_hex(40)
            ).replace(
                "POSTGRES_PASSWORD=", "POSTGRES_PASSWORD=" + secrets.token_hex(24)
            )
        )
