import base64, hashlib, io, json, os, plistlib, subprocess, pytest, test_halt
from contextlib import nullcontext
from unittest.mock import patch
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from ops.backup import unlocked
from ops.risk import unlock
from ops.risk.halt import F, Guard

fixture = test_halt.fixture  # 假交易所、假 Freqtrade、临时目录，和守护的测试同一套

def beats(root, ex, ft, now, n=1):
    # 守护重新起来跑 n 拍，返回最后一拍的状态。
    with Guard(root, ex, ft) as g:
        return [g.step() for now[0] in range(now[0] + 6, now[0] + 6 * n + 1, 6)][-1]

KEY, OTHER = (ec.generate_private_key(ec.SECP256R1()) for _ in "12")

def sign(root, key=KEY):
    # 明山过了验证框，Mac mini 就对着丞相上眼下的锁签一次。
    lock = hashlib.sha256(b"".join((root / name).read_bytes() for name in ("halt", "continuity") if (root / name).exists())).hexdigest()
    return base64.b64encode(key.sign(lock.encode(), ec.ECDSA(hashes.SHA256()))).decode()

def click(root, ex, ft, now, copy, token=None, end="\n"):
    # 照丞相上的起法跑真入口，只有交易所和 Freqtrade 是假的。end 是副本传完了的记号。
    (root / "unlock.pub").write_bytes(base64.b64encode(KEY.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)))
    with (patch("ccxt.binanceusdm", return_value=ex), patch("ops.risk.unlock.FtRestClient", return_value=ft), patch("ops.risk.unlock.PUB", root / "unlock.pub"),
          patch.dict(os.environ, RISK_DIR=str(root), FT_PRIVATE_CONFIG=str(root / "ft.json")),
          patch("sys.stdin", io.StringIO((sign(root) if token is None else token) + "\n" + copy + end)), patch("sys.stdout", io.StringIO()) as out):
        unlock.main()
    return out.getvalue()

# 净值走过 1、1.25、1.3，三份账在 kept，Mac mini 的副本停在 1.25。每行是出了什么事、副本在不在、这时的权益，再是该说什么、账的序号、峰值。
FALL = lambda journal, ex, ft, now: ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="90") or beats(journal.parent, ex, ft, now)  # 先跌到线，锁上
@pytest.mark.parametrize("hurt,copied,equity,said,sequence,peak", [
    # 全停：峰值从当时净值重算，低于 1 也接得上。
    (lambda *_: None, True, 90, "全停已解除，接着原账算", 5, "9/10"),
    # 断档：账坏了、没了、倒退了，都从副本接回，峰值不降。正好撞上划转，再取一次，不当成接不上。
    (lambda journal, *_: journal.write_text("{"), True, 110, "断档已解除，接着原账算", 3, "5/4"),
    (lambda journal, *_: journal.unlink(), True, 110, "断档已解除，接着原账算", 3, "5/4"),
    (lambda journal, kept, *_: journal.write_text(kept[0]), True, 110, "断档已解除，接着原账算", 3, "5/4"),
    (lambda journal, kept, ex, *_, rows=[[dict(tranId=1, time=10 ** 12, income="5", incomeType="TRANSFER", asset="USDT")]]: journal.unlink() or setattr(
        ex.fapiPrivateGetIncome, "side_effect", lambda q: rows.pop() if rows else []), True, 110, "断档已解除，接着原账算", 3, "5/4"),
    # 丞相上换成了另一本账，自己读得通，份额不对，要以副本为准。
    (lambda journal, kept, ex, ft, now: ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="1000") or Guard(
        journal.with_name("另一本"), ex, ft).__enter__().step(init=True) and journal.write_text((journal.with_name("另一本") / journal.name).read_text()),
     True, 110, "断档已解除，接着原账算", 3, "5/4"),
    # 只坏了指纹，丞相原账还读得通，它记着更高的峰值就用它的。没有副本也接得上。
    (lambda journal, *_: journal.with_name(".tip").write_text("x"), True, 110, "断档已解除，接着原账算", 4, "13/10"),
    (lambda journal, *_: journal.with_name(".tip").unlink(), False, 110, "断档已解除，接着原账算", 4, "13/10"),
    # 两边都读不通，或副本太旧、交易所已经查不到那么早的流水，才重新起算。
    (lambda journal, *_: journal.write_text("{"), False, 110, "旧账接不上，重新起算", 1, "1"),
    (lambda journal, kept, ex, ft, now: journal.unlink() or now.__setitem__(0, 10 ** 7), True, 110, "旧账接不上，重新起算", 3, "1"),
    # 接回来才发现已经跌到线，或锁的标记丢了、账里还记着锁，转为全停，不能就这么放行。
    (lambda journal, *_: journal.unlink(), True, 100, "转为全停", 3, "5/4"),
    (lambda journal, kept, *desk: FALL(journal, *desk) and (journal.with_name("halt").unlink() or journal.with_name(".tip").unlink()),
     True, 110, "转为全停", 5, "13/10"),
    # 同上，但隔得太久，旧账也接不上了。重新起算也不能把账里的锁弄丢。
    (lambda journal, kept, ex, ft, now: (FALL(journal, ex, ft, now), journal.with_name("halt").unlink(), journal.with_name(".tip").unlink(), now.__setitem__(0, 10 ** 7)),
     False, 110, "重新起算。单位净值 1.0000，峰值 1.0000。净值到过全停线，转为全停", 5, "1"),
    # 全停以后账又坏了，也从副本接，照样从当时净值重算。
    (lambda journal, kept, *desk: FALL(journal, *desk) and journal.write_text("{"), True, 90, "全停已解除，接着原账算", 3, "9/10"),
    # 亏穿过零又补了钱，旧份额没法再算，重新起算。写成负峰值，账就再也读不通。
    (lambda journal, kept, ex, ft, now: (ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="-5"), beats(journal.parent, ex, ft, now),
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="200"), ex.configure_mock(
        **{"fapiPrivateGetIncome.return_value": [dict(tranId=1, time=now[0] * 1000 + 1000, income="100", incomeType="TRANSFER", asset="USDT")]})),
     True, 95, "全停已解除，旧账接不上，重新起算", 5, "1"),
])
def test_release(fixture, hurt, copied, equity, said, sequence, peak):
    (root, ex, ft, now), locks = fixture, lambda: [name for name in ("halt", "continuity") if (root / name).exists()]
    journal, account, bot = root / "journal.ndjson", ex.fapiPrivateV2GetAccount.return_value, ft.show_config.return_value
    ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status": "starting"}
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    kept = [journal.read_text(), *(account.update(totalMarginBalance=e) or beats(*fixture) and journal.read_text() for e in ("125", "130"))]
    hurt(journal, kept, ex, ft, now)
    # 十分钟没人点，还锁着。点的时候断了一下网，当场停手，不许当成接不上、换成重新起算。
    assert account.update(totalMarginBalance=str(equity)) or beats(*fixture, n=100) in ("hold", "flat") and (was := locks())
    # 没口令、口令是别的钥匙签的，什么都不碰。
    before = journal.exists() and journal.read_text()
    for bad in "", "x", sign(root, OTHER):
        assert "口令对不上" in click(*fixture, kept[1] * copied, bad) and locks() == was and (journal.exists() and journal.read_text()) == before
    used = sign(root)
    with patch.object(ex, "fapiPrivateV2GetAccount", side_effect=[TimeoutError, account]):
        assert click(*fixture, kept[1] * copied).startswith("没解除，锁还在：TimeoutError") and locks() == was
    # 点一次就解，留一条编号等于文件名的解锁事件，守护重起就放行。
    # 断档不必先清仓，委托还挂着也解，不碰仓。
    with patch.object(ex, "fapiPrivateGetOpenOrders", return_value=[{}] if was == ["continuity"] else []):
        assert said in click(*fixture, kept[1] * copied) and not ft.forceexit.called
    assert ft.start.called == ("转为" not in said) and (bot["state"] == "running" or "转为" in said)
    assert (state := json.loads(journal.read_text())["state"])["sequence"] == sequence and state["nav"]["peak"] == peak
    assert sum(map(unlocked, (root / "events").iterdir())) == 1  # Mac mini 的备份认得，才会把旧锁收走
    assert beats(*fixture) == ("flat" if "转为" in said else "ready")
    # 从这个峰值跌两成，又锁上。守护没停、委托没清完、Freqtrade 不回话，点了都不解。都好了再点就解，没有锁了再点什么都不做。
    assert account.update(totalMarginBalance=str(float(F(4, 5) * F(peak) * F(state["nav"]["shares"])))) or beats(*fixture) == "flat"
    assert "口令对不上" in click(*fixture, kept[1], used) and locks() == ["halt"]  # 上一把锁的口令，解不了这一把
    for trouble in Guard(root, ex, ft), patch.object(ex, "fapiPrivateGetOpenOrders", return_value=[{}]), patch.object(ft, "start", return_value=None):
        with trouble: assert "已解除" not in click(*fixture, kept[1]) and locks() == ["halt"]
        now[0] += 6  # 再点总要过几秒
    assert "全停已解除" in click(*fixture, kept[1]) and beats(*fixture) == "ready" and "没有锁" in click(*fixture, kept[1])

