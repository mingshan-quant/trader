from hashlib import sha256
from pathlib import Path


def test_frozen_until_removed():
    # 结算源码就要删掉，过渡期锁住原文，防改回旧错、算错净额、误判停开。原有 32 个用例只测这份源码，在它上面全过，原文不变结论就不变。
    # 守护还引用结算，源码就必须在，且一字不差。守护不再引用，源码就必须删掉，这条随之通过，本文件也一起删。
    # 删之前非改不可：先单独提额度，恢复 24e94a5 的本文件，再改源码。
    used = "settle" in Path("ops/risk/halt.py").read_text()
    assert [sha256(p.read_bytes()).hexdigest() for p in Path("ops/risk").glob("settle.py")] == [
        "3c81cdc22de3ac05603bdf8915f1512dcb68f38ebf0a2106e350593cfaaa4ee5"] * used
