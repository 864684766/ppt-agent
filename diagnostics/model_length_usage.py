"""提取供应商长度异常中的计数。只允许整数进入日志。"""


def length_usage(error):
    usage = getattr(getattr(error, "completion", None), "usage", None)
    details = getattr(usage, "completion_tokens_details", None)
    values = (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None),
              getattr(details, "reasoning_tokens", None))
    return tuple(value if type(value) is int else "unknown" for value in values)