# 峰值 1.3 的两份账都接得上，权益已经跌到 100。点的时候有一样暂时读不到、读不清，每行是那一下出的事。
def glitch(ex, name, times, bad):
    # 头几次的应答坏掉，后面照常。
    real, calls = getattr(ex, name), iter(range(99))
    return patch.object(ex, name, side_effect=lambda *a: {**real(*a), **bad} if next(calls) < times else real(*a))

ACCOUNT, BLANK = "fapiPrivateV2GetAccount", dict(totalMarginBalance="")
@pytest.mark.parametrize("trouble,cut,said", [
    # 只缺一次格，再取一次就读到了，照样认出已经跌到全停线。
    (lambda ex: glitch(ex, ACCOUNT, 1, BLANK), None, "转为全停"),
    # 连着读不清，次数再多也不算接不上。
    *((lambda ex, n=n: glitch(ex, ACCOUNT, n, BLANK), None, "锁还在：ValueError") for n in (2, 4, 9)),
    (lambda ex: glitch(ex, ACCOUNT, 4, dict(multiAssetsMargin=None)), None, "锁还在：ValueError"),
    (lambda ex: patch.object(ex, "fapiPrivateGetIncome", side_effect=[{}] * 4 + [[]] * 9), None, "锁还在：ValueError"),
    # 交易所报错了时间，往前往后都一样。旧账其实没过期。
    *((lambda ex, t=t: glitch(ex, "fapiPublicGetTime", 8, dict(serverTime=t)), None, "锁还在：" + kind) for t, kind in ((1, "ValueError"), (10 ** 10, "Stale"))),
    # 丞相的账在，只是这一下读不出来。
    (lambda ex: patch("ops.risk.unlock.snapshot", side_effect=PermissionError), None, "锁还在：PermissionError"),
    # 副本半路断了：一个字没到、到了一半、只差最后的记号。
    *((lambda ex: nullcontext(), n, "副本没传完") for n in (0, 99, 9999)),
])
def test_unclear_is_not_broken(fixture, trouble, cut, said):
    root, ex, ft, now = fixture
    journal, account, bot = root / "journal.ndjson", ex.fapiPrivateV2GetAccount.return_value, ft.show_config.return_value
    ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status": "starting"}
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    first = journal.read_text()
    account.update(totalMarginBalance="130")
    assert beats(*fixture) == "ready"
    copy = journal.read_text()
    journal.write_text(copy if cut is None else first)  # 副本断了的几行，丞相的账还倒退了，只剩副本记得峰值
    (root / ".tip").unlink()
    account.update(totalMarginBalance="100")
    assert beats(*fixture) == "hold"
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    with trouble(ex):
        assert said in click(*fixture, copy if cut is None else copy[:cut], end="\n" if cut is None else "")
    if "转为" not in said:
        # 账、锁都没动，没叫 Freqtrade 开工，守护重起还是停着。读得清了再点，接回原账。
        assert {name: (root / name).read_bytes() for name in before if name != "unlock.pub"} == before and not ft.start.called
        assert beats(*fixture) == "hold" and "转为全停" in click(*fixture, copy)
    nav = json.loads(journal.read_text())["state"]["nav"]
    assert (nav["peak"], nav["locked"]) == ("13/10", True) and not ft.start.called
    assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()

