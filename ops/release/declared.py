"""只解释外部已核准 main 的公开清单。没有启停、解除冻结或放开增险的入口。"""
from dataclasses import fields
import json

from . import Hold, Manifest, Rehearsal


class Disabled(Hold):
    """明确未上线，不代表已经验证远端进程状态。"""


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("清单字段重复")
        result[name] = value
    return result


def decode(raw: bytes) -> Manifest | None:
    if type(raw) is not bytes or not 0 < len(raw) <= 8192:
        raise ValueError("需要清单原始字节")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(data, dict) or set(data) != {"schema", "enabled", "release"}
            or type(data["schema"]) is not int or data["schema"] != 1
            or type(data["enabled"]) is not bool):
        raise ValueError("清单格式未核准")
    target = data["release"]
    if not data["enabled"]:
        if target is not None:
            raise ValueError("未上线时不填虚构的版本")
        return None
    if (not isinstance(target, dict) or set(target) != {f.name for f in fields(Manifest)}
            or any(type(value) is not str for name, value in target.items()
                   if name != "model" or value is not None)):
        raise ValueError("缺少版本或镜像、配置和审查证据")
    return Manifest(**target)


def audit_main(raw: bytes, rehearsal: Rehearsal | None = None):
    """仅连接原有隔离审计。核准来源及发布资格仍由外部负责。"""
    version = decode(raw)
    if version is None:
        raise Disabled("清单明确未上线，未执行启停")
    if (type(rehearsal) is not Rehearsal
            or getattr(rehearsal.runtime, "isolated_simulation", None) is not True):
        raise Hold("缺少受控的隔离审计入口")
    return rehearsal.audit(version)
