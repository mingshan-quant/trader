"""SQLite 在线一致副本和加密归档。还原仅产生新副本，禁止覆盖原库或风控状态。"""

from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
import os
from pathlib import Path
import sqlite3
import tempfile
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_HEADER = b"MSDB1"
_IV = 12
_TAG = 16
_BUFFER = 1024 * 1024


def digest(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


@contextmanager
def _publish(path):
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        copy = Path(folder) / "stage"
        copy.touch(mode=0o600)
        yield copy
        with copy.open("rb") as f:
            os.fsync(f.fileno())
        os.link(copy, path)  # 不会覆盖并发创建的目标
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _check(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()
                or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()):
            raise ValueError("副本不完整")


def snapshot(source, destination, *, deadline=None):
    """只读连接真实数据库，包含 WAL 中已提交内容，不做文件级热拷贝。"""
    def progress(status, remaining, total):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("快照超出允许窗口")

    source = Path(source).resolve(strict=True)
    with _publish(Path(destination).absolute()) as staged:
        with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
              closing(sqlite3.connect(staged)) as dst):
            src.backup(dst, pages=256, progress=progress)
            dst.execute("PRAGMA journal_mode=DELETE")
        _check(staged)
        checksum = digest(staged)
    return checksum


def seal(source, destination, *, key, expected):
    """只接收独立备份密钥。远端保留密文，摘要与密钥由调用方分开保管。"""
    if len(key) != 32:
        raise ValueError("须使用独立的 256 位备份密钥")
    nonce = os.urandom(_IV)
    enc = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(_HEADER + bytes.fromhex(expected))
    content = sha256()
    with _publish(destination) as staged:
        with Path(source).open("rb") as src, staged.open("wb") as dst:
            dst.write(_HEADER + nonce)
            while block := src.read(_BUFFER):
                content.update(block)
                dst.write(enc.update(block))
            dst.write(enc.finalize())
            dst.write(enc.tag)
        if content.hexdigest() != expected:
            raise ValueError("待归档的副本已变")
        checksum = digest(staged)
    return checksum


def restore(archive, destination, *, key, expected):
    """校验认证标签、受信任的明文摘要和库完整性，全部成功才发布到新路径。"""
    if len(key) != 32:
        raise ValueError("备份密钥规格错误")
    with _publish(Path(destination).absolute()) as staged:
        with Path(archive).open("rb") as src, staged.open("wb") as dst:
            if src.read(len(_HEADER)) != _HEADER:
                raise ValueError("未知归档")
            nonce = src.read(_IV)
            start = src.tell()
            length = src.seek(-_TAG, os.SEEK_END) - start
            if length <= 0 or len(nonce) != _IV:
                raise ValueError("归档不完整")
            dec = Cipher(algorithms.AES(key), modes.GCM(nonce, src.read(_TAG))).decryptor()
            dec.authenticate_additional_data(_HEADER + bytes.fromhex(expected))
            src.seek(start)
            while length:
                block = src.read(min(_BUFFER, length))
                if not block:
                    raise ValueError("归档已截断")
                dst.write(dec.update(block))
                length -= len(block)
            dst.write(dec.finalize())
        if digest(staged) != expected:
            raise ValueError("副本摘要不符")
        _check(staged)
    return expected