def test_unclear_does_not_switch_books(fixture):
    # 丞相上换成了另一本账，自己读得通，份额不对。副本接的时候读不清，不能改接这一本。
    root, ex, ft, now = fixture
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    copy = (root / "journal.ndjson").read_text()
    with Guard(root / "另一本", ex, ft) as other, patch.dict(ex.fapiPrivateV2GetAccount.return_value, totalMarginBalance="50"):
        other.step(init=True)
    (root / "journal.ndjson").write_text((root / "另一本/journal.ndjson").read_text())
    assert beats(*fixture) == "hold"
    with glitch(ex, ACCOUNT, 2, BLANK):
        assert "没解除" in click(*fixture, copy) and (root / "continuity").exists() and not ft.start.called

# 临时目录里的假家当：Mac mini 的副本和锁、丞相的锁，再加几个假命令。验证框过了就真跑那条管理员命令，只把钥匙目录换到临时目录。
# ssh 把要在丞相上跑的那段就地跑掉，docker 只记下叫了什么，把收到的存进 sent，守护日志的末行是 SAID，JAM 是排在它后面、走另一路的报错。每次都当连接中途断了：报错那一路关着，docker 写不出进度就死，还来一个挂断。
WORLD = r"""here=$PWD; peer="$HOME/Library/Application Support/mingshan-quant/halt-backup-v5"; mkdir -p "$peer" "$HOME/risk"; 
case $COPY in 没有) ;; 读不出) mkdir "$peer/journal.ndjson" ;; *) echo 副本 > "$peer/journal.ndjson" ;; esac
[ -z "$LOCK" ] || printf 旧 > "$peer/$LOCK"; [ -z "$FAR" ] || printf 锁 > "$HOME/risk/$FAR"; cd "$HOME"
cat > osascript <<'E'
#!/bin/sh
[ -z "$CODE" ] || exit $CODE
echo 要密码 >> "$HOME/log"
exec /bin/sh -c "$(printf %s "$2" | sed "s/^do shell script \"//; s/\" with prompt \".*//; s|/Library/Application Support/mingshan-quant|$HOME/root|g")"
E
printf '#!/bin/sh\n[ -z "$CUT" ] || exit 255\nfor far; do :; done; cd "$HOME"; exec /bin/sh -c "$far" 2>&-\n' > ssh
printf '#!/bin/sh\n[ "$1" = -n ] && shift && exec "$@"\n' > sudo
cat > docker <<'E'
#!/bin/sh
case "$*" in ps*) echo 守护; exit;; inspect*NetworkMode*守护) echo 网; exit;; inspect*Env*守护) echo "-e FT_URL=甲 -e 乙=丙 "; exit;; inspect*Image*守护) echo 镜像; exit;; logs*守护)
  { printf 'ready\n%s\n' "$SAID"; [ -z "$JAM" ] || echo "2$JAM"; } | case "$*" in *--tail*) tail -n 1;; *) cat;; esac |
    while read -r line; do case $line in 2*) echo "$line" >&2;; *) echo "$line";; esac; done; exit;; esac
echo 进度 >&2 || exit; kill -HUP $PPID
echo "$@" >> "$HOME/log"
case "$1" in run) /bin/cat > "$HOME/sent"; [ -z "$DOWN" ] || exit 1; echo 丞相说已解除;; esac
E
[ -z "$JUNK" ] || printf '#!/bin/sh\necho "$JUNK"\n' > sha256sum
chmod +x *; cd "$here"; export PATH="$HOME:$PATH"
[ -n "$BARE" ] || for again in 1 2; do /bin/sh ops/launchd/unlock.sh 装 > "$HOME/pub$again"; done; : > "$HOME/log"
printf "$ASKED" | /bin/sh ops/launchd/unlock.sh; echo ====; cat "$HOME/log"
"""
MINE = r"POST / HTTP/1.1\r\nHost: x\r\nOrigin: http://127.0.0.1:8420\r\nContent-Length: 0\r\n\r\n"
KEPT = "要密码\nstart 守护\n"  # 没停守护，只确认它在跑
WENT = """要密码
stop 守护
run --rm -i --volumes-from 守护 --network 网 -e FT_URL=甲 -e 乙=丙 --entrypoint python 镜像 -B -m ops.risk.unlock
start 守护
"""
def press(home, **world):
    # 真跑一遍网页，返回网页和假命令记下的账。
    page, _, log = subprocess.run(["/bin/sh", "-c", WORLD], env=dict(HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="C.UTF-8", **world),
                                  capture_output=True, text=True).stdout.partition("====\n")
    return page, log

