import base64
import binascii
import json
import math
import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.twofactor.totp import TOTP


def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Нужен обычный файл владельца с правами 0600")
        return stream.read()


def create_key(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
        f.write(Fernet.generate_key())


def generator(data):
    if (data.get('format'), data.get('algorithm'), data.get('period'), data.get('digits')) != (
            'TOTP', 'SHA1', 30, 6):
        raise ValueError("Поддерживается только TOTP SHA1 / 30 секунд / 6 цифр")
    try:
        key = base64.b32decode(data['secret'].upper())
    except (AttributeError, KeyError, ValueError, binascii.Error):
        raise ValueError("Некорректный Base32") from None
    if len(key) < 16:
        raise ValueError("Слишком короткий ключ")
    return TOTP(key, 6, hashes.SHA1(), 30)


def seal(cipher, data):
    if not all(isinstance(data.get(k), str) and data[k].strip() for k in ('login', 'password')):
        raise ValueError("Нужны логин и пароль")
    generator(data)
    return cipher.encrypt(json.dumps(data).encode())


def message(cipher, payload, kind, clock):
    data = json.loads(cipher.decrypt(payload))
    if kind == 'credentials':
        return f"Логин: {data['login']}\nПароль: {data['password']}", None
    totp = generator(data)
    now = clock()
    end = (int(now) // 30 + 1) * 30
    left = math.floor(end - now)
    if left < 1:
        return None, end
    code = totp.generate(now).decode()
    return f"Код: {code}. Осталось {left} секунд. Когда войдёте, напишите „зашёл“", end
