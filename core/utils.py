from enum import IntEnum


class SendMode(IntEnum):
    """Send modes supported by the official QQ bot adapter."""

    RECORD_LOCAL = 1
    TEXT = 2


# Mode alias map.
MODE_MAP_CN: dict[str, SendMode] = {
    "语音": SendMode.RECORD_LOCAL,
    "本地语音": SendMode.RECORD_LOCAL,
    "record": SendMode.RECORD_LOCAL,
    "record_local": SendMode.RECORD_LOCAL,
    "文本": SendMode.TEXT,
    "text": SendMode.TEXT,
}

MODE_HINT = "本地语音/文本 或 1/2"


def parse_user_input(arg: str) -> tuple[int, list[str] | None, str | None]:
    """Parse the selected song input format.

    Args:
        arg: Raw user input after the song name.

    Returns:
        A tuple containing the selected index, the chosen send modes, and an
        optional parsing error message.
    """
    parts = arg.split()
    index = 0
    way = None
    modes = None

    # 情况1: 单个数字 "2"
    if len(parts) == 1 and parts[0].isdigit():
        index = int(parts[0])

    # 情况2: "数字 模式" 格式 "1 2"（数字 数字）
    elif len(parts) == 2 and parts[0].isdigit():
        index = int(parts[0])
        second_part = parts[1]

        # 尝试解析为数字
        if second_part.isdigit():
            mode_value = int(second_part)
            if 1 <= mode_value <= 2:
                way = SendMode(mode_value)
            else:
                return (
                    0,
                    None,
                    f"模式数字应为 1-2：{MODE_HINT}",
                )
        else:
            # 尝试匹配文本模式
            way = MODE_MAP_CN.get(second_part)
            if way is None:
                return (
                    0,
                    None,
                    f"未知模式「{second_part}」，可用模式：{MODE_HINT}",
                )
    modes = [way.name.lower()] if way else None
    return index, modes, None