@pytest.mark.parametrize("world,shown,went", [
    (dict(ASKED=MINE, FAR="halt"), "没有锁，不用解除", ""),
    (dict(LOCK="halt", ASKED=r"GET / HTTP/1.1\r\n\r\n"), "<button>解除全停", ""),
    # 不写来源直接发，或别的网页替他点，都只给看。
    (dict(LOCK="continuity", ASKED=r"POST / HTTP/1.1\r\n\r\n"), "<button>解除全停", ""),
    (dict(LOCK="halt", ASKED=MINE.replace("8420", "80")), "<button>解除全停", ""),
    # 连不上丞相，或丞相上已经没锁，不叫他白输密码。
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", CUT="1"), "没读到丞相上的锁", ""),
    (dict(LOCK="halt", ASKED=MINE), "这一页看的是 Mac mini 的副本，过几分钟还显示锁着，大将军来对。</p>", ""),
    # 丞相回的锁摘要要拼进管理员的命令，夹了别的字就不用。
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", JUNK="0 | touch $HOME/pwned #".ljust(64, "0")), "没读到丞相上的锁", ""),
    # 验证框没过，或钥匙没装，不去丞相。过了才去，口令和副本送到，解没解成都把守护起回来。
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", CODE="1"), "没确认，锁还在", ""),
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", BARE="1"), "钥匙还没装", "要密码\n"),
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", SAID="flat"), "丞相说已解除", WENT),
    (dict(LOCK="continuity", ASKED=MINE, FAR="continuity", SAID="hold", DOWN="1"), "丞相没回话", WENT),
    (dict(LOCK="halt", ASKED=MINE.replace("127.0.0.1", "localhost"), FAR="halt", SAID="flat"), "这一页看的是 Mac mini 的副本，晚一分钟，过一分钟再刷新。</p>", WENT),
    # 全停还没清完：正在清、刚锁上还没写状态、读不到日志，都不停守护。标记丢了但守护在清，也一样。
    *((dict(LOCK=lock, ASKED=MINE, FAR=lock, SAID=last), "还没清完，守护在清", KEPT)
      for lock, last in (("halt", "halt"), ("halt", "ready"), ("halt", ""), ("continuity", "halt"))),
    # 连不上 Freqtrade 的报错排在状态后面，盖不住状态：在清的照样不停，清完的照样解。
    (dict(LOCK="continuity", ASKED=MINE, FAR="continuity", SAID="halt", JAM="Connection error"), "还没清完，守护在清", KEPT),
    (dict(LOCK="halt", ASKED=MINE, FAR="halt", SAID="flat", JAM="Connection error"), "丞相说已解除", WENT),
    # 没有副本，照样说传完了。副本在却读不出来，就不说。
    *((dict(LOCK="continuity", ASKED=MINE, FAR="continuity", SAID="hold", COPY=copy), "丞相说已解除", WENT) for copy in ("没有", "读不出")),
])
def test_page(tmp_path, monkeypatch, world, shown, went):
    page, log = press(tmp_path, **world)
    assert page.startswith("HTTP/1.1 200 OK\nContent-Type: text/html; charset=utf-8\n") and shown in page
    assert page.count("<button>") == shown.count("<button>") and log == went
    if went == WENT:
        # 送去的口令，丞相拿装的时候印出的公钥验得过，换一把锁就验不过。口令不上网页。重装不换钥匙，钥匙别人读不到。
        token, copy = (tmp_path / "sent").read_text().split("\n", 1)
        monkeypatch.setattr(unlock, "PUB", tmp_path / "pub1")
        mark = tmp_path / "risk" / world["FAR"]
        assert unlock.signed([mark], token) and copy == {"没有": "\n", "读不出": ""}.get(world.get("COPY"), "副本\n\n") and token not in page
        assert mark.write_text("下一把") and not unlock.signed([mark], token)
        assert (tmp_path / "pub1").read_text() == (tmp_path / "pub2").read_text() and (tmp_path / "root/unlock.key").stat().st_mode & 0o77 == 0
    # 只听本机，端口和网页认的来源是同一个。
    with open("ops/launchd/org.mingshan.quant.unlock.plist", "rb") as f:
        assert plistlib.load(f)["Sockets"]["Listeners"] == {"SockNodeName": "127.0.0.1", "SockServiceName": "8420"}

@pytest.mark.parametrize("at", [0, 12, 24])
def test_click_keeps_take_over(fixture, tmp_path_factory, monkeypatch, at):
    # 全停、有仓、Freqtrade 不应答，明山点一次解除。守护仍要按原时刻自己平仓。
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    guard = Guard(root, ex, ft).__enter__()
    assert guard.step() == "ready"
    ft.stopbuy.side_effect = ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    start = now[0] = now[0] + 6
    for now[0] in range(start, start + 31, 6):
        expected = int(now[0] > start)
        assert ex.fapiPrivatePostOrder.call_count == expected
        last = guard.step()
        if now[0] == start + at:
            page, log = press(tmp_path_factory.mktemp("家"), LOCK="halt", FAR="halt", ASKED=MINE, SAID=last)
            if "stop 守护" in log:  # 停了就是换了一个新进程
                guard.__exit__()
                guard = Guard(root, ex, ft).__enter__()
    guard.__exit__()
    ex.fapiPrivatePostOrder.assert_called_once_with(test_halt.CLOSE["空"])
    assert "还没清完" in page and (root / "halt").exists()

def test_installed_public_key():
    # 随部署交付验签公钥，避免明山确认后仍无法解除全停。
    assert unlock.PUB.read_bytes().strip()


