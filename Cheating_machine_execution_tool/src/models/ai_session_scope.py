"""会话范围与显示投影；旧记录默认设备会话。"""
import re

DUT_PREFIX = r"(?:DUT|CH|通道)"
DUT_REFERENCE = rf"{DUT_PREFIX}\s*([0-9]+)"
DUT_QUERY = re.compile(
    rf"^(?:(?:请|帮我|麻烦|给我)\s*)*(?:再|继续)?\s*(?:查询|查看|读取|核对|查一下|查|分析|检查|排查)\s*(?:一下\s*)?"
    rf"(?P<targets>{DUT_PREFIX}\s*[0-9]+(?:\s*[、,，和及与]\s*{DUT_PREFIX}\s*[0-9]+)*)(?![A-Za-z0-9_])",
    re.I)
DUT_DISPLAY_INSTRUCTIONS = (
    "项目样机统一显示为 DUT01 至 DUT16，DUT01 对应内部整数 channel=1，依此类推。"
    "Dut01、dut1、DUT 01、通道1、CH01 均为兼容写法；以当前目标映射为准。"
    "工具参数仍为整数编号，程控电源物理输出仍使用 CH01 等标识。"
)


def dut_label(channel):
    if type(channel) is int:
        return f"DUT{channel:02d}"
    match = re.fullmatch(r"(?:channel_)?([0-9]{1,2})", str(channel))
    return f"DUT{int(match[1]):02d}" if match else str(channel)


def dut_labels(channels):
    return "、".join(dut_label(channel) for channel in channels)


def dut_mapping(channels):
    return [{"dut": dut_label(channel), "channel": channel} for channel in channels]


def invalid_dut_notice(text, targets):
    # Only a direct target expression is resolved here. Quoted logs and incidental
    # DUT mentions remain evidence for the ordinary conversational route.
    direct = rf"^(?:(?:请|帮我|麻烦|给我|再|继续|查询|查看|读取|核对|查一下|查|切换到|切到|切回|改查|换成|检查|排查|分析|比较|对比|继续排查|为什么)\s*)*{DUT_PREFIX}\s*[0-9]+"
    if not re.match(direct, text.strip(), re.I):
        return ""
    numbers = [int(n) for n in re.findall(r"(?<![A-Za-z0-9_])DUT\s*([0-9]+)(?![A-Za-z0-9_])", text, re.I)]
    valid = {target.channel for target in targets if 1 <= target.channel <= 16}
    invalid = list(dict.fromkeys(n for n in numbers if n not in valid))
    if invalid:
        return dut_labels(invalid) + " 目标无效；当前有效 DUT：" + (dut_labels(sorted(valid)) or "暂无")
    return ""


def named_dut_query(text):
    match = DUT_QUERY.match(text.strip())
    if match and re.search(r"DUT\s*[0-9]+", match['targets'], re.I):
        return tuple(int(n) for n in re.findall(DUT_REFERENCE, match['targets'], re.I))
    return ()


def session_scope(session):
    return session.get("scope", "device")


def target_channel(session):
    return (session.get("target") or {}).get("channel")


def target_label(session):
    if session_scope(session) == "batch":
        return dut_labels(t["channel"] for t in session.get("batch_targets", [])) + "（批量）"
    channel = target_channel(session)
    return dut_label(channel) if channel is not None else (
        "本机电脑" if session_scope(session) == "pc" else "普通问答")


def source_identity(source):
    source = source or {}
    base = tuple(source.get(key, "local" if key == "kind" else "")
                 for key in ("kind", "robot", "corp", "chat_type", "group", "sender"))
    if source.get("gateway_instance_id"):
        return base + ("gateway", source["gateway_instance_id"], source.get("gateway_run_id", ""))
    return base


def business_source_identity(source):
    identity = source_identity(source)
    return identity[:-1] if (source or {}).get("gateway_instance_id") else identity
