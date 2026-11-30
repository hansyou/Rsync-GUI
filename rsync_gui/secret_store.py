"""口令加密存储：Fernet（cryptography）+ 本地密钥文件

- 密钥文件 data/secret.key（0600），首次使用时自动生成
- 口令只存密文、API 不回传（write-only），执行时才解密
- 安全边界：防数据库/备份/导出文件泄漏，不防整机沦陷（密钥文件与数据库同机）
"""

import os
import threading

from cryptography.fernet import Fernet

_fernet = None
_lock = threading.Lock()


def _get_data_dir():
    data_dir = os.environ.get("RSYNC_GUI_DATA")
    if data_dir:
        return data_dir
    return os.path.join(os.getcwd(), "data")


def _get_fernet():
    global _fernet
    with _lock:
        if _fernet is None:
            key_path = os.path.join(_get_data_dir(), "secret.key")
            if os.path.exists(key_path):
                with open(key_path, "rb") as f:
                    key = f.read().strip()
            else:
                os.makedirs(_get_data_dir(), exist_ok=True)
                key = Fernet.generate_key()
                # 0600，仅属主可读写
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(key)
            _fernet = Fernet(key)
        return _fernet


def encrypt(plaintext):
    """加密口令；空串原样返回空串"""
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token):
    """解密口令；空串或解密失败（密钥文件更换/损坏）返回空串"""
    if not token:
        return ""
    try:
        return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:
        return ""