@pytest.mark.parametrize("case", ["正常", "首拍读错", "副本慢一拍", "别的账", "仅附档有锁", "确认全停"])
def test_peak_after_gap_release(fixture, case):
    root, ex, ft, now = fixture
    journal, line = root / "journal.ndjson", root / ".line"
    account, bot = ex.fapiPrivateV2GetAccount.return_value, ft.show_config.return_value
    ft.stopbuy.side_effect = lambda: bot.update(state="paused")
    ft.start.side_effect = lambda: bot.update(state="running") or {"status": "starting"}
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    copy = journal.read_text()
    if case == "副本慢一拍": assert beats(*fixture) == "ready"
    (root / "continuity").touch()
    account["totalMarginBalance"] = "125"
    assert beats(*fixture) == "hold"
    if case == "别的账":
        row = json.loads(line.read_text())
        row.pop("digest")
        row["prev"] = "0" * 64
        row["digest"] = hashlib.sha256(unlock.encode(row)).hexdigest()
        line.write_bytes(unlock.encode(row) + b"\n")
    if case in ("仅附档有锁", "确认全停"):
        account["totalMarginBalance"] = "100"
        assert beats(*fixture) == "flat" and (root / "halt").exists()
        if case == "仅附档有锁": (root / "halt").unlink()
    account["totalMarginBalance"] = "101"
    said = click(*fixture, copy)
    if case == "仅附档有锁":
        assert "转为全停" in said and (root / "halt").exists() and not ft.start.called
        return
    assert "已解除" in said and not (root / "halt").exists()
    account["totalMarginBalance"] = "100"
    def read(path):
        if path == journal: raise PermissionError
        return unlock.snapshot(path)
    with patch("ops.risk.halt.snapshot", read) if case in ("首拍读错", "确认全停") else nullcontext():
        result = beats(*fixture)
    if case in ("确认全停", "别的账"):
        assert result in ("hold", "ready") and not (root / "halt").exists()
        assert beats(*fixture) == "ready" and not line.exists()
    else:
        assert result == "flat" and (root / "halt").exists()


@pytest.mark.parametrize("case", ["写账", "未到线", "时钟"])
def test_reconnect(fixture, case):
    root, ex, ft, now = fixture
    journal, account = root / "journal.ndjson", ex.fapiPrivateV2GetAccount.return_value
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    bot = ft.show_config.return_value
    ft.stopbuy.side_effect = lambda: bot.update(state="paused")
    ft.start.side_effect = lambda: bot.update(state="running") or {"status": "starting"}
    copy = journal.read_text()
    account["totalMarginBalance"] = "125"
    assert beats(*fixture) == "ready"
    (root / ".tip").unlink()
    assert beats(*fixture) == "hold"
    before = journal.read_bytes()
    account["totalMarginBalance"] = "101" if case == "未到线" else "100"
    if case == "时钟":
        end = 90 * 86400 + 60
        with patch("time.time", return_value=end), glitch(ex, "fapiPublicGetTime", 8, dict(serverTime=(end+120)*1000)):
            assert "锁还在" in click(*fixture, before.decode())
    else:
        def write(path, data, save=unlock.put):
            if path == journal: raise OSError
            save(path, data)
        with patch.object(unlock, "put", write):
            assert "锁还在" in click(*fixture, copy)
    assert journal.read_bytes() == before and not ft.start.called
    assert (root / "continuity").exists()
    assert (root / "halt").exists() == (case == "写账")
    account["totalMarginBalance"] = "110"
    assert beats(*fixture) == ("flat" if case == "写账" else "hold")
    assert not (root / ".writer").read_bytes()


@pytest.mark.parametrize("case,equity,shares,value,locked", [
    ("高点", "120", "100", "6/5", True),
    ("已停", "140", "100", "7/5", True),
    ("已记", "75", "200/3", "9/8", True),
    ("新转出", "90", "200/3", "27/20", False),
    ("再涨", "110", "200/3", "33/20", False),
    ("异号", "90", "", "", None),
    ("异代", "120", "100", "6/5", False),
])
def test_reconnect_copy(fixture, case, equity, shares, value, locked):
    root, ex, ft, now = fixture
    journal = root / "journal.ndjson"
    original = journal.read_text()
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    ft.start.return_value = {"status": "starting"}
    account = ex.fapiPrivateV2GetAccount.return_value
    def withdraw():
        account["totalWalletBalance"] = "50"
        ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=1,
                                                   time=now[0]*1000-1000, income="-50")]
    if case == "已记": withdraw()
    account["totalMarginBalance"] = "100" if case == "已记" else "125"
    assert beats(*fixture, n=2 if case in ("高点", "已停") else 1) == "ready"
    copy = journal.read_text()
    journal.write_text(original)
    (root / ".tip").write_text(json.loads(original)["digest"])
    (root / "continuity").touch()
    now[0] += 6
    if case in ("新转出", "再涨", "异号"): withdraw()
    account["totalMarginBalance"] = {"高点": "150", "已停": "150", "已记": "75", "异代": "150"}.get(case, "100")
    assert beats(*fixture) == "hold"
    if case == "已停":
        account["totalMarginBalance"] = "120"
        assert beats(*fixture) == "halt"
        (root / "halt").unlink()
    now[0] += 6
    account["totalMarginBalance"] = equity
    if case == "异号":
        ex.fapiPrivateGetIncome.return_value[0]["tranId"] = 2
        assert "锁还在" in click(*fixture, copy)
        assert (root / "continuity").exists() and journal.read_text() == original and not ft.start.called
        return
    if case == "异代":
        line = root / ".line"
        row = json.loads(line.read_bytes())
        row.pop("digest")
        row["state"]["nav"]["born"] -= 1000
        row["digest"] = hashlib.sha256(unlock.encode(row)).hexdigest()
        line.write_bytes(unlock.encode(row) + b"\n")
    assert "断档已解除" in click(*fixture, copy)
    nav = unlock.snapshot(journal)[1]["nav"]
    peak = "5/4" if case == "异代" else str(max(F("3/2"), F(value)))
    assert (nav["shares"], nav["value"], nav["peak"]) == (shares, value, peak)
    assert nav["locked"] == (root / "halt").exists() == locked
    assert ft.start.called != locked


