"""`claudex.effort`：档位名的归一与换算。"""

import pytest

from claudex import effort
from claudex.effort import EffortLevel

ALL: tuple[EffortLevel, ...] = ("low", "medium", "high", "xhigh", "max")

# 受支持的集合 → 五个档位依次的换算结果
_RESOLVE_CASES: list[
    tuple[tuple[EffortLevel, ...] | None, tuple[EffortLevel | None, ...]]
] = [
    (("low", "high"), ("low", "low", "high", "high", "high")),
    (("low", "high", "xhigh"), ("low", "low", "high", "xhigh", "xhigh")),
    (("medium", "high"), ("medium", "medium", "high", "high", "high")),
    (("high",), ("high", "high", "high", "high", "high")),
    (ALL, ALL),
    ((), (None, None, None, None, None)),
    (None, ALL),
]


def test_levels_order() -> None:
    assert effort.LEVELS == ALL


@pytest.mark.parametrize(("supported", "expected"), _RESOLVE_CASES)
def test_resolve_each_level(
    supported: tuple[EffortLevel, ...] | None,
    expected: tuple[EffortLevel | None, ...],
) -> None:
    assert tuple(effort.resolve(level, supported) for level in ALL) == expected


@pytest.mark.parametrize("names", [None, [], (), ["none", "minimal", "auto"]])
def test_normalize_unknown_is_none(names: list[str] | tuple[str, ...] | None) -> None:
    assert effort.normalize(names) is None


def test_normalize_filters_sorts_and_dedupes() -> None:
    assert effort.normalize(["high", "none", "low", "high", "max"]) == (
        "low",
        "high",
        "max",
    )


def test_normalize_accepts_generator() -> None:
    assert effort.normalize(name for name in ["xhigh", "medium"]) == (
        "medium",
        "xhigh",
    )


def test_rewrites_lists_only_changed_levels() -> None:
    assert effort.rewrites(("low", "high")) == {
        "medium": "low",
        "xhigh": "high",
        "max": "high",
    }


def test_rewrites_low_below_minimum() -> None:
    assert effort.rewrites(("medium", "high")) == {
        "low": "medium",
        "xhigh": "high",
        "max": "high",
    }


def test_rewrites_full_and_empty() -> None:
    assert effort.rewrites(ALL) == {}
    assert effort.rewrites(()) == {}


@pytest.mark.parametrize(
    ("supported", "expected"),
    [(("low", "high"), "high"), (("medium",), "medium"), (ALL, "max"), ((), None)],
)
def test_highest(
    supported: tuple[EffortLevel, ...], expected: EffortLevel | None
) -> None:
    assert effort.highest(supported) == expected
