"""`claudex.toml` 的解析与校验，两份可选片段的读取，模型引用的解析。

这里只做结构的校验与引用的解析，不访问网络。任何一层出现无法识别的键、不合规则的
取值都抛 `ConfigError`，消息写明文件、键的位置与期望；旧版本的键另写明现在的写法。
profile 直接写出主模型与四个级别各用哪个模型，引用在读配置时就核对来源存在、没有
被来源排除（设计 1.2）。
"""

import fnmatch
import hashlib
import json
import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Literal, cast, get_args
from urllib.parse import urlsplit

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError
from yaml.parser import ParserError
from yaml.scanner import ScannerError

from claudex import paths
from claudex.effort import LEVELS, EffortLevel
from claudex.output import ConfigError

RESERVED_CLIENT_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL")
CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"

type Tier = Literal["fable", "opus", "sonnet", "haiku"]
type SourceType = Literal["codex", "antigravity", "openrouter", "openai", "anthropic"]
type Extras = Literal["line", "slots"]

TIERS: tuple[Tier, ...] = ("fable", "opus", "sonnet", "haiku")
SUBSCRIPTION_TYPES: frozenset[SourceType] = frozenset({"codex", "antigravity"})
GENERIC_TYPES: frozenset[SourceType] = frozenset({"openrouter", "openai", "anthropic"})
# `input` 只对这两类来源有意义：只有它们的模型条目写入网关的 openai-compatibility
INPUT_SOURCE_TYPES: frozenset[SourceType] = frozenset({"openrouter", "openai"})
DEFAULT_PORT = 8317
DEFAULT_EXTRAS: Extras = "line"
# YAML 报错按异常类别给出的固定说法，不引用文档里的字样
_YAML_ERROR_KINDS: tuple[tuple[type[yaml.YAMLError], str], ...] = (
    (ScannerError, "有无法识别的写法，例如缩进、引号或转义"),
    (ParserError, "结构不符合 YAML 的语法"),
    (ComposerError, "别名或锚点有误；以 * 或 & 起头的取值要加引号"),
    (ConstructorError, "有无法识别的标签；以 ! 起头的取值要加引号"),
)

TOP_KEYS = (
    "gateway",
    "sources",
    "models",
    "default_profile",
    "profiles",
    "statusline",
)
GATEWAY_KEYS = ("port",)
STATUSLINE_KEYS = ("renderer", "extras")
MODEL_KEYS = ("context", "efforts", "name", "catalog", "input", "behaves_as")
# profile 的五个位置：主模型与四个级别，都必填
SLOT_KEYS = ("main", *TIERS)
PROFILE_KEYS = (*SLOT_KEYS, "menu")
UPGRADE_HINT = "0.4 的写法见 README 的升级一节"
SLOTS_TEXT = "、".join(SLOT_KEYS)
# 0.4 之前 profile 里列成员的键
OLD_PROFILE_KEYS = {
    "sources": "0.4 起 profile 不再列成员",
    "models": "0.4 起 profile 不再列成员",
}
OLD_PROFILE_FIX = (
    f"{SLOTS_TEXT} 五个键各写入一个模型引用；/model 里另外要看的来源或模型写入 "
    f"menu（来源名或模型引用的列表）。{UPGRADE_HINT}"
)
SOURCE_KEYS: dict[SourceType, tuple[str, ...]] = {
    "codex": ("type", "models", "exclude"),
    "antigravity": ("type", "models", "exclude"),
    "openrouter": ("type", "models"),
    "openai": ("type", "base_url", "models"),
    "anthropic": ("type", "base_url", "models"),
}
# 0.5 起 claudex 只使用输入上限达标的模型，不再为每个模型写压缩窗口（设计 1.1）
COMPACT_REMOVED = "0.5 起不再使用这个键，删除即可"
# 旧版本的顶层键与现在对应的写法
OLD_TOP_KEYS = {
    "tiers": (
        "0.4 起改为 [profiles.<名>]：fable、opus、sonnet、haiku 四个级别的键原样"
        "移入这张表，main 写入主模型的模型引用（不写级别名）；"
        f"{UPGRADE_HINT}"
    ),
    "mcp_deny": (
        "0.2 起不再支持 mcp_deny：如需同样的效果，"
        "在启动命令的 -- 之后写入 claude 的选项"
    ),
    "compact_factor": COMPACT_REMOVED,
    "compact_window_factor": COMPACT_REMOVED,
}
# 旧版本的逐模型键与现在的写法
OLD_MODEL_KEYS = {
    "display": "0.2 起改名为 name",
    "openrouter": f"0.4 起改名为 catalog；{UPGRADE_HINT}",
    "input_modalities": "0.2 起改名为 input",
    "price": f"0.4 起改名为 catalog；{UPGRADE_HINT}",
    "tier": (
        "0.4 起模型不带级别：删除这个键，在 [profiles.<名>] 的 fable、opus、"
        f"sonnet、haiku 里写明各级别使用哪个模型；{UPGRADE_HINT}"
    ),
}
# gateway.extra.yaml 里由 claudex 生成的路径
RESERVED_EXTRA_PATHS = (
    ("server", "host"),
    ("server", "port"),
    ("server", "kv-store", "path"),
    ("access", "api-keys"),
    ("management", "secret-key"),
    ("oauth", "auth-dir"),
)
# gateway.extra.yaml 里旧布局的顶层键与 v8 的写法
OLD_EXTRA_KEYS = {
    "host": "v8 的监听写在 server.host，由 claudex 生成；从片段中删除这个键",
    "port": (
        "v8 的端口写在 server.port，由 claudex 按 claudex.toml 的 [gateway] port 生成；"
        "从片段中删除这个键"
    ),
    "auth-dir": "v8 写作 oauth.auth-dir，由 claudex 生成；从片段中删除这个键",
    "remote-management": (
        "v8 写作 management 一节；其中的 management.secret-key 由 claudex 生成"
    ),
    "openai-compatibility": "v8 写作 api-keys.openai-compatibility",
    "claude-api-key": "v8 写作 api-keys.claude",
}
EXTRA_LIST_PATHS = (
    ("api-keys", "openai-compatibility"),
    ("api-keys", "claude"),
    ("requests", "payload", "override"),
    ("requests", "payload", "filter"),
)
# 片段可以覆盖这些叶值，不能以非映射的父项遮蔽整节生成内容。
_GENERATED_OVERRIDABLE_PATHS = (
    ("routing", "force-model-prefix"),
    ("client", "claude", "show-codex-commentary"),
)
_EXTRA_MAP_PATHS = tuple(
    dict.fromkeys(
        key[:length]
        for key in (
            *RESERVED_EXTRA_PATHS,
            *EXTRA_LIST_PATHS,
            *_GENERATED_OVERRIDABLE_PATHS,
        )
        for length in range(1, len(key))
    )
)