@pytest.mark.parametrize("lag", [1, 2])
@pytest.mark.parametrize("move,first,balance,shares", [
    (50, 185, 160, F(1600, 11)), (50, 185, 169, F(16900, 119)), (-50, 75, 65, 60), (-50, 75, 73, 60), (0, 125, 110, 100),
])
def test_copy_with_receipts(fixture, lag, move, first, balance, shares):
    root, ex, ft, now = fixture
    j, tip = root / "journal.ndjson", root / ".tip"
    initial = j.read_bytes(), tip.read_bytes()
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    ft.start.return_value = {"status": "starting"}
    account = ex.fapiPrivateV2GetAccount.return_value
    account.update(totalMarginBalance="150")
    assert beats(*fixture, n=lag) == "ready"
    copy = j.read_text()
    j.write_bytes(initial[0])
    tip.write_bytes(initial[1])
    with Guard(root, ex, ft) as guard: guard.event("continuity", "模拟")
    account.update(totalMarginBalance="125")
    assert beats(*fixture) == "hold"
    ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT" if move else "BNB",
                                                 tranId=1, time=now[0]*1000+1000, income=str(move or 1))]
    account.update(totalWalletBalance=str(100+move), totalMarginBalance=str(first))
    assert beats(*fixture) == "hold"
    account.update(totalMarginBalance=str(balance))
    assert beats(*fixture, n=2) == "hold"
    now[0] += 6
    assert "断档已解除" in click(*fixture, copy)
    nav = unlock.snapshot(j)[1]["nav"]
    # 回执没有划入时的成交价，上一拍的报价不能推翻副本按当前余额算出的全停。
    assert F(nav["shares"]) * F(nav["value"]) == balance
    assert (nav["shares"], nav["value"], nav["peak"]) == (str(shares), str(F(balance)/shares), "3/2")
    assert nav["locked"] == (root / "halt").exists() == (5*balance <= 6*shares)
    assert ft.start.called != nav["locked"]


@pytest.mark.parametrize("mode", range(21))
def test_copy_settled(fixture, mode):
    root, ex, ft, now = fixture
    j, tip = root / "journal.ndjson", root / ".tip"
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    ft.start.return_value = {"status": "starting"}
    held, _ = test_halt.guard_position(ex, ft)
    a = ex.fapiPrivateV2GetAccount.return_value
    rows = []
    def quote(equity, wallet):
        held["markPrice"] = str(100 + equity - F(str(wallet)))
        a.update(totalMarginBalance=str(equity), totalWalletBalance=str(wallet), totalUnrealizedProfit=str(F(equity) - F(str(wallet))))
    def add(kind, amount):
        rows.append(dict(asset="USDT", incomeType=kind, symbol="ETHUSDT", tranId=len(rows)+1,
                         time=now[0]*1000+1000, income=str(amount)))
    quote(100, 100)
    assert beats(*fixture) == "ready"
    original = j.read_bytes(), tip.read_bytes()
    quote(150, 100)
    assert beats(*fixture) == "ready"
    copy = j.read_text()
    j.write_bytes(original[0])
    tip.write_bytes(original[1])
    with Guard(root, ex, ft) as guard: guard.event("continuity", "模拟")
    quote(125, 100)
    assert beats(*fixture) == "hold"
    transfer = {5: "INTERNAL_TRANSFER", 6: "STRATEGY_UMFUTURES_TRANSFER", 7: "CROSS_COLLATERAL_TRANSFER",
                10: "INTERNAL_TRANSFER", 11: "INTERNAL_TRANSFER"}
    add(transfer.get(mode, "TRANSFER"), 50)
    if mode == 8: rows[0]["time"] = now[0]*1000-1
    if 12 <= mode < 20:
        add("TRANSFER", 20)
        rows[1]["time"] += 1000
        if mode in (14, 15): rows[1]["asset"] = "BNB"
        else: rows[0]["income"] = "30"
        ex.fapiPrivateGetIncome.return_value = rows if mode in (12, 14) else rows[1:]
        quote(175, 150)
        assert beats(*fixture) == "hold"
    quote(195 if mode == 20 else 180, 150)
    if mode in (1, 8, 20): assert beats(*fixture) == "hold"
    ex.fapiPrivateGetIncome.return_value = rows
    assert beats(*fixture) == "hold"
    if mode in (2, 4): add("FUNDING_FEE", "-0.01")
    closed = mode in (3, 9)
    if closed:
        if mode == 9: ex.fapiPrivateGetIncome.return_value = list(rows)
        add("REALIZED_PNL", 35)
        a["positions"] = ex.fapiPrivateV3GetPositionRisk.return_value = []
        ex.fapiPrivateGetOpenAlgoOrders.return_value = ft.status.return_value = []
    wallet = 149.99 if mode in (2, 4) else 150
    quote(185, 185 if closed else wallet)
    if mode == 11:
        held.update(positionAmt="0.5", markPrice="170")
        ex.fapiPrivateGetOpenAlgoOrders.return_value[0]["quantity"] = "0.5"
        ft.status.return_value[0]["amount"] = 0.5
    assert beats(*fixture) == "hold"
    if mode == 9:
        assert beats(*fixture, n=2) == "hold"
        ex.fapiPrivateGetIncome.return_value = rows
    seen = unlock.snapshot(root / ".line")[1]["nav"]
    assert seen["sure"]
    if mode == 4:
        rows[-1]["tranId"] += 1
    if mode == 10: quote(185, 151)
    if mode == 11: add("REALIZED_PNL", 2)
    if 16 <= mode < 20:
        original_rows = [dict(row) for row in rows]
        if mode == 16: rows[0]["time"] += 1
        if mode == 17: rows[0]["income"], rows[1]["income"] = "20", "30"
        if mode == 18: rows[1]["tranId"] = 3
        if mode == 19: rows[1]["tranId"] = 1
        now[0] += 6
        assert "锁还在" in click(*fixture, copy) and not ft.start.called and (root / "continuity").exists()
        assert j.read_bytes() == original[0]
        rows[:] = original_rows
    if mode == 20: quote(165, 150)
    now[0] += 6
    reply = click(*fixture, copy)
    if mode == 20:
        if "转为全停" not in reply or ft.start.called or beats(*fixture) != "halt" or not ft.forceexit.called:
            pytest.fail("接账回读不符", pytrace=False)
        return
    if mode in (4, 10, 11):
        assert "锁还在" in reply and "明山" in reply and (root / "continuity").exists() and not ft.start.called
        assert j.read_bytes() == original[0]
        if mode == 4: rows[-1]["tranId"] -= 1
        elif mode == 10: quote(185, 150)
        else: rows.pop()
        now[0] += 6
        reply = click(*fixture, copy)
    nav = unlock.snapshot(j)[1]["nav"]
    # 晚到时实记折价 1.30 高于首次变动前的 1.25，副本按 1.35 续算。
    expected = str(100 + F(50, 1) / F("1.35")) if mode in (1, 8) else seen["shares"]
    if ("断档已解除" not in reply or not ft.start.called or (root / "halt").exists()
            or nav["peak"] != "3/2" or nav["shares"] != expected or nav["locked"] or nav["sure"] != (mode not in transfer)):
        pytest.fail("接账回读不符", pytrace=False)
    if closed: add("REALIZED_PNL", -25)
    quote(160, 160 if closed else wallet)
    if mode == 11: held["markPrice"] = "120"
    if beats(*fixture) != "halt" or not (root / "halt").exists() or ft.forceexit.called == closed:
        pytest.fail("守护回读不符", pytrace=False)


