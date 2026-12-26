"""原生缺口：GitHub App 的令牌要拿私钥现换，gh 命令行不会换，也不会按来源和 CI 挑待审。军师 App 只有这一个本机入口，不合并。
钥匙只在内存里换十分钟内的短时令牌，用完即撤，不打印、不落盘。身份读本机状态目录的 identities.json 和 private/junshi.pem，这里不写任何钥匙。
  app.py                               列待审，给 host.json 的「待审」。先给合并队列里审过的补发结论
  app.py PR号 头提交 success|failure    理由走标准输入，给 host.json 的「junshi-shencha」。退出 75 是 ci 还没出结果，过会儿再发
  app.py perm | get 路径                只读
  app.py issue 标题 | pr 分支 标题 [底] | comment 号   正文走标准输入
  app.py 草稿 号 | 转正 号
用 python -IB 起部署好的 host 里的这一份。代码只从它自己那棵树导入，不从当前目录导入，防 PR 里没审的代码拿着身份跑。"""
import http.client, json, os, ssl, stat, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ops.board import STATE, add
from ops.dispatch import pending

REPO, SLUG = "mingshan-quant/trader", "lianghua-junshi"


def ask(auth, route, method="GET", data=None, ok=(200,)):
    # 读不到、超时、状态码不对都抛错，不拿空的顶，也不自己重发。
    conn = http.client.HTTPSConnection("api.github.com", timeout=20, context=ssl.create_default_context())
    try:
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        conn.request(method, route, body, {"User-Agent": SLUG, "Accept": "application/vnd.github+json", "Authorization": "Bearer " + auth,
                                           "X-GitHub-Api-Version": "2022-11-28", **({"Content-Type": "application/json"} if body else {})})
        res = conn.getresponse()
        raw = res.read()
        if res.status not in ok:
            try: why = json.loads(raw).get("message", "")
            except ValueError: why = ""
            raise RuntimeError(f"GitHub {method} {route.split('?')[0]} {res.status} {why[:200]}")
        return json.loads(raw) if raw else None
    finally: conn.close()


class App:
    def __enter__(self):
        import jwt  # 只有换令牌用得着，CI 的主机上没有
        ids, pem = json.loads((STATE / "identities.json").read_text())["junshi"], STATE / "private/junshi.pem"
        found = pem.lstat()
        if not stat.S_ISREG(found.st_mode) or stat.S_IMODE(found.st_mode) != 0o600 or found.st_uid != os.getuid(): raise RuntimeError("钥匙文件权限不对")
        now = int(time.time())
        auth = jwt.encode({"iat": now - 60, "exp": now + 420, "iss": str(ids["app"])}, pem.read_bytes(), algorithm="RS256")
        got = ask(auth, f"/app/installations/{ids['installation']}/access_tokens", "POST", {"repositories": [REPO.split("/")[1]]}, (201,))
        self.token, self.perm = got["token"], got["permissions"]
        return self

    def __exit__(self, *_):
        try: ask(self.token, "/installation/token", "DELETE", ok=(204,))
        except Exception: pass  # 撤不掉也会自己过期，不能盖掉前面的结果

    def call(self, route, method="GET", data=None, ok=(200,)):
        return ask(self.token, f"/repos/{REPO}/{route}", method, data, ok)


def main(*args):
    def post(route, **data):
        made = app.call(route, "POST", {**data, "body": said}, (201,))
        print(made.get("number", made["id"]), made["html_url"], made["user"]["login"])
    # 先读正文再换令牌，等正文时手里没有令牌。
    said = sys.stdin.read() if args and args[0] not in ("perm", "get", "草稿", "转正") else ""
    with App() as app:
        match args:
            case ():
                try: pending.vouch(app.call)  # 一分钟来一次，顺手给合并队列补发
                except Exception as exc:  # 不拖累待审名单。一天在看板上说一次，不然排着的一直合不了，没人知道
                    print("合并队列没补发成", type(exc).__name__, exc, file=sys.stderr)
                    add("异常", f"合并队列没补发成 {type(exc).__name__}", time.strftime("vouch-%F"), root=json.loads((STATE / "host.json").read_text())["root"], wake=STATE / "wake")
                pending.serve(app.call)
            case ("perm",): print(json.dumps(app.perm))
            case ("get", route): print(json.dumps(app.call(route), ensure_ascii=False))
            case ("issue", title): post("issues", title=title)
            case ("pr", head, title, *base): post("pulls", title=title, head=head, base=(base or ["main"])[0])
            case ("comment", number): post(f"issues/{int(number)}/comments")
            case ("草稿" | "转正" as way, number):
                verb = {"草稿": "convertPullRequestToDraft", "转正": "markPullRequestReadyForReview"}[way]
                done = ask(app.token, "/graphql", "POST", {"query": f"mutation($i:ID!){{{verb}(input:{{pullRequestId:$i}}){{pullRequest{{number isDraft}}}}}}",
                                                           "variables": {"i": app.call(f"pulls/{int(number)}")["node_id"]}})
                print(done.get("data") or done.get("errors"))
            case (number, head, light):
                try: pending.send(app.call, number, head, light, said)
                except pending.Early: sys.exit(os.EX_TEMPFAIL)
            case _: sys.exit(__doc__)


if __name__ == "__main__": main(*sys.argv[1:])