_NAME = re.compile(r"[a-z0-9-]+")
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_URL_SCHEMES = ("http://", "https://")
_MAX_PORT = 65535


@dataclass(frozen=True)
class Source:
    """一个来源。

    `models` 为 None 表示订阅来源取网关给出的全部文本模型；`exclude` 是从全部里
    去掉的通配，没有时为空元组；`base_url` 只有 `openai` 与 `anthropic` 类有。
    """

    name: str
    type: SourceType
    base_url: str | None
    models: tuple[str, ...] | None
    exclude: tuple[str, ...]


@dataclass(frozen=True)
class ModelOverride:
    """`[models."<引用>"]` 里逐模型的例外，没有写的项为 None。

    `efforts` 是空元组时表示模型不支持推理档位；`catalog` 是对应的 OpenRouter 目录
    条目的 id。
    """

    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    name: str | None
    catalog: str | None
    input: tuple[str, ...] | None
    behaves_as: str | None


@dataclass(frozen=True)
class Profile:
    """一个 profile：主模型与四个级别各用哪个模型，以及 `/model` 里另外可见的项。

    `main` 与 `tiers` 的值都是模型引用，同一个模型可以占几个位置；`menu` 按书写的
    次序列出来源名（不含 `/`）与模型引用（含 `/`），没有写时为空元组。
    """

    name: str
    main: str
    tiers: Mapping[Tier, str]
    menu: tuple[str, ...]


@dataclass(frozen=True)
class Config:
    """校验之后的 `claudex.toml`。"""

    port: int
    sources: Mapping[str, Source]
    models: Mapping[str, ModelOverride]
    profiles: Mapping[str, Profile]
    default_profile: str
    renderer: str | None
    extras: Extras


# -----------------------------------------------------------------------------


class _Where:
    """一份文件里一个键的位置，用于写错误消息。"""

    def __init__(self, file: Path, parts: tuple[str | int, ...] = ()) -> None:
        """记下文件与键的路径。"""
        self.file = file
        self.parts = parts

    def __truediv__(self, part: str | int) -> "_Where":
        return _Where(self.file, (*self.parts, part))

    def text(self) -> str:
        """写成 `a.b."c/d"[1]` 的形式。"""
        out = ""
        for part in self.parts:
            if isinstance(part, int):
                out += f"[{part}]"
                continue
            piece = part if _BARE_KEY.fullmatch(part) else json.dumps(part)
            out += f".{piece}" if out else piece
        return out

    def fail(self, problem: str, fix: str | None = None) -> ConfigError:
        """生成一条指向这个位置的错误。"""
        return ConfigError(f"{self.file} 里 {self.text()}：{problem}", fix)


def _table(value: object, where: _Where) -> dict[str, object]:
    if not isinstance(value, dict):
        raise where.fail("应当是一张表")
    return cast("dict[str, object]", value)


def _check_keys(
    table: Mapping[str, object], allowed: tuple[str, ...], where: _Where
) -> None:
    for key in table:
        if key not in allowed:
            raise (where / key).fail(
                "无法识别的键", f"此处可用的键：{'、'.join(allowed)}"
            )


def _text(value: object, where: _Where) -> str:
    if not isinstance(value, str) or not value:
        raise where.fail("应当是非空的字符串")
    return value