@pytest.mark.parametrize("count,late,coin", [(100, 3, False), (200, 0, False), (200, 3, False),
                                             (100, 0, True), (200, 3, True), (200, 0, None)])
def test_copy_pages(fixture, count, late, coin):
    root, ex, ft, now = fixture
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    ft.start.return_value = {"status": "starting"}
    j, tip = root / "journal.ndjson", root / ".tip"
    held, stop = test_halt.guard_position(ex, ft)
    a = ex.fapiPrivateV2GetAccount.return_value
    def quote(equity, wallet):
        held["markPrice"] = str(100 + (equity-wallet)/F(held["positionAmt"]))
        a.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity), totalUnrealizedProfit=str(equity-wallet))
    def row(kind, amount, number, asset="USDT"):
        return dict(incomeType=kind, income=amount, tranId=number, asset=asset, symbol=held["symbol"], time=now[0]*1000+1000)
    rows = [row("FUNDING_FEE", str(1/count), i) for i in range(1, count+1)]
    ex.fapiPrivateGetIncome.return_value = rows
    quote(100, 101)
    assert beats(*fixture) == "ready" and len(unlock.snapshot(j)[1]["nav"]["paid"]) == count
    original = j.read_bytes(), tip.read_bytes()
    prior = row("TRANSFER", "3", 2, "BNB")
    quote(150, 101)
    assert beats(*fixture) == "ready"
    copy = j.read_text()
    j.write_bytes(original[0])
    tip.write_bytes(original[1])
    with Guard(root, ex, ft) as guard: guard.event("continuity", "模拟")
    quote(125, 101)
    assert beats(*fixture) == "hold"
    rows.append(row("TRANSFER", "50", 1))
    if coin: rows.append(prior)
    if coin is None: rows[-1]["time"] = prior["time"]
    quote(175, 151)
    assert beats(*fixture) == "hold"
    held["positionAmt"] = stop["quantity"] = "0.5"
    ft.status.return_value[0]["amount"] = 0.5
    settled = row("REALIZED_PNL", "14", 301)
    quote(185, 165)
    if late: assert beats(*fixture, n=late) == "hold"
    rows.append(settled)
    assert beats(*fixture) == "hold"
    seen = unlock.snapshot(root / ".line")[1]["nav"]
    assert seen["sure"] and ("REALIZED_PNL301" in seen["paid"]) != bool(late)
    if coin is None or not late:
        if coin is not None: settled["tranId"] += 1
        now[0] += 6
        assert "锁还在" in click(*fixture, copy) and not ft.start.called and j.read_bytes() == original[0]
        if coin is None: return
        settled["tranId"] -= 1
    now[0] += 6
    reply = click(*fixture, copy)
    nav = unlock.snapshot(j)[1]["nav"]
    if ("断档已解除" not in reply or nav["peak"] != "3/2" or nav["shares"] != "140"
            or len(nav["paid"]) != min(200, count+1) or "REALIZED_PNL301" not in nav["paid"]):
        pytest.fail("接账回读不符", pytrace=False)
    quote(160, 165)
    assert beats(*fixture) == "halt" and ft.forceexit.called and (root / "halt").exists()


