"""Create or update a user in users.json (bcrypt password hash).

Usage:
  python backend/scripts/add_user.py --username demo --password demo123 --name "Демо-пользователь"
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import bcrypt


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--file", default="backend/users.json")
    args = parser.parse_args()

    path = Path(args.file)
    if not path.is_absolute():
        # resolve relative to cwd
        path = Path.cwd() / path
    path.parent.mkdir(parents=True, exist_ok=True)

    users = []
    if path.exists():
        try:
            users = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(users, list):
                raise ValueError("users.json must be a list")
        except Exception as e:
            raise SystemExit(f"Не удалось прочитать {path}: {e}")

    username = args.username.strip()
    if not username:
        raise SystemExit("username не может быть пустым")
    display_name = args.name.strip() or username
    password_hash = bcrypt.hashpw(args.password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")

    updated = False
    for u in users:
        if str(u.get("username", "")).lower() == username.lower():
            u["username"] = username
            u["password_hash"] = password_hash
            u["display_name"] = display_name
            updated = True
            break
    if not updated:
        users.append({"username": username, "password_hash": password_hash, "display_name": display_name})

    path.write_text(json.dumps(users, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    action = "обновлён" if updated else "создан"
    print(f"Пользователь {username!r} {action} в {path}")


if __name__ == "__main__":
    main()