def _text_list(value: object, where: _Where, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise where.fail("应当是字符串的列表")
    items = cast("list[object]", value)
    if not items and not allow_empty:
        raise where.fail("不能是空的列表")
    result: list[str] = []
    for index, item in enumerate(items):
        text = _text(item, where / index)
        if text in result:
            raise (where / index).fail(f"{text!r} 重复出现")
        result.append(text)
    return tuple(result)


def _int(value: object, where: _Where, low: int, high: int | None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise where.fail("应当是整数")
    if value < low or (high is not None and value > high):
        if high is None:
            raise where.fail(f"取值 {value} 小于 {low}")
        raise where.fail(f"取值 {value} 不在 {low} 至 {high} 的范围内")
    return value


def parse_ref(ref: str) -> tuple[str, str]:
    """把模型引用 `<来源名>/<上游的模型 id>` 在第一个 `/` 处切开。

    参数
    ----------
    ref : str
        模型引用。

    返回
    ----------
    tuple[str, str]
        来源名与上游的模型 id。

    异常
    ----------
    ConfigError
        引用里没有 `/`、来源名不合 `[a-z0-9-]+`，或者上游的 id 为空。
    """
    source, sep, upstream = ref.partition("/")
    if not sep or not _NAME.fullmatch(source) or not upstream:
        raise ConfigError(
            f"模型引用 {ref!r} 的写法不正确",
            "写作 <来源名>/<上游的模型 id>，来源名只使用小写字母、数字与连字符",
        )
    return source, upstream


def _ref(value: object, where: _Where, sources: Mapping[str, Source]) -> str:
    text = _text(value, where)
    try:
        source, _upstream = parse_ref(text)
    except ConfigError as error:
        raise where.fail(error.message, error.fix) from None
    if source not in sources:
        known = "、".join(sources)
        raise where.fail(
            f"引用 {text!r} 指向配置里没有的来源 {source!r}",
            f"已有的来源是 {known}" if known else "配置里没有任何来源",
        )
    return text


def excluded_by(source: Source, upstream: str) -> str | None:
    """来源是否排除了这个上游 id：排除时返回原因，否则返回 None。

    `models` 写了而其中没有这个 id，或者 id 被 `exclude` 的某个通配匹配，都算排除；
    订阅来源不写 `models` 也不写 `exclude` 时什么都不排除。
    """
    if source.models is not None and upstream not in source.models:
        return f"来源 {source.name!r} 的 models 里没有 {upstream!r}"
    for pattern in source.exclude:
        if fnmatch.fnmatchcase(upstream, pattern):
            return f"来源 {source.name!r} 的 exclude 以 {pattern!r} 排除了 {upstream!r}"
    return None


def _offered_ref(value: object, where: _Where, sources: Mapping[str, Source]) -> str:
    """profile 里的模型引用：来源要存在，模型不能被来源排除。"""
    text = _ref(value, where, sources)
    source_name, upstream = parse_ref(text)
    reason = excluded_by(sources[source_name], upstream)
    if reason is not None:
        raise where.fail(
            f"引用 {text!r} 指向来源已经排除的模型：{reason}",
            "改写成来源选取的模型，或者修改来源的 models、exclude",
        )
    return text


# -----------------------------------------------------------------------------


def _source(name: str, value: object, where: _Where) -> Source:
    if not _NAME.fullmatch(name):
        raise where.fail(
            f"来源名 {name!r} 不符合规则", "来源名只使用小写字母、数字与连字符"
        )
    table = _table(value, where)
    if "type" not in table:
        raise (where / "type").fail(
            "缺少来源类型", f"取值应为 {'、'.join(SOURCE_KEYS)} 之一"
        )
    kind = table["type"]
    if not isinstance(kind, str):
        raise (where / "type").fail(
            "来源类型应当是字符串", f"取值应为 {'、'.join(SOURCE_KEYS)} 之一"
        )
    if kind not in SOURCE_KEYS:
        raise (where / "type").fail(
            f"无法识别的来源类型 {kind!r}", f"取值应为 {'、'.join(SOURCE_KEYS)} 之一"
        )
    source_type = cast("SourceType", kind)
    raw_models = table.get("models")
    if isinstance(raw_models, list) and any(
        isinstance(item, dict) for item in cast("list[object]", raw_models)
    ):
        raise (where / "models").fail(
            "0.1 以表写出的模型条目在 0.2 中不再使用",
            f'models 只列出上游的模型 id；逐模型的设置写入 [models."{name}/<id>"] 表',
        )
    allowed = SOURCE_KEYS[source_type]
    for key in table:
        if key not in allowed:
            raise (where / key).fail(
                f"{source_type} 类来源不接受这个键",
                f"可用的键：{'、'.join(allowed)}",
            )
    models = (
        None
        if raw_models is None
        else _text_list(raw_models, where / "models", allow_empty=False)
    )
    exclude: tuple[str, ...] = ()
    if "exclude" in table:
        if models is not None:
            raise (where / "exclude").fail("models 与 exclude 只能写一个")
        exclude = _text_list(table["exclude"], where / "exclude", allow_empty=False)
    base_url: str | None = None
    if source_type in GENERIC_TYPES and models is None:
        raise (where / "models").fail("通用来源必须列出 models")
    if "base_url" in allowed:
        if "base_url" not in table:
            raise (where / "base_url").fail(f"{source_type} 类来源必须写 base_url")
        base_url = _text(table["base_url"], where / "base_url")
        if not base_url.startswith(_URL_SCHEMES):
            raise (where / "base_url").fail("应当以 http:// 或 https:// 开头")
    source = Source(name, source_type, base_url, models, exclude)
    if source_type in GENERIC_TYPES:
        aliases: dict[str, str] = {}
        for upstream in models or ():
            gateway_id = gateway_id_for(source, upstream)
            other = aliases.setdefault(gateway_id, upstream)
            if other != upstream:
                raise (where / "models").fail(
                    f"模型引用 {name}/{other} 与 {name}/{upstream} "
                    f"的网关 ID 均为 {gateway_id}",
                    "移除其中一个冲突的模型引用，或将两个模型放入不同的来源",
                )
    return source


def gateway_id_for(source: Source, upstream_id: str) -> str:
    """返回模型的网关 ID；通用来源加前缀并换算斜杠，订阅 ID 保持原样。"""
    if source.type in GENERIC_TYPES:
        return f"{source.name}/{upstream_id.replace('/', '-')}"
    return upstream_id


def _sources(value: object, where: _Where) -> dict[str, Source]:
    table = _table(value, where)
    result: dict[str, Source] = {}
    seen: dict[SourceType, str] = {}
    for name, entry in table.items():
        source = _source(name, entry, where / name)
        if source.type in SUBSCRIPTION_TYPES:
            if source.type in seen:
                raise (where / name).fail(
                    f"{source.type} 类来源至多一个，已有 {seen[source.type]!r}"
                )
            seen[source.type] = name
        result[name] = source
    return result


def _efforts(value: object, where: _Where) -> tuple[EffortLevel, ...]:
    names = _text_list(value, where, allow_empty=True)
    for index, name in enumerate(names):
        if name not in LEVELS:
            raise (where / index).fail(
                f"无法识别的档位 {name!r}", f"取值应为 {'、'.join(LEVELS)} 中的若干个"
            )
    return tuple(level for level in LEVELS if level in names)


def _override(
    ref: str, value: object, where: _Where, sources: Mapping[str, Source]
) -> ModelOverride:
    _ref(ref, where, sources)
    source = sources[parse_ref(ref)[0]]
    table = _table(value, where)
    for key in table:
        if key in OLD_MODEL_KEYS:
            raise (where / key).fail("旧版本的键，已不再使用", OLD_MODEL_KEYS[key])
    _check_keys(table, MODEL_KEYS, where)
    context = efforts = name = catalog = input_types = behaves_as = None
    if "context" in table:
        context = _int(table["context"], where / "context", 1, None)
    if "efforts" in table:
        efforts = _efforts(table["efforts"], where / "efforts")
    if "name" in table:
        name = _text(table["name"], where / "name")
    if "catalog" in table:
        catalog = _text(table["catalog"], where / "catalog")
    if "input" in table:
        if source.type not in INPUT_SOURCE_TYPES:
            raise (where / "input").fail(
                f"input 只用于 openrouter 与 openai 类来源，{source.name!r} 是 "
                f"{source.type} 类来源"
            )
        input_types = _text_list(table["input"], where / "input", allow_empty=False)
    if "behaves_as" in table:
        behaves_as = _text(table["behaves_as"], where / "behaves_as")
    return ModelOverride(context, efforts, name, catalog, input_types, behaves_as)


def _menu(
    value: object, where: _Where, sources: Mapping[str, Source]
) -> tuple[str, ...]:
    items = _text_list(value, where, allow_empty=False)
    for index, item in enumerate(items):
        if "/" in item:
            _offered_ref(item, where / index, sources)
        elif item not in sources:
            known = "、".join(sources)
            existing = (
                f"（已有的来源是 {known}）" if known else "（配置里没有任何来源）"
            )
            raise (where / index).fail(
                f"配置里没有来源 {item!r}",
                f"写入来源名{existing}或者模型引用 <来源名>/<上游 id>",
            )
    return items


def _profile(
    name: str, value: object, where: _Where, sources: Mapping[str, Source]
) -> Profile:
    if not _NAME.fullmatch(name):
        raise where.fail(
            f"profile 名 {name!r} 不符合规则",
            "profile 名只使用小写字母、数字与连字符",
        )
    table = _table(value, where)
    for key in table:
        if key in OLD_PROFILE_KEYS:
            raise (where / key).fail(OLD_PROFILE_KEYS[key], OLD_PROFILE_FIX)
    _check_keys(table, PROFILE_KEYS, where)
    main_value = table.get("main")
    if main_value in TIERS:
        written = table.get(cast("str", main_value))
        example = written if isinstance(written, str) else "<来源名>/<上游 id>"
        raise (where / "main").fail(
            f"0.4 起 main 写入主模型的模型引用，不写级别名 {main_value!r}",
            f'改写成 main = "{example}"；{UPGRADE_HINT}',
        )
    slots: dict[str, str] = {}
    for key in SLOT_KEYS:
        if key not in table:
            fix = f"profile 必须写入 {SLOTS_TEXT} 五个键，各是一个模型引用"
            if key == "main":
                # 0.3 可以省略 main（缺省取 fable 级别），从 0.3 升级的配置多半缺它
                fix = f"0.4 起 main 必填，写入主模型的模型引用；{fix}；{UPGRADE_HINT}"
            raise (where / key).fail("缺少这个键", fix)
        slots[key] = _offered_ref(table[key], where / key, sources)
    menu: tuple[str, ...] = ()
    if "menu" in table:
        menu = _menu(table["menu"], where / "menu", sources)
    tiers: dict[Tier, str] = {tier: slots[tier] for tier in TIERS}
    return Profile(name, slots["main"], tiers, menu)


def _profiles(
    value: object, where: _Where, sources: Mapping[str, Source]
) -> dict[str, Profile]:
    fix = f"至少写一个 [profiles.<名>]，写明 {SLOTS_TEXT} 五个位置各使用哪个模型"
    if value is None:
        raise where.fail("缺少 profile", fix)
    table = _table(value, where)
    if not table:
        raise where.fail("没有任何 profile", fix)
    return {
        name: _profile(name, entry, where / name, sources)
        for name, entry in table.items()
    }


def _default_profile(
    value: object, where: _Where, profiles: Mapping[str, Profile]
) -> str:
    names = "、".join(profiles)
    if value is None:
        if len(profiles) == 1:
            return next(iter(profiles))
        raise where.fail(
            "有两个以上 profile 时必须写 default_profile",
            f'在顶层写入 default_profile = "<名>"，取值应为 {names} 之一',
        )
    name = _text(value, where)
    if name not in profiles:
        raise where.fail(f"没有名为 {name!r} 的 profile", f"取值应为 {names} 之一")
    return name


# -----------------------------------------------------------------------------


def _parse(data: dict[str, object], file: Path) -> Config:
    root = _Where(file)
    for key in data:
        if key in OLD_TOP_KEYS:
            raise (root / key).fail("旧版本的键，已不再使用", OLD_TOP_KEYS[key])
    _check_keys(data, TOP_KEYS, root)
    port = DEFAULT_PORT
    if "gateway" in data:
        gateway = _table(data["gateway"], root / "gateway")
        _check_keys(gateway, GATEWAY_KEYS, root / "gateway")
        if "port" in gateway:
            port = _int(gateway["port"], root / "gateway" / "port", 1, _MAX_PORT)
    renderer: str | None = None
    extras: Extras = DEFAULT_EXTRAS
    if "statusline" in data:
        statusline = _table(data["statusline"], root / "statusline")
        _check_keys(statusline, STATUSLINE_KEYS, root / "statusline")
        if "renderer" in statusline:
            renderer = _text(statusline["renderer"], root / "statusline" / "renderer")
        if "extras" in statusline:
            value = statusline["extras"]
            if value not in get_args(Extras.__value__):
                raise (root / "statusline" / "extras").fail(
                    f"取值 {value!r} 不正确", "取值应为 line 或 slots"
                )
            extras = cast("Extras", value)
    sources = _sources(data.get("sources", {}), root / "sources")
    models: dict[str, ModelOverride] = {}
    if "models" in data:
        where = root / "models"
        for ref, entry in _table(data["models"], where).items():
            models[ref] = _override(ref, entry, where / ref, sources)
    profiles = _profiles(data.get("profiles"), root / "profiles", sources)
    default_profile = _default_profile(
        data.get("default_profile"), root / "default_profile", profiles
    )
    return Config(
        port,
        sources,
        models,
        profiles,
        default_profile,
        renderer,
        extras,
    )


def load_config(path: Path) -> Config:
    """读取并校验 `claudex.toml`。

    参数
    ----------
    path : Path
        配置文件的路径。

    返回
    ----------
    Config
        校验之后的配置；没有写的可选项取缺省值。

    异常
    ----------
    ConfigError
        文件不存在、不是合法的 TOML、有无法识别的键或不合规则的取值。
    """
    if not path.is_file():
        raise ConfigError(f"配置文件 {path} 不存在", "运行 claudex init 生成初始配置")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(
            f"{path} 不是合法的 TOML：{error}", "按报错的行列改正"
        ) from None
    return _parse(data, path)


# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class GatewayRoute:
    """配置型上游的一条模型路由，只包含与路由有关的字段。"""

    group: str
    source: str
    prefix: str
    upstream: str
    alias: str
    destination: str = field(repr=False)

    def matches(self, model_id: str, *, force_prefix: bool) -> bool:
        """同时考虑模型原名、别名和前缀，不将显示目录等同于路由表。"""
        return model_id in self.possible_ids(force_prefix=force_prefix)

    def possible_ids(self, *, force_prefix: bool) -> frozenset[str]:
        """列出原名与别名允许匹配的形式，不把原名当作运行见证。"""
        names = {self.upstream, self.alias}
        ids = {f"{self.prefix}/{name}" for name in names} if self.prefix else set()
        if not self.prefix or not force_prefix:
            ids.update(names)
        elif self.prefix in names:
            # 网关对与前缀同名的模型保留裸名，不能将强制前缀当作隔离证据。
            ids.add(self.prefix)
        return frozenset(ids)


@dataclass(frozen=True)
class GatewayRoutes:
    """从网关配置投影出的来源关系，不含凭据。"""

    force_prefix: bool
    entries: frozenset[GatewayRoute]
    # OAuth 规则只是线索。单份凭据可以覆盖全局设置，不能将别名算作已登记。
    aliases: frozenset[tuple[str, str, str, bool]] = frozenset()
    exclusions: frozenset[tuple[str, str]] = frozenset()

    @cached_property
    def by_id(self) -> Mapping[str, frozenset[GatewayRoute]]:
        """每份配置只展开一次所有可匹配的 ID。"""
        index: dict[str, set[GatewayRoute]] = {}
        for route in self.entries:
            for name in route.possible_ids(force_prefix=self.force_prefix):
                index.setdefault(name, set()).add(route)
        return {name: frozenset(routes) for name, routes in index.items()}

    @cached_property
    def shadowing(self) -> Mapping[str, list[GatewayRoute]]:
        """强制前缀后，哪些原名和别名仍需核实旧的裸路由是否已消失。"""
        index: dict[str, list[GatewayRoute]] = {}
        if self.force_prefix:
            for route in self.entries:
                if route.prefix:
                    for name in {route.alias, route.upstream}:
                        index.setdefault(name, []).append(route)
        return index

    def oauth_changes(
        self, other: "GatewayRoutes", ids: set[str]
    ) -> dict[str, set[str]]:
        """按提供方列出变化涉及的原名和别名。排除条件在应用别名之前生效。"""
        changed: dict[str, set[str]] = {}
        for provider, raw, alias, fork in self.aliases ^ other.aliases:
            names = changed.setdefault(provider, set())
            names.add(alias)
            if not fork:
                names.add(raw)
        for provider, pattern in self.exclusions ^ other.exclusions:
            names = changed.setdefault(provider, set())
            names.update(name for name in ids if _matches_pattern(name, pattern))
            names.update(
                alias
                for channel, raw, alias, _ in self.aliases | other.aliases
                if channel == provider and _matches_pattern(raw, pattern)
            )
        return changed

    def routing_digest(self) -> str:
        """计算稳定的路由摘要，只取来源身份、模型匹配字段与地址的源。"""
        entries = sorted(
            {
                (
                    route.group,
                    route.source,
                    route.prefix,
                    route.upstream,
                    route.alias,
                    *_routing_origin(route.destination),
                )
                for route in self.entries
            }
        )
        payload = json.dumps(
            [self.force_prefix, entries, sorted(self.aliases), sorted(self.exclusions)],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("ascii")).hexdigest()

    def owners(self, model_id: str) -> frozenset[GatewayRoute]:
        """返回可能响应目标 ID 的配置条目。"""
        return self.by_id.get(model_id, frozenset())

    @cached_property
    def _witnesses(self) -> dict[tuple[str, str, str], list[GatewayRoute]]:
        """只用同组同前缀且归属唯一的别名作见证。"""
        index: dict[tuple[str, str, str], list[GatewayRoute]] = {}
        for entry in self.entries:
            if (
                entry.prefix
                and self.owners(f"{entry.prefix}/{entry.alias}") == {entry}
                and not self.owners(entry.alias) - {entry}
            ):
                index.setdefault((entry.group, entry.source, entry.prefix), []).append(
                    entry
                )
        return index

    def prefix_witnesses(self, target: GatewayRoute) -> tuple[GatewayRoute, ...]:
        """在同一来源中找可独立观察的其他别名。"""
        key = target.group, target.source, target.prefix
        return tuple(
            entry
            for entry in self._witnesses.get(key, ())
            if entry.alias != target.alias
        )

    def prefix_is_observed(self, target: GatewayRoute, routes: frozenset[str]) -> bool:
        """用同一来源的独有别名证实裸路由已消失。"""
        return any(
            f"{entry.prefix}/{entry.alias}" in routes and entry.alias not in routes
            for entry in self.prefix_witnesses(target)
        )


def _dig(document: Mapping[str, object], keys: tuple[str, ...]) -> tuple[bool, object]:
    """沿着 `keys` 往下取值；途中不是映射或者缺键时返回 (False, None)。"""
    current: object = document
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = cast("dict[str, object]", current)[key]
    return True, current


def _routing_origin(destination: str) -> tuple[str, str, int]:
    """只解析 URL 的协议、主机和端口；其余部分可能携带认证材料。"""
    try:
        parsed = urlsplit(destination)
        return parsed.scheme, parsed.hostname or "", parsed.port or 0
    except ValueError:
        return "", "", 0


def _route_items(value: object) -> list[dict[str, object]]:
    """从原生配置的列表中取出记录，不复制其中的认证材料。"""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _patterns(value: object) -> set[str]:
    """网关忽略空的排除条件，匹配时不区分大小写。"""
    if not isinstance(value, list):
        return set()
    return {p.strip().lower() for p in value if isinstance(p, str) and p.strip()}


def _matches_pattern(name: str, pattern: str) -> bool:
    """网关只认星号，不解释 shell 的问号与字符组。"""
    literal = pattern.replace("[", "[[]").replace("?", "[?]")
    return fnmatch.fnmatchcase(name.lower(), literal)


def _group_routes(group: str, source: Mapping[str, object]) -> set[GatewayRoute]:
    """兼容来源按组登记，其余组的每个 key 可以覆盖组级设置。"""
    compat = group == "openai-compatibility"
    if compat and source.get("disabled") is True:
        return set()
    routes: set[GatewayRoute] = set()
    overrides: list[dict[str, object]] = (
        [{}] if compat else _route_items(source.get("keys"))
    )
    for key in overrides:
        effective = {
            field: key[field] if key.get(field) is not None else source.get(field)
            for field in ("prefix", "models", "excluded-models")
        }
        prefix = str(effective["prefix"] or "").strip().strip("/")
        excluded = set() if compat else _patterns(effective["excluded-models"])
        for item in _route_items(effective["models"]):
            upstream = str(item.get("name") or "").strip()
            alias = str(item.get("alias") or "").strip() or upstream
            if not alias or any(
                _matches_pattern(alias, pattern) for pattern in excluded
            ):
                continue
            routes.add(
                GatewayRoute(
                    group,
                    str(source.get("name") or "").strip(),
                    "" if "/" in prefix else prefix,
                    upstream or alias,
                    alias,
                    str(source.get("base-url") or "").strip(),
                )
            )
    return routes


def gateway_routes(document: Mapping[str, object]) -> GatewayRoutes:
    """投影合并后的有效来源与 OAuth 线索，不读取独立凭据。"""
    _, forced = _dig(document, ("routing", "force-model-prefix"))
    groups = document.get("api-keys")
    routes: set[GatewayRoute] = set()
    if isinstance(groups, dict):
        for group, sources in cast("dict[str, object]", groups).items():
            for source in _route_items(sources):
                routes.update(_group_routes(group, source))

    def channels(key: str) -> dict[str, object]:
        """读取文件时，新键即使为空也优先于旧键。"""
        present, value = _dig(document, ("oauth", key))
        if not present:
            value = document.get(f"oauth-{key}")
        return cast("dict[str, object]", value) if isinstance(value, dict) else {}

    aliases: dict[tuple[str, str], tuple[str, str, str, bool]] = {}
    for channel, entries in sorted(channels("model-alias").items()):
        provider = channel.strip().lower()
        for item in _route_items(entries):
            name = str(item.get("name") or "").strip()
            alias = str(item.get("alias") or "").strip()
            if provider and name and alias and name != alias:
                aliases.setdefault(
                    (provider, alias.lower()),
                    (provider, name, alias, item.get("fork") is True),
                )
    exclusions = frozenset(
        (channel.strip().lower(), pattern)
        for channel, items in channels("excluded-models").items()
        if channel.strip()
        for pattern in _patterns(items)
    )
    return GatewayRoutes(
        forced is True, frozenset(routes), frozenset(aliases.values()), exclusions
    )


def subscription_candidates(
    config: Config, table: GatewayRoutes
) -> dict[str, set[str]]:
    """显式的订阅名称只用于排查同名可能，不凭全局排除推断单份凭据的行为。"""
    providers: dict[str, set[str]] = {}
    for provider, name, alias, fork in table.aliases:
        providers.setdefault(alias, set()).add(provider)
        if fork:
            providers.setdefault(name, set()).add(provider)
    for source in config.sources.values():
        if source.type in SUBSCRIPTION_TYPES:
            for name in source.models or ():
                providers.setdefault(name, set()).add(source.type)
    refs = set(config.models)
    for profile in config.profiles.values():
        refs.update((profile.main, *profile.tiers.values()))
        refs.update(item for item in profile.menu if "/" in item)
    for ref in refs:
        source_name, name = parse_ref(ref)
        provider = config.sources[source_name].type
        if provider in SUBSCRIPTION_TYPES:
            providers.setdefault(name, set()).add(provider)
    return providers


def read_gateway_routes() -> GatewayRoutes | None:
    """读取已写入配置的来源投影；文件本身不证明网关已加载这份配置。"""
    try:
        document: object = yaml.safe_load(
            paths.gateway_config_file().read_text(encoding="utf-8")
        )
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(document, dict):
        return None
    return gateway_routes(cast("dict[str, object]", document))


def _check_yaml_value(value: object, where: _Where, parents: set[int]) -> None:
    """只校验生成摘要所需的值域，报错不回显配置值。"""
    if value is None or isinstance(value, str | int):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if not isinstance(value, dict | list):
        raise where.fail(
            f"无法处理 {type(value).__name__} 类型",
            "请使用 JSON 可表示的值；日期请加引号",
        )
    if id(value) in parents:
        raise where.fail("片段存在循环引用", "请断开 YAML 别名的循环")
    parents.add(id(value))
    if isinstance(value, list):
        for index, item in enumerate(cast("list[object]", value)):
            _check_yaml_value(item, where / index, parents)
    else:
        for key, item in cast("dict[object, object]", value).items():
            if not isinstance(key, str):
                raise where.fail("映射键应为字符串", "请给非字符串键加引号")
            _check_yaml_value(item, where / key, parents)
    parents.remove(id(value))


def load_gateway_extra() -> dict[str, object]:
    """读取并校验 `gateway.extra.yaml`。

    返回
    ----------
    dict[str, object]
        片段的内容；文件不存在或是空文件时为空字典。

    异常
    ----------
    ConfigError
        不是合法的 YAML 或顶层不是映射；出现由 claudex 生成的路径；出现旧布局的
        写法（值为列表的顶层 `api-keys`，顶层的 `host`、`port`、`auth-dir`、
        `remote-management`、`openai-compatibility`、`claude-api-key`）；
        要合并的父项不是映射，或者要合并的列表项不是列表。

    说明
    ----------
    `api-keys` 两个列表里与 claudex 的来源同名的项，需要配置才能判定，由生成
    网关配置的一方检查。
    """
    path = paths.gateway_extra_file()
    if not path.exists():
        return {}
    try:
        loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ConfigError(_yaml_error_text(path, error), "按报错的行列改正") from None
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path} 的顶层应当是一个映射", "按网关 v8 的布局写")
    document = cast("dict[str, object]", loaded)
    root = _Where(path)
    _check_yaml_value(document, root, set())
    for key, hint in OLD_EXTRA_KEYS.items():
        if key in document:
            raise (root / key).fail("这是网关旧布局的写法", hint)
    api_keys = document.get("api-keys")
    if isinstance(api_keys, list):
        raise (root / "api-keys").fail(
            "值为列表的顶层 api-keys 是旧布局里客户端的 key",
            "v8 写作 access.api-keys，由 claudex 生成，从片段中删除；"
            "v8 的 api-keys 是上游来源的分组",
        )
    for keys in _EXTRA_MAP_PATHS:
        found, value = _dig(document, keys)
        if found and not isinstance(value, dict):
            raise _Where(path, keys).fail("应当是映射", "使用 YAML 映射，或者删除此项")
    for keys in RESERVED_EXTRA_PATHS:
        found, _value = _dig(document, keys)
        if found:
            raise _Where(path, keys).fail("这个路径由 claudex 生成，不能写入片段")
    for keys in EXTRA_LIST_PATHS:
        found, value = _dig(document, keys)
        if found and not isinstance(value, list):
            raise _Where(path, keys).fail("应当是列表")
    return document


def _yaml_error_text(path: Path, error: yaml.YAMLError) -> str:
    """YAML 的报错只写行列与按异常类别给出的固定说法。

    不用 `str(error)` 与 `error.problem`：前者带出出错的那一行原文，后者在别名、
    标签一类的错误里引用文档里的字样；片段里写着上游的 key，写错在 key 所在的行
    时 key 会进入错误信息。
    """
    mark = getattr(error, "problem_mark", None)
    if not isinstance(mark, yaml.Mark):
        return f"{path} 不是合法的 YAML"
    where = f"第 {mark.line + 1} 行第 {mark.column + 1} 列"
    kind = next(
        (text for cls, text in _YAML_ERROR_KINDS if isinstance(error, cls)), None
    )
    if kind is None:
        return f"{path} 不是合法的 YAML：{where}"
    return f"{path} 不是合法的 YAML：{where}，{kind}"


def _check_headers(headers: object, location: str) -> None:
    """在复制自定义请求头之前检查认证头，错误只指出头名。"""
    if not isinstance(headers, str):
        raise ConfigError(f"{location} 应为字符串", "每行写一个请求头")
    for line in headers.splitlines():
        name = line.partition(":")[0].strip().lower()
        if name in ("authorization", "x-api-key"):
            raise ConfigError(
                f"{location} 不接受认证头 {name}",
                "请移除该头，使用来源的 key 或登录凭据",
            )


def load_claude_extra() -> dict[str, object]:
    """读取 `claude.extra.json`，作为启动设置的基底。

    返回
    ----------
    dict[str, object]
        文件的内容；文件不存在或只有空白时为空字典。

    异常
    ----------
    ConfigError
        JSON 无效、环境设置与启动器冲突，或者片段与继承环境提供了认证头。
    """
    _check_headers(
        os.environ.get(CUSTOM_HEADERS_ENV, ""), f"环境变量 {CUSTOM_HEADERS_ENV}"
    )
    path = paths.claude_extra_file()
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError(
            f"{path} 不是合法的 JSON：{error}", "按报错的行列改正"
        ) from None
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path} 的顶层应当是一个 JSON 对象")
    document = cast("dict[str, object]", loaded)
    where = _Where(path) / "env"
    env = _table(document.get("env", {}), where)
    for name in RESERVED_CLIENT_ENV:
        if name in env:
            raise (where / name).fail(
                "该变量由启动器管理", "请从片段移除，在 claudex 中配置来源和主模型"
            )
    if CUSTOM_HEADERS_ENV in env:
        _check_headers(env[CUSTOM_HEADERS_ENV], f"{path} 里 env.{CUSTOM_HEADERS_ENV}")
    return document