@pytest.mark.parametrize("lag,extra", [(0, -6000), (0, -10), (0, 0), (0, 1), (2, 1), (3, 2)])
def test_copy_receipt_windows(fixture, lag, extra):
    from test_guard_history import setup_bot
    root, ex, ft, now = fixture
    setup_bot(root, ft)
    j, tip = root / "journal.ndjson", root / ".tip"
    held, stop = test_halt.guard_position(ex, ft)
    wallet, rows = F(100), []
    def quote(e):
        held["markPrice"] = str(float(100+(e-wallet)/F(held["positionAmt"])))
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance=str(float(wallet)), totalMarginBalance=str(e),
                                                       totalUnrealizedProfit=str(float(e-wallet)))
    def add(kind, i, amount, t):
        nonlocal wallet
        rows.append(dict(asset="USDT", symbol="ETHUSDT", tranId=i, incomeType=kind, income=str(amount), time=t))
        wallet += F(amount)
    ex.fapiPrivateGetIncome.side_effect = lambda q: [x for x in rows if q["startTime"] <= x["time"] <= q["endTime"]]
    quote(100)
    assert beats(*fixture) == "ready"
    original = j.read_bytes(), tip.read_bytes()
    quote(150)
    end = (now[0]+6)*1000
    ex.fapiPublicGetTime.side_effect = [{"serverTime": end-40}, {"serverTime": end}]
    assert beats(*fixture) == "ready"
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0]*1000}
    copy = j.read_text()
    j.write_bytes(original[0])
    tip.write_bytes(original[1])
    with Guard(root, ex, ft) as g: g.event("continuity", "模拟")
    add("TRANSFER", 1, 50, end+extra)
    quote(175)
    assert beats(*fixture) == "hold"
    if lag:
        for i in range(198+extra): add("FUNDING_FEE", i, "0.001", now[0]*1000+1000+i)
        quote(175)
        assert beats(*fixture) == "hold"
        held["positionAmt"] = stop["quantity"] = "0.9"
        ft.status.return_value[0]["amount"] = 0.9
        add("REALIZED_PNL", 310, "2.5", now[0]*1000+1000)
        add("COMMISSION", 310, "-0.005", now[0]*1000+1000)
        delayed, rows = rows[-2:], rows[:-2]
        quote(175)
        assert beats(*fixture, n=lag) == "hold"
        rows.extend(delayed)
        assert beats(*fixture) == "hold"
        rows[1]["tranId"] += 1000
        now[0] += 6
        assert "锁还在" in click(*fixture, copy) and not ft.start.called
        rows[1]["tranId"] -= 1000
    now[0] += 6
    reply = click(*fixture, copy)
    if extra == -6000:
        assert "锁还在" in reply and not ft.start.called and j.read_bytes() == original[0]
        return
    assert "断档已解除" in reply and not (root / "halt").exists()
    quote(159)
    assert beats(*fixture) == "halt" and ft.forceexit.called and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("mode", range(10))
def test_copy_income(fixture, mode, full):
    root, ex, ft, now = fixture
    j, tip = root / "journal.ndjson", root / ".tip"
    (root / "ft.json").write_text('{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}')
    ft.start.return_value = {"status": "starting"}
    held, _ = test_halt.guard_position(ex, ft)
    a = ex.fapiPrivateV2GetAccount.return_value
    rows = []
    def quote(equity, wallet):
        held["markPrice"] = str(100 + equity - wallet)
        a.update(totalMarginBalance=str(equity), totalWalletBalance=str(wallet), totalUnrealizedProfit=str(equity - wallet))
    def post(kind, value, equity, wallet):
        rows.append(dict(asset="USDT", incomeType=kind, symbol=held["symbol"], tranId=len(rows)+1,
                         time=now[0]*1000+1000, income=str(value)))
        quote(equity, wallet)
        assert beats(*fixture) == "hold"
    quote(100, 100)
    assert beats(*fixture) == "ready"
    if full:
        for i in range(2):
            ex.fapiPrivateGetIncome.return_value = [
                dict(asset="USDT", incomeType="COMMISSION", symbol=held["symbol"], tranId=i*100+k,
                     time=now[0]*1000+1000, income="-0.01" if i else "0.01") for k in range(100)]
            quote(100, 100 if i else 101)
            assert beats(*fixture) == "ready"
        ex.fapiPrivateGetIncome.return_value = []
        assert len(unlock.snapshot(j)[1]["nav"]["paid"]) == 200
    original = j.read_bytes(), tip.read_bytes()
    quote(150, 100)
    assert beats(*fixture) == "ready"
    copy = j.read_text()
    j.write_bytes(original[0])
    tip.write_bytes(original[1])
    with Guard(root, ex, ft) as guard: guard.event("continuity", "模拟")
    quote(125, 100)
    assert beats(*fixture) == "hold"
    income = ex.fapiPrivateGetIncome
    income.return_value = rows
    post("TRANSFER", 50, 175, 150)
    post("FUNDING_FEE", -1, 179, 149)
    post("FUNDING_FEE", 1, 180, 150)
    if mode == 1: rows.reverse()
    if mode in (3, 9): rows[-1]["tranId"] += 1
    if mode == 4: rows[-1]["income"] = "2"
    if mode == 5: rows[-1]["symbol"] = "BTCUSDT"
    if mode == 6: rows.append(dict(rows[-1]))
    if mode == 7: rows[-1]["time"] = 1
    if mode == 8: rows.pop()
    if mode in (2, 9): quote(160, 150)
    expected = unlock.snapshot(root / ".line")[1]["nav"]["paid"]
    assert len(expected) == (200 if full else 2) and set(expected[-2:]) == {"FUNDING_FEE2", "FUNDING_FEE3"}
    income.reset_mock()
    now[0] += 6
    reply = click(*fixture, copy)
    assert income.call_count == 1
    assert (root / "halt").exists() == (mode in (2, 9))
    if mode >= 3:
        assert "锁还在" in reply and (root / "continuity").exists() and not ft.start.called
        assert j.read_bytes() == original[0]
        return
    nav = unlock.snapshot(j)[1]["nav"]
    # 低于原报价时沿用副本原判线。交收净额为零，不改变该口径的份额。
    assert F(nav["value"]) * F(nav["shares"]) == (160 if mode == 2 else 180)
    if ("断档已解除" not in reply or nav["peak"] != "3/2" or nav["shares"] != ("1600/11" if mode == 2 else "140")
            or nav["paid"] != expected or ft.start.called != (mode != 2)):
        pytest.fail("回读不符", pytrace=False)
    quote(160, 150)
    assert beats(*fixture) == "halt" and ft.forceexit.called
