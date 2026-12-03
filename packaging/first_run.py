#!/usr/bin/env python3
"""Interactive first setup; no command-line passwords, provider calls or secret output."""
import getpass
import os
import re
import stat
from pathlib import Path
from factory.release_config import load, atomic_json
from factory.control_center.auth import CredentialStore


def setup(cfg, prompt=getpass.getpass):
    os.umask(0o077)
    store = CredentialStore(cfg["runtime_dir"])
    if not store.exists():
        while True:
            password = prompt("Задайте пароль владельца (не менее 12 знаков): ")
            confirmation = prompt("Повторите пароль: ")
            if len(password) >= 12 and password == confirmation:
                store.initialize(password)
                password = confirmation = ""
                break
            print("Пароли должны совпадать и содержать не менее 12 знаков.")
    path = Path(cfg["openrouter_key_file"])
    if not path.exists():
        while True:
            key = prompt("Введите ВАШ ключ OpenRouter (ввод скрыт): ").strip()
            if re.fullmatch(r"sk-or-[A-Za-z0-9_-]{20,200}", key):
                break
            print("Неверный формат ключа. Значение не сохранено.")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(key + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        key = ""
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or path.stat().st_nlink != 1 or path.stat().st_mode & 0o077:
        raise ValueError("Файл ключа должен быть обычным личным файлом с правами 600")
    print("Свои учётные данные сохранены. Платных запросов не было.")


if __name__ == "__main__":
    setup(load())
