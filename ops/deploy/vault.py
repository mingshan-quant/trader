"""丞相每小时用 age 公钥加密一次，异机只新增密文。私钥仅在 Mac mini。"""
import hashlib
import io
import os
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from contextlib import closing
from pathlib import Path


def bundle(home, temp):
    """只取交易库、净值及锁。SQLite 自带在线备份包含 WAL，守护仍可写账。"""
    db = home / "runtime/state/tradesv3.sqlite"
    copy = temp / db.name
    if db.is_symlink(): raise ValueError("交易库路径不符")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as dbin, closing(sqlite3.connect(copy)) as dbout:
        dbin.backup(dbout, pages=128)
        if dbout.execute("pragma quick_check").fetchall() != [("ok",)]: raise ValueError("交易库副本未核实")
    paths = [home / "risk" / name for name in ("journal.ndjson", ".tip", ".line", "halt", "continuity")]

    def read():
        files = {}
        for p in paths:
            if p.is_symlink(): raise ValueError("风险账路径不符")
            try: files[p.name] = p.read_bytes()
            except FileNotFoundError:
                if p.name in ("journal.ndjson", ".tip"): raise
        return files

    # 正在落账或交接锁时重读。断档锁在时照存原件，不能为了备份去改账。
    for _ in range(5):
        files = read()
        if files == read(): break
    else: raise ValueError("风险账已变，等下轮再备份")
    archive = temp / "实盘.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(copy, arcname=db.relative_to(home))
        for name, raw in files.items():
            entry = tarfile.TarInfo("risk/" + name)
            entry.size, entry.mode = len(raw), 0o600
            tar.addfile(entry, io.BytesIO(raw))
    return archive


def backup(home):
    binaries = home / ".local/bin"
    rclone = binaries / "rclone"
    with tempfile.TemporaryDirectory(dir=home / "runtime") as tmp:
        archive = bundle(home, Path(tmp))
        encrypted = archive.with_suffix(".gz.age")
        # 不允许远端同名覆盖，且下载回读的是密文，服务器不持解密钥匙。
        stamp = time.strftime("%Y-%m-%d/%H%M%S", time.gmtime())
        target = f"leadarchive:实盘加密备份/{stamp}-{os.urandom(6).hex()}.tar.gz.age"

        def run(*cmd):
            return subprocess.run(cmd, capture_output=True, check=True, timeout=300).stdout

        run(binaries / "age", "-R", home / "runtime/backup-recipient.txt", "-o", encrypted, archive)
        run(rclone, "copyto", "--immutable", "--checksum", encrypted, target)
        with encrypted.open("rb") as f:
            digest = hashlib.sha256()
            for part in iter(lambda: f.read(1024 * 1024), b""): digest.update(part)
        reply = run(rclone, "hashsum", "sha256", "--download", target).splitlines()
        if len(reply) != 1 or reply[0].split()[0] != digest.hexdigest().encode():
            raise ValueError("异机回读不符")
        return target, digest.hexdigest()


if __name__ == "__main__":
    os.umask(0o077)
    print(*backup(Path.home()))
