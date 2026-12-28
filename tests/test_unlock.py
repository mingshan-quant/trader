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

@pytest.mark.parametrize("at", [0, 60, 174])
def test_click_keeps_take_over(fixture, tmp_path_factory, monkeypatch, at):
    # 全停、有仓、Freqtrade 不应答，明山点一次解除。守护仍要在失联满 3 分钟时自己平仓。
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    guard = Guard(root, ex, ft).__enter__()
    assert guard.step() == "ready"
    ft.stopbuy.side_effect = ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    start = now[0] = now[0] + 6
    for now[0] in range(start, start + 181, 6):
        ex.fapiPrivatePostOrder.assert_not_called()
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

def test_lost_halt_after_failed_journal_write(fixture):
    # 到线那拍只写成了全停和事件。两份账都没锁，标记丢失、权益回升后，不能只认断档就开工。
    root, ex, ft, now = fixture
    mark, account = root / "halt", ex.fapiPrivateV2GetAccount.return_value
    ft.stopbuy.side_effect = lambda: ft.show_config.return_value.update(state="paused")
    with Guard(root, ex, ft) as g:
        account.update(totalMarginBalance="125")
        assert g.step() == "ready"
        copy, failed = g.journal.read_text(), False
        def full(path, data):
            nonlocal failed
            if path == g.journal and not failed:
                failed = True
                raise OSError("满了")
            unlock.put(path, data)
        now[0] += 6
        account.update(totalMarginBalance="100")
        with patch("ops.risk.halt.put", full):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        assert failed and g.journal.read_text() == copy and not json.loads(copy)["state"]["nav"]["locked"]
        assert (root / "events" / (json.loads(mark.read_bytes())["id"] + ".json")).read_bytes() == mark.read_bytes()
        mark.rename(root / "丢失")
        now[0] += 6
        account.update(totalMarginBalance="110")
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
    if not mark.exists() and (root / "continuity").exists():
        click(*fixture, copy)  # 只确认断档，绝不确认全停
    assert not ft.start.called and mark.exists() and beats(*fixture) == "flat"
    assert json.loads(g.journal.read_text())["state"]["nav"]["peak"] == "5/4" and not (root / ".writer").read_bytes()

@pytest.mark.parametrize("after,halted", [("115", False), ("100", True)])
def test_gap_confirmation_preserves_peak(fixture, after, halted):
    root, ex, ft, now = fixture
    ft.start.return_value = {"status": "starting"}
    account = ex.fapiPrivateV2GetAccount.return_value
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    assert beats(*fixture) == "ready"
    remote = (root / "journal.ndjson").read_text()
    (root / "continuity").write_bytes(b"gap")
    account["totalMarginBalance"] = "125"
    assert beats(*fixture) == "hold"
    assert (root / "journal.ndjson").read_text() == remote
    account["totalMarginBalance"] = after
    now[0] += 6
    assert "断档已解除" in click(*fixture, remote)
    nav = json.loads((root / "journal.ndjson").read_text())["state"]["nav"]
    assert (nav["peak"], nav["locked"], (root / "halt").exists()) == ("5/4", halted, halted)
    assert not (root / ".writer").read_bytes()

@pytest.mark.parametrize("high,mark,flow", [(150, 150, 200), (110, 92, -46), (115, 115, 1000)])
@pytest.mark.parametrize("lag", [False, True])
def test_gap_confirmation_with_transfer(fixture, high, mark, flow, lag):
    root, ex, ft, now = fixture
    ft.start.return_value = {"status": "starting"}
    account = ex.fapiPrivateV2GetAccount.return_value
    (root / "ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    journal = root / "journal.ndjson"
    early = journal.read_text()
    assert beats(*fixture) == "ready"
    remote = journal.read_text()
    (root / "continuity").write_bytes(b"gap")
    for price in (high, mark):
        account["totalMarginBalance"] = str(price)
        assert beats(*fixture) == "hold"
    account.update(totalMarginBalance=str(mark + flow), totalWalletBalance=str(100 + flow))
    ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=1, time=now[0]*1000+1, income=str(flow))]
    assert beats(*fixture) == "hold"
    saved = json.loads((root / ".line").read_text())["state"]["nav"]
    assert journal.read_text() == remote and not (root / "halt").exists()
    now[0] += 6
    assert "断档已解除" in click(*fixture, early if lag else remote)
    row = json.loads(journal.read_text())
    assert row["prev"] == json.loads(remote)["digest"]
    assert row["state"]["sequence"] == json.loads(remote)["state"]["sequence"] + 1
    nav = row["state"]["nav"]
    assert not nav["locked"] and not (root / "halt").exists()
    assert all(nav[k] == saved[k] for k in ("value", "peak", "shares", "ledger", "born"))
    assert len(nav["ledger"]) == 1 and nav["sure"]

def test_unlock_after_withdrawal(fixture):
    root, ex, ft, now = fixture
    bot = ft.show_config.return_value
    ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status":"starting"}
    account = ex.fapiPrivateV2GetAccount.return_value
    (root / "ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    journal = root / "journal.ndjson"
    assert beats(*fixture) == "ready"
    account.update(totalMarginBalance="80")
    assert beats(*fixture) in ("halt", "flat")
    saved = journal.read_text()
    now[0] += 6
    account.update(totalWalletBalance="70", totalMarginBalance="50")
    assert "全停已解除" in click(*fixture, saved)
    ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=9, time=now[0]*1000-1, income="-30")]
    assert beats(*fixture) == "ready"
    nav = json.loads(journal.read_text())["state"]["nav"]
    assert nav["value"] == nav["peak"] == "4/5"
    account.update(totalMarginBalance="40")
    assert beats(*fixture) in ("halt", "flat") and (root / "halt").exists()

