"""推理档位的名字、归一与换算。

换算只有 `resolve` 一条规则：实际的档位是不超过所选档位的最高一个受支持的档位，
所选的档位低于最低的受支持档位时取最低的一档。网关规则的生成、`maxEffortLevel`
的取值、`models` 的列表与状态栏的显示都经它取得，本模块其余的函数由它构成。

受支持的集合有三种形状：非空的元组是已知的集合；空元组只来自配置里显式写的
`efforts = []`，表示模型不支持推理档位；`None` 表示取不到。
"""

from collections.abc import Iterable
from typing import Literal

type EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]

LEVELS: tuple[EffortLevel, ...] = ("low", "medium", "high", "xhigh", "max")


def normalize(names: Iterable[str] | None) -> tuple[EffortLevel, ...] | None:
    """把外部来源里的档位名归一成受支持的集合。

    参数
    ----------
    names : Iterable[str] | None
        网关定义或 OpenRouter 目录里的档位名；字段缺失时为 None。

    返回
    ----------
    tuple[EffortLevel, ...] | None
        按 `LEVELS` 的次序排列、去重之后的档位。输入为 None、是空的序列，或者丢弃
        其他档位名（例如 `none`、`minimal`）之后一个都不剩时返回 None；从不返回
        空元组。
    """
    if names is None:
        return None
    indices = {LEVELS.index(name) for name in names if name in LEVELS}
    result: tuple[EffortLevel, ...] = tuple(LEVELS[index] for index in sorted(indices))
    return result or None


def resolve(
    asked: EffortLevel, supported: tuple[EffortLevel, ...] | None
) -> EffortLevel | None:
    """把所选的档位换算成实际的档位。

    参数
    ----------
    asked : EffortLevel
        所选的档位。
    supported : tuple[EffortLevel, ...] | None
        受支持的集合。

    返回
    ----------
    EffortLevel | None
        `supported` 为 None 时原样返回 `asked`；为空元组时返回 None，表示不发送
        档位；否则返回不超过 `asked` 的最高一档，没有时返回最低的一档。
    """
    if supported is None:
        return asked
    if not supported:
        return None
    rank = LEVELS.index(asked)
    indices = sorted(LEVELS.index(level) for level in supported)
    not_above = [index for index in indices if index <= rank]
    return LEVELS[not_above[-1] if not_above else indices[0]]


def rewrites(supported: tuple[EffortLevel, ...]) -> dict[EffortLevel, EffortLevel]:
    """列出换算之后与所选不同的档位。

    参数
    ----------
    supported : tuple[EffortLevel, ...]
        已知的受支持集合。

    返回
    ----------
    dict[EffortLevel, EffortLevel]
        所选档位到实际档位的映射，只含两者不同的各项；`supported` 为空时是空字典。
    """
    result: dict[EffortLevel, EffortLevel] = {}
    for level in LEVELS:
        actual = resolve(level, supported)
        if actual is not None and actual != level:
            result[level] = actual
    return result


def highest(supported: tuple[EffortLevel, ...]) -> EffortLevel | None:
    """受支持的最高一档，即 `resolve("max", supported)`；空集合时为 None。"""
    return resolve("max", supported)
