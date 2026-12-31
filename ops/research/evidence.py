"""开考与台账共用的五项凭据格式。内容是否属实另审。"""
import re


FIELDS = ("必须成交方", "原始凭据", "当时可见", "独立日数", "按量成交")


def missing(row):
    def text(field):
        value = row.get(field)
        return value.strip() if isinstance(value, str) else ""

    days = row.get("独立日数")
    checks = (text("必须成交方"), re.fullmatch(r"https?://[\w.-]+\.[\w-]+(?:[/?#]\S*)?", text("原始凭据")),
              text("当时可见"), type(days) is int and days > 0, re.search(r"[1-9]", text("按量成交")))
    return tuple(field for field, ok in zip(FIELDS, checks, strict=True) if not ok)
