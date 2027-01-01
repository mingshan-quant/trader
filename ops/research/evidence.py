"""开考与台账共用的凭据格式。内容是否属实另审。"""
import re


# 合同义务优先，没有义务的在「谁付钱」里标明「推断」，也能考。
# 「独立日数」只数去重的事件日，不满 40 由跑满.py 拦。识别率另按预热后有数的日历天算，两个数不能互换。
FIELDS = ("谁付钱", "为何还付", "原始凭据", "当时可见", "独立日数", "按量成交")


def missing(row):
    def text(field):
        value = row.get(field)
        return value.strip() if isinstance(value, str) else ""

    # 旧台账只写「必须成交方」，有义务就说明了为何还付。照认，不追填。跑满.py 只取上面的新字段，旧写法不能开新考。
    old = "" if {"谁付钱", "为何还付"} & row.keys() else text("必须成交方")
    days = row.get("独立日数")
    checks = (text("谁付钱") or old, text("为何还付") or old,
              re.fullmatch(r"https?://[\w.-]+\.[\w-]+(?:[/?#]\S*)?", text("原始凭据")),
              text("当时可见"), type(days) is int and days > 0, re.search(r"[1-9]", text("按量成交")))
    return tuple(field for field, ok in zip(FIELDS, checks, strict=True) if not ok)