@pytest.mark.parametrize("low,locked", [("37.98", True), ("39.99", True), ("45.98", False)])
def test_gap_confirmation_after_wallet_changes(fixture, low, locked):
    # 断档和流水中断重叠，提现后又扣了交收。只在本人确认的模拟入口恢复，未判清之前不许增险。
    root, ex, ft, now = fixture
    ft.start.return_value = {"status": "starting"}
    (root / "ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    journal, account = root / "journal.ndjson", ex.fapiPrivateV2GetAccount.return_value
    assert beats(*fixture) == "ready"
    original, start = journal.read_text(), now[0]
    (root / "continuity").write_bytes(b"gap")
    ex.fapiPrivateGetIncome.side_effect = TimeoutError
    gap_only = sign(root)
    for wallet, equity in [("50", "50"), ("49.98", "49.98"), ("49.98", low)]:
        account.update(totalWalletBalance=wallet, totalMarginBalance=equity)
        state = beats(*fixture)
        assert journal.read_text() == original and not (root / ".writer").read_bytes()
        if equity == "37.98":
            assert state == "halt" and (root / "halt").exists()
            # 旧确认只对应断档，不能用于解除新增的全停。
            assert "口令对不上这把锁，没解除" in click(*fixture, original, token=gap_only)
            assert (root / "halt").exists() and not ft.start.called
            return
        assert state == "hold"
    ex.fapiPrivateGetIncome.side_effect = lambda q: [
        dict(incomeType=k, asset="USDT", tranId=i+1, time=(start+6*i+5)*1000, income=v)
        for i, (k,v) in enumerate([("TRANSFER", "-50"), ("FUNDING_FEE", "-.02")]) if q.get("incomeType") in (None, k)]
    now[0] += 6
    assert "断档已解除" in click(*fixture, original)
    nav = json.loads(journal.read_text())["state"]["nav"]
    assert nav["locked"] == locked == (root / "halt").exists()
    assert nav["sure"] and nav["shares"] == "50" and F(nav["value"]) == F(low) / 50
    assert ft.start.called != locked and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("later", ["late","new","restart","cleared"])
def test_debit_review(fixture, later):
    root, ex, ft, now = fixture
    anchor = now[0]
    def tick(t):
        if t<6: return 100,100,-2
        if t<12: return 98,98,-1
        if later=="new" and t>=24: return 107,107,0
        if later=="cleared" and t>=24: return 80,97,0
        return 97,97,0
    rows = [(5,29,-12,test_halt.PNL), (11,29,-1,test_halt.PNL), (5,29,10)]
    if later=="new": rows = [(23,23,10), (5,29,-2,test_halt.PNL), (11,29,-1,test_halt.PNL)]
    if later=="cleared": rows = []
    at, nav = test_halt.play(fixture, 24, tick, rows)
    assert at is None and nav["value"]=="97/100"
    journal = root / "journal.ndjson"
    if later=="cleared":
        assert "recheck" in nav
        bot = ft.show_config.return_value
        ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status":"starting"}
        (root/"ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
        assert beats(*fixture) in ("halt","flat")
        now[0] += 6
        assert "全停已解除" in click(*fixture, journal.read_text())
    else:
        if later=="restart":
            assert beats(*fixture)=="ready"
        now[0]=anchor+30
        assert beats(*fixture)=="ready"
    final=json.loads(journal.read_bytes())["state"]["nav"]
    assert "recheck" not in final and final["sure"]
    if later=="new": assert F(final["value"])==F(".97")
    if later in ("late","restart"): assert F(final["shares"])==100+10/F(".88")


def test_release_discards_old_peak_review(fixture):
    root, ex, ft, now = fixture
    def tick(t):
        if t < 18: return 100,100,-3
        if t < 48: return 98,98,-2
        if t < 54: return 80,98,-2
        return 80,80,0
    rows = [(17,300,-2,test_halt.PNL), (53,70,-18,test_halt.PNL)]
    assert test_halt.play(fixture, 60, tick, rows)[0] == 48
    now[0] += 66
    bot = ft.show_config.return_value
    ft.stopbuy.side_effect = lambda: bot.update(state="paused")
    ft.start.side_effect = lambda: bot.update(state="running") or {"status":"starting"}
    (root/"ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    journal = root/"journal.ndjson"
    assert "全停已解除" in click(*fixture, journal.read_text())
    assert beats(*fixture) != "halt"
    assert not (root/"halt").exists()
    nav = json.loads(journal.read_bytes())["state"]["nav"]
    assert nav["peak"] == "4/5" and "late_cut" not in nav



@pytest.mark.parametrize("double", [False, True])
def test_confirmation_keeps_local_high(fixture, double):
    root, ex, ft, now = fixture
    journal = root/"journal.ndjson"
    ft.start.return_value = {"status":"starting"}
    (root/"ft.json").write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    def tick(t):
        if t < 18: return 100,100,-3
        if t < 24 or not double: return (130 if t >= 36 else 98),98,-2
        return (130 if t >= 36 else 98),96,-1
    _, nav = test_halt.play(fixture, 30, tick)
    copy = journal.read_text()
    test_halt.play(fixture, 18, lambda t: tick(t+30) if t < 18 else (103,nav["wallet"],-1 if double else -2))
    (root/"continuity").write_text("gap")
    now[0] += 6
    assert "断档已解除" in click(*fixture, copy)
    new = json.loads(journal.read_bytes())["state"]["nav"]
    assert new["peak"] == "13/10" and new["locked"]
