"""#497 同一出口的低优先级请求共用额度。守护、保护、退出不经过此模块。
计数只来自同一出口原回执，订单上界单列。上限读交易所规则，自有请求逐次计票，另给保护和退出留余量。
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4


READS = {"exchangeInfo", "premiumIndex", "fundingInfo", "klines", "markPriceKlines",
         "apiTradingStatus", "rateLimit/order", "algoOrder", "userTrades"}
COUNT = re.compile(r"x-mbx-(used-weight|order-count)-([1-9][0-9]*)([smhd])")


def need(ok):
    if not ok:
        raise ValueError("出口余量未核清")


def span(key):
    match = COUNT.fullmatch(key)
    need(match)
    return int(match[2]) * {"s":1000, "m":60000, "h":3600000, "d":86400000}[match[3]]


def period(t, key):
    return t // span(key)


def receipt_time(headers, now):
    try:
        date = parsedate_to_datetime(headers["date"])
        stamp = int(date.timestamp()*1000)
        need(date.utcoffset() is not None and 0 <= now-stamp <= 12000)
        return stamp
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def counts(headers, now):
    stamp = receipt_time(headers,now)
    if stamp is None:
        return {}
    return {k:[stamp, int(v)] for k,v in headers.items() if COUNT.fullmatch(k) and v.isdecimal()
            and period(now,k) == period(stamp,k)}


def receive(s, status, headers, now):
    """拒绝按原服务留存。未知截止时刻不补一个自定等待秒数。"""
    h = {k.lower():str(v) for k,v in (headers or {}).items()}
    if status in (401,403,418,429,451) or "retry-after" in h:
        try:
            value = h.get("retry-after", "")
            end = now+1000*int(value) if value.isdecimal() else int(parsedate_to_datetime(value).timestamp()*1000)
            need(end > now)
        except (ValueError, TypeError, OverflowError):
            end = -1
        s["after"] = -1 if status in (401,403,451) or -1 in (end,s["after"]) else max(end, s["after"])
        return {}
    meters = counts(h,now) if status == 200 else {}
    for key,(t,n) in meters.items():
        old,m = s["seen"].get(key,(t,0))
        if period(old,key) == period(t,key):
            t,n = max(t,old),max(n,m)
        s["seen"][key] = [t,n]
    return meters


class Budget:
    def __init__(self, root, clock, plan, cost, *, writers=None, require_writers=False):
        self.writers = writers
        self.require_writers = require_writers
        self.path = Path(root)/".budget.sqlite"
        self.clock, self.plan, self.cost = clock, plan, cost

    def time(self):
        t = self.clock()
        need(t.utcoffset() is not None)
        return int(t.timestamp()*1000)

    @contextmanager
    def state(self, service, *, finishing=False):
        need(service in ("fapi","archive"))
        with closing(sqlite3.connect(self.path, timeout=5 if finishing else 0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS budget (service TEXT PRIMARY KEY, data TEXT)")
            row = db.execute("SELECT data FROM budget WHERE service=?", (service,)).fetchone()
            s = json.loads(row[0]) if row else dict(after=0, seen={}, pending={}, debit={})
            if not row:
                self.latch(service).touch(mode=0o600,exist_ok=True)
            yield s
            data = json.dumps(s)
            if not row or row[0] != data:
                db.execute("INSERT OR REPLACE INTO budget VALUES (?,?)", (service,data))

    def latch(self, service):
        need(service in ("fapi","archive"))
        return self.path.with_name(".budget-"+service+".ready")

    def ready(self, service, s, now):
        need(self.latch(service).is_file() and 0<=s["after"]<=now)
        for file in self.path.parent.glob(".budget-"+service+".until.*"):
            due = int(file.suffix[1:])
            need(0<=due<=now)
            file.unlink(missing_ok=True)

    def refusal(self, service, status, headers):
        # 收到拒绝先独立记期限。即使 SQLite 长锁也不能从另一进程继续请求。
        latch = self.latch(service)
        note = dict(after=0, seen={})
        receive(note,status,headers,self.time())
        if note["after"]:
            try:
                latch.with_suffix(".until."+str(note["after"])).touch(mode=0o600,exist_ok=True)
            except OSError:
                # 磁盘满时利用此前预留的文件，恢复后仍要核清拒绝原件。
                latch.unlink(missing_ok=True)
                raise

    def observe(self, service, status, headers):
        self.refusal(service,status,headers)
        with self.state(service) as s:
            return bool(receive(s,status,headers,self.time()))

    def writers_now(self):
        try:
            writers = self.writers
            if writers is None:
                from user_data.deepbid_sent import writers
            states = writers(self.path.parent)
            need(set(states)=={"guard","freqtrade"})
            for row in states.values():
                need(isinstance(row["epoch"],str) and row["epoch"])
                need(all(type(row[k]) is int and row[k]>=0 for k in ("issued","confirmed","seq")))
                need(row["confirmed"]<=row["issued"])
            return states
        except Exception:
            # 只停增险。账户核成交和普通读请求不靠写单证据。
            return None

    @staticmethod
    def continuous(old, new, *, restart=False):
        for owner,a in old.items():
            b = new[owner]
            if ((a["epoch"]!=b["epoch"] and not restart) or any(b[k]<a[k] for k in ("issued","confirmed","seq"))
                    or (a["seq"]==b["seq"] and (a["issued"],a["confirmed"])!=(b["issued"],b["confirmed"]))):
                return False
        return True

    def anchor(self, s, ticket, sent, got):
        before = s.get("before",{}).pop(ticket,None)
        if not before:
            return
        rows, longest = before
        stamp = next((t for k,(t,_) in got.items() if k.startswith("x-mbx-used-weight-")),None)
        if stamp is None or stamp//1000<sent//1000:
            return
        anchors = s.setdefault("anchors",[])
        if anchors and (stamp+999<anchors[-1][0] or not self.continuous(anchors[-1][1],rows)):
            anchors.clear()
        # 写者先读、服务器后回。Date 只到秒，取这一秒的末尾，不能提前开窗。
        if anchors and anchors[-1][0]==stamp+999:
            anchors.pop()
        anchors.append([stamp+999,rows])
        while len(anchors)>1 and stamp-anchors[1][0]>=longest:
            anchors.pop(0)

    def proof(self, service="fapi"):
        """真实头原样交付。订单窗口无头时，另给两位唯一写者能证明的上界。"""
        with self.state(service) as s:
            now = self.time()
            need(service=="fapi")
            self.ready(service,s,now)
            plan = self.plan(service)
            orders = [k for k in plan["limits"] if k.startswith("x-mbx-order-count-")]
            missing = [k for k in orders if k not in s["seen"] or
                       not (0<=now-s["seen"][k][0]<=12000 and period(now,k)==period(s["seen"][k][0],k))]
            bounds = {}
            current = self.writers_now()
            if missing:
                anchors = s.get("anchors")
                need(anchors and current and not s.get("lost") and self.continuous(anchors[-1][1],current))
                need(self.continuous(s["last"],current))
                s["last"] = current
                stamp, (start,old) = anchors[-1][0]-999, anchors[0]
                need(stamp-start>=max(map(span,orders)))
                # 超时、未收到回音和跨窗时仍在飞的单，只在发出方计，不能扣掉。
                cap = sum(current[o]["issued"]-old[o]["confirmed"] for o in old)
                need(all(s["seen"][k][1]<=cap for k in orders if k not in missing))
                bounds = {k:[stamp,start,cap] for k in missing}
            elif self.require_writers or current or "last" in s:
                # 正式取证从首拍就要两位写者。已见过的累计数也不能因重启或失证消失。
                need(current and self.continuous(s.get("last",{}),current,restart=True))
                s["last"] = current
            # 实际计数只覆盖已入窗的订单。缺头时的上界已经包含所有未定单。
            unseen = sum(r["issued"]-r["confirmed"] for r in (current or {}).values())
            try:
                counters,required = self.room(s,now,plan,bounds=bounds,unseen=unseen)
                return counters,required,bounds
            except ValueError as exc:
                refused = exc  # 即使超限也要先提交写者累计数，否则重启会忘掉刚看到的未定单。
        raise refused

    def room(self, s, now, plan, cost=None, *, bounds=None, unseen=0):
        now = max(now,self.time())
        limits = plan["limits"]
        need(type(plan["at"]) is int and 0 <= now-plan["at"] <= 12000)
        reserve = plan["reserve"]
        need(set(reserve)==set(limits))
        keys = {k for k in limits if k.startswith("x-mbx-used-weight-")}
        need(keys and all(COUNT.fullmatch(k) for k in limits))
        if cost is None:
            keys = set(limits)
            need(any(k.startswith("x-mbx-order-count-") for k in keys))
        else:
            need(set(cost)==keys)
        counters, required = [], {}
        for k in keys:
            if bounds and k in bounds:
                at,_,used = bounds[k]
            else:
                need(k in s["seen"])
                at,used = s["seen"][k]
                counters.append((at,{k:used}))
            need(0<=now-at<=12000 and period(at,k)==period(now,k)==period(plan["at"],k))
            vals = [reserve[k]]
            if k.startswith("x-mbx-order-count-") and not (bounds and k in bounds):
                vals.append(unseen)
            vals.extend(row[1].get(k,0) for row in s["pending"].values())
            bucket,extra = s["debit"].get(k,(0,0))
            if bucket==period(now,k):
                vals.append(extra)
            if cost is not None:
                vals.append(cost[k])
            need(all(type(v) is int and v>=0 for v in vals) and type(limits[k]) is int
                 and limits[k]>0 and used+sum(vals)<=limits[k])
            required[k] = sum(vals)
        return counters,required

    def snapshot(self, service="fapi"):
        with self.state(service) as s:
            now = self.time()
            need(service=="fapi")
            self.ready(service,s,now)
            return self.room(s,now,self.plan(service))

    def reserve(self, service, endpoint, params):
        """一次只签发一张实际请求的票。归档沿用已有目录和包的节奏，不消耗交易接口计数。"""
        try:
            with self.state(service) as s:
                now = self.time()
                self.ready(service,s,now)
                if service == "archive":
                    need(endpoint=="archive" and not params)
                    cost = {}
                elif endpoint=="exchangeInfo" and self.cost is price:
                    # 首次还没有 rules.json。仅准在同窗低占用时取一次真实规则，不给其他路签票。
                    at,used = s["seen"][WEIGHT]
                    period_id = period(now,WEIGHT)
                    need(0<=now-at<=12000 and period(at,WEIGHT)==period_id and s.get("boot")!=period_id)
                    cost = price(service,endpoint,params)
                    bucket,extra = s["debit"].get(WEIGHT,(0,0))
                    used += extra if bucket==period_id else 0
                    # 首取阈值按三拍普通守护的权重，不能把它当作平台限额。
                    need(used+sum(r[1].get(WEIGHT,0) for r in s["pending"].values())+cost[WEIGHT]<=3*122)
                    s["boot"] = period_id
                else:
                    need(endpoint in READS)
                    plan = self.plan(service)
                    cost = (self.cost(service,endpoint,params) if self.cost else
                            plan["costs"][endpoint][shape(params)])
                    need(isinstance(cost,dict) and cost)
                    self.room(s,now,plan,cost)
                ticket = service+"-"+uuid4().hex
                if service=="fapi" and endpoint=="fundingInfo":
                    # 共享 500 次/5 分钟。本路每六秒一拍，最多用 60 次。没有确认的跨窗保留。
                    stamp = s["seen"][WEIGHT][0]
                    calls = s["funding"] = {t:end for t,end in s.get("funding",{}).items()
                                             if end is None or stamp-end<300000}
                    need(len(calls)<60)
                    calls[ticket] = None
                if service=="fapi" and endpoint=="rateLimit/order":
                    rows = self.writers_now()
                    if rows and not self.continuous(s.get("last",{}),rows,restart=True):
                        # 累计文件回退会抹去无回音，待原件核清前不能再用本地上界。
                        s["lost"] = True
                    if rows and not s.get("lost"):
                        s["last"] = rows
                        longest = max((span(k) for k in plan["limits"] if k.startswith("x-mbx-order-count-")),default=0)
                        s.setdefault("before",{})[ticket] = [rows,longest]
                    else:
                        s["anchors"] = []
                # 超时或跨窗未结票已在余量中预扣，不能再要求新票回执也含它。
                prior = {k:s["seen"][k][1] + sum(n.get(k,0) for t,n,p in s["pending"].values()
                                                  if not p.get("timeout") and period(t,k)==period(now,k))
                         for k in cost}
                s["pending"][ticket] = [now,cost,prior]
                return ticket
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, ArithmeticError):
            return None

    def finish(self, ticket, status, headers):
        service = ticket.split("-",1)[0]
        self.refusal(service,status,headers)
        with self.state(service, finishing=True) as s:
            now = self.time()
            sent,cost,prior = s["pending"][ticket]
            got = receive(s,status,headers,now)
            self.anchor(s,ticket,sent,got)
            if status is None and any(cost.values()):
                prior["timeout"] = True
                return  # 没有回音，和发送后进程中断一样保留原票，不能随本窗过期。
            del s["pending"][ticket]
            if ticket in s.get("funding",{}):
                if WEIGHT in got and got[WEIGHT][0]//1000>=sent//1000:
                    s["funding"][ticket] = got[WEIGHT][0]+999
                elif status==200 and cost=={WEIGHT:0} and now>=sent:
                    # fundingInfo 权重为零，成功时可没有计量头。只记这一票的结束，不补权重。
                    h = {k.lower():str(v) for k,v in (headers or {}).items()}
                    if "retry-after" not in h and not any(k.startswith(("x-mbx-used-weight","x-mbx-order-count")) for k in h):
                        stamp = receipt_time(h,now)
                        if stamp is not None and stamp+999>=sent:
                            s["funding"][ticket] = max(now,stamp+999)
            for k,n in cost.items():
                if k in got and got[k][0]//1000 >= sent//1000:
                    # 同一秒旧回执不能释放尚未反映的用量。换窗只看新窗。
                    base = prior[k] if period(sent,k)==period(now,k) else 0
                    n = min(n,max(0,base+n-got[k][1]))
                if n:
                    # 有回音但缺该计数，在本窗保留完整占用。
                    bucket,old = s["debit"].get(k,(0,0))
                    cur = period(now,k)
                    s["debit"][k] = (cur,n+(old if cur==bucket else 0))


def shape(params):
    """只按参数名和请求条数选择已核上界，不保存单号等请求内容。"""
    return ",".join(sorted(params)) + "/" + str(params.get("limit",""))


def limits(rows):
    """仅提取 exchangeInfo.rateLimits 的上限。真实已用量始终从计数回执读。"""
    result = {}
    for r in rows:
        kind = {"REQUEST_WEIGHT":"used-weight", "ORDERS":"order-count"}[r["rateLimitType"]]
        size = r["intervalNum"]
        unit = {"SECOND":"s","MINUTE":"m","HOUR":"h","DAY":"d"}[r["interval"]]
        key = f"x-mbx-{kind}-{size}{unit}"
        need(type(size) is int and size>0 and key not in result)
        result[key] = r["limit"]
    return result


WEIGHT = "x-mbx-used-weight-1m"


def price(service,endpoint,params):
    """按当前取数代码的实际形态和币安 USDⓈ-M 公开权重。未知组合不放行。"""
    need(service=="fapi")
    if endpoint in ("klines","markPriceKlines"):
        n = params["limit"]
        need(type(n) is int and 1<=n<=499 and (
            set(params)=={"symbol","interval","startTime","endTime","limit"} and params["interval"]=="1m"
            or endpoint=="klines" and n==1 and params["interval"]=="1h"
            and set(params)=={"symbol","interval","startTime","limit"}))
        return {WEIGHT:1 if n<100 else 2}
    if endpoint=="algoOrder":
        need(set(params)=={"algoId"})
        return {WEIGHT:1}
    if endpoint=="userTrades":
        need(set(params)=={"symbol","startTime","endTime","limit"} and params["limit"]==1000)
        return {WEIGHT:5}
    need(not params)
    return {WEIGHT:{"exchangeInfo":1,"premiumIndex":10,"fundingInfo":0,
                    "apiTradingStatus":10,"rateLimit/order":1}[endpoint]}


def production_budget(root, clock, *, require_writers=False):
    path = Path(root)/"rules.json"

    @lru_cache(maxsize=1)
    def read(inode, modified):
        stamp,info = json.loads(path.read_bytes())
        at = datetime.fromisoformat(stamp)
        caps = limits(info["rateLimits"])
        need(at.utcoffset() is not None and info["symbols"] and WEIGHT in caps
             and all(type(v) is int and v>0 for v in caps.values()))
        return at,caps

    def plan(service):
        st = path.stat()
        at,caps = read(st.st_ino,st.st_mtime_ns)
        now = clock().astimezone(timezone.utc)
        need(now.replace(hour=0,minute=0,second=0,microsecond=0)<=at<=now)
        stamp = int(now.timestamp()*1000)
        # 权重窗开始保留四分之三，随时间递减，底线四分之一。订单次数始终留半窗。
        left = 60000-stamp%60000
        margin = {k:(n+1)//2 for k,n in caps.items()}
        margin[WEIGHT] = (caps[WEIGHT]*max(60000,3*left)+239999)//240000
        return dict(at=stamp,limits=caps,reserve=margin)
    return Budget(root, clock, plan, price, require_writers=require_writers)
