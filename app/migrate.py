"""One-way conversion on a stopped copy of a legacy installation."""
import asyncio
import json
from pathlib import Path

from sqlalchemy import select, text

from app.config import DATA_DIR, USERS_DIR, get_settings
from app.db.database import get_session, init_db, close_db
from app.db.models import User
from app.vault import PREFIX, cipher, save_session, read_session, seal, unseal, write_private


async def convert(session, migrate=False):
    for user in (await session.scalars(select(User))).all():
        for attr, purpose in (("_gigachat_auth_key", "gigachat"), ("_proxy_url", "proxy")):
            value = getattr(user, attr)
            if value:
                aad = f"{purpose}:{user.id}"
                if migrate and not value.startswith(PREFIX):
                    setattr(user, attr, seal(value, aad))
                else:
                    unseal(value, aad)
        if migrate:
            user.bot_enabled = False
            user.bot_status = "stopped"


def convert_folder(folder: Path, uid, migrate=False):
    old = folder / "cookies.json"
    if migrate and old.exists():
        cookies = json.loads(old.read_text())
        if not isinstance(cookies, list):
            raise ValueError("Invalid cookie file")
        if not (folder / "cookies.enc").exists():
            save_session(folder, uid, cookies)
        if read_session(folder, uid) != cookies:
            raise RuntimeError("Cookie backup mismatch")
        old.unlink()
    if old.exists() or (folder / "Default").exists():
        raise RuntimeError("Legacy profile detected. Follow DEPLOY_VPS.md")
    read_session(folder, uid)


async def verify_storage(migrate=False):
    cipher()
    settings = get_settings()
    async with get_session() as session:
        await convert(session, migrate)
        convert_folder(Path(settings.user_data_dir), None, migrate)
        for folder in USERS_DIR.glob("*/session"):
            convert_folder(folder, int(folder.parent.name), migrate)
        for name in ("default_proxy", "deepseek_api_key", "gigachat_auth_key"):
            path = DATA_DIR / (name + ".enc")
            value = getattr(settings, name)
            if value and not path.exists():
                if not migrate:
                    raise RuntimeError(f"Store {name} via app.vault before starting")
                raw = value if isinstance(value, str) else value.get_secret_value()
                write_private(path, seal(raw, name))
        if migrate:
            await session.commit()
            if settings.database_url.startswith("sqlite"):
                await session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))


async def main():
    await init_db()
    try:
        await verify_storage(True)
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
