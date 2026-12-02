"""`claudex.toml` 的解析与校验，两份可选片段的读取，模型引用的解析。

这里只做结构的校验与引用的解析，不访问网络。任何一层出现不认识的键、不合规则的
取值都抛 `ConfigError`，消息写明文件、键的位置与期望；旧版本的键另写明现在的写法。
profile 各级别的默认由 `profile_defaults` 按配置确定，定不出不是结构错误，只拦下
选中这个 profile 的启动（设计 1.1 规则 5、1.2）。
"""

import fnmatch
import json
import re
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast, get_args

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError
from yaml.parser import ParserError
from yaml.scanner import ScannerError

from claudex import paths
from claudex.effort import LEVELS, EffortLevel
from claudex.output import ConfigError

type Tier = Literal["fable", "opus", "sonnet", "haiku"]
type SourceType = Literal["codex", "antigravity", "openrouter", "openai", "anthropic"]
type Extras = Literal["line", "slots"]

TIERS: tuple[Tier, ...] = ("fable", "opus", "sonnet", "haiku")
SUBSCRIPTION_TYPES: frozenset[SourceType] = frozenset({"codex", "antigravity"})
GENERIC_TYPES: frozenset[SourceType] = frozenset({"openrouter", "openai", "anthropic"})
# `input` 只对这两类来源有意义：只有它们的模型条目写进网关的 openai-compatibility
INPUT_SOURCE_TYPES: frozenset[SourceType] = frozenset({"openrouter", "openai"})
DEFAULT_COMPACT_FACTOR = 0.95
DEFAULT_PORT = 8317
DEFAULT_MAIN_TIER: Tier = "fable"
DEFAULT_EXTRAS: Extras = "line"
# YAML 报错按异常类别给出的固定说法，不引用文档里的字样
_YAML_ERROR_KINDS: tuple[tuple[type[yaml.YAMLError], str], ...] = (
    (ScannerError, "有无法识别的写法，例如缩进、引号或转义"),
    (ParserError, "结构不合 YAML 的语法"),
    (ComposerError, "别名或锚点有误；以 * 或 & 起头的取值要加引号"),
    (ConstructorError, "有无法识别的标签；以 ! 起头的取值要加引号"),
)

TOP_KEYS = (
    "compact_factor",
    "gateway",
    "sources",
    "models",
    "default_profile",
    "profiles",
    "statusline",
)
GATEWAY_KEYS = ("port",)
STATUSLINE_KEYS = ("renderer", "extras")
MODEL_KEYS = ("context", "efforts", "name", "price", "input", "behaves_as", "tier")
PROFILE_KEYS = ("sources", "models", "main", *TIERS)
UPGRADE_HINT = "0.3 起级别写在 [models] 的 tier 里，见 README 的升级一节"
SOURCE_KEYS: dict[SourceType, tuple[str, ...]] = {
    "codex": ("type", "models", "exclude"),
    "antigravity": ("type", "models", "exclude"),
    "openrouter": ("type", "models"),
    "openai": ("type", "base_url", "models"),
    "anthropic": ("type", "base_url", "models"),
}
# 旧版本的顶层键与现在对应的写法
OLD_TOP_KEYS = {
    "tiers": (
        "改为 [profiles.<名>]：fable、opus、sonnet、haiku 四个级别的键与 main 原样"
        '搬进去；再给作为默认的模型在 [models."<引用>"] 里写 tier = "<级别>"，'
        "见 README 的升级一节"
    ),
    "mcp_deny": "0.2 去掉了 mcp_deny：需要时在启动命令的 -- 之后写 claude 自己的选项",
    "compact_window_factor": "0.2 里这个键改名为 compact_factor",
}
# 0.1 的逐模型键与 0.2 里对应的键
OLD_MODEL_KEYS = {
    "display": "name",
    "openrouter": "price",
    "input_modalities": "input",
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
    "host": "v8 的监听写在 server.host，由 claudex 生成，片段里删去这个键",
    "port": (
        "v8 的端口写在 server.port，由 claudex 按 claudex.toml 的 [gateway] port 生成，"
        "片段里删去这个键"
    ),
    "auth-dir": "v8 写作 oauth.auth-dir，由 claudex 生成，片段里删去这个键",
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

    `efforts` 是空元组时表示模型不支持推理档位；`tier` 是模型的级别。
    """

    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    name: str | None
    price: str | None
    input: tuple[str, ...] | None
    behaves_as: str | None
    tier: Tier | None


@dataclass(frozen=True)
class Profile:
    """一个 profile：成员的三种写法、主模型取哪一个级别、各级别写明的默认。

    `defaults` 只含写明的级别；没有写明的级别由 `profile_defaults` 从成员里确定。
    """

    name: str
    sources: tuple[str, ...]
    models: tuple[str, ...]
    main: Tier
    defaults: Mapping[Tier, str]


@dataclass(frozen=True)
class ProfileDefaults:
    """一个 profile 各级别的默认（设计 1.2）。

    `refs` 是定出的级别与模型引用；`borrowed` 是写明的默认里级别与模型自身的级别
    不同的，值是模型自身的级别；`unresolved` 是定不出的级别与原因。
    """

    refs: Mapping[Tier, str]
    borrowed: Mapping[Tier, Tier]
    unresolved: Mapping[Tier, ConfigError]


@dataclass(frozen=True)
class Config:
    """校验之后的 `claudex.toml`。"""

    compact_factor: float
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
                "不认识的键", f"这一层可以写的键是 {'、'.join(allowed)}"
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
        upper = "" if high is None else f"至 {high}"
        raise where.fail(f"取值 {value} 不在 {low}{upper} 的范围内")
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
            f"模型引用 {ref!r} 的写法不对",
            "写作 <来源名>/<上游的模型 id>，来源名只用小写字母、数字与连字符",
        )
    return source, upstream


def _ref(value: object, where: _Where, sources: Mapping[str, Source]) -> str:
    text = _text(value, where)
    try:
        source, _upstream = parse_ref(text)
    except ConfigError as error:
        raise where.fail(error.message, error.fix) from None
    if source not in sources:
        known = "、".join(sources) or "（没有）"
        raise where.fail(
            f"引用 {text!r} 指向配置里没有的来源 {source!r}",
            f"已有的来源是 {known}",
        )
    return text


# -----------------------------------------------------------------------------


def _source(name: str, value: object, where: _Where) -> Source:
    if not _NAME.fullmatch(name):
        raise where.fail(
            f"来源名 {name!r} 不合规则", "来源名只用小写字母、数字与连字符"
        )
    table = _table(value, where)
    if "type" not in table:
        raise (where / "type").fail("缺少来源类型", f"取 {'、'.join(SOURCE_KEYS)} 之一")
    kind = table["type"]
    if kind not in SOURCE_KEYS:
        raise (where / "type").fail(
            f"不认识的来源类型 {kind!r}", f"取 {'、'.join(SOURCE_KEYS)} 之一"
        )
    source_type = cast("SourceType", kind)
    raw_models = table.get("models")
    if isinstance(raw_models, list) and any(
        isinstance(item, dict) for item in cast("list[object]", raw_models)
    ):
        raise (where / "models").fail(
            "0.1 以表写出的模型条目在 0.2 里不再使用",
            f'models 只列上游的模型 id；逐模型的设置写进 [models."{name}/<id>"] 表',
        )
    allowed = SOURCE_KEYS[source_type]
    for key in table:
        if key not in allowed:
            raise (where / key).fail(
                f"{source_type} 类来源不接受这个键",
                f"可以写的键是 {'、'.join(allowed)}",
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
    return Source(name, source_type, base_url, models, exclude)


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
                f"不认识的档位 {name!r}", f"取 {'、'.join(LEVELS)} 中的若干个"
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
            raise (where / key).fail(
                "0.1 的键在 0.2 里改了名", f"改写成 {OLD_MODEL_KEYS[key]}"
            )
    _check_keys(table, MODEL_KEYS, where)
    context = efforts = name = price = input_types = behaves_as = tier = None
    if "tier" in table:
        tier = _tier(table["tier"], where / "tier")
    if "context" in table:
        context = _int(table["context"], where / "context", 1, None)
    if "efforts" in table:
        efforts = _efforts(table["efforts"], where / "efforts")
    if "name" in table:
        name = _text(table["name"], where / "name")
    if "price" in table:
        price = _text(table["price"], where / "price")
    if "input" in table:
        if source.type not in INPUT_SOURCE_TYPES:
            raise (where / "input").fail(
                f"input 只用于 openrouter 与 openai 类来源，{source.name!r} 是 "
                f"{source.type} 类"
            )
        input_types = _text_list(table["input"], where / "input", allow_empty=False)
    if "behaves_as" in table:
        behaves_as = _text(table["behaves_as"], where / "behaves_as")
    return ModelOverride(context, efforts, name, price, input_types, behaves_as, tier)


def _tier(value: object, where: _Where) -> Tier:
    if value not in TIERS:
        raise where.fail(f"取值 {value!r} 不是级别名", f"取 {'、'.join(TIERS)} 之一")
    return cast("Tier", value)


def _profile(
    name: str, value: object, where: _Where, sources: Mapping[str, Source]
) -> Profile:
    if not _NAME.fullmatch(name):
        raise where.fail(
            f"profile 名 {name!r} 不合规则", "profile 名只用小写字母、数字与连字符"
        )
    table = _table(value, where)
    _check_keys(table, PROFILE_KEYS, where)
    member_sources: tuple[str, ...] = ()
    if "sources" in table:
        member_sources = _text_list(
            table["sources"], where / "sources", allow_empty=False
        )
        for index, source in enumerate(member_sources):
            if source not in sources:
                known = "、".join(sources) or "（没有）"
                raise (where / "sources" / index).fail(
                    f"配置里没有来源 {source!r}", f"已有的来源是 {known}"
                )
    models: tuple[str, ...] = ()
    if "models" in table:
        models = _text_list(table["models"], where / "models", allow_empty=False)
        for index, ref in enumerate(models):
            _ref(ref, where / "models" / index, sources)
    defaults: dict[Tier, str] = {
        tier: _ref(table[tier], where / tier, sources)
        for tier in TIERS
        if tier in table
    }
    main = _tier(table.get("main", DEFAULT_MAIN_TIER), where / "main")
    if not member_sources and not models and not defaults:
        raise where.fail(
            "profile 没有成员",
            "写 sources（来源名的列表）、models（模型引用的列表），"
            "或者 fable、opus、sonnet、haiku 中写明默认的级别",
        )
    return Profile(name, member_sources, models, main, defaults)


def _profiles(
    value: object, where: _Where, sources: Mapping[str, Source]
) -> dict[str, Profile]:
    fix = (
        "至少写一个 [profiles.<名>]，列出成员（sources、models）"
        "或者写明 fable、opus、sonnet、haiku 各级别的默认"
    )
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
            f'在顶层写 default_profile = "<名>"，取 {names} 之一',
        )
    name = _text(value, where)
    if name not in profiles:
        raise where.fail(f"没有名为 {name!r} 的 profile", f"取 {names} 之一")
    return name


# -----------------------------------------------------------------------------
# 各级别的默认


def is_member(config: Config, profile: Profile, ref: str) -> bool:
    """按配置判定模型是不是 profile 的成员（设计 1.2 第 2 条），不看清单。

    引用在 `models` 里或者是写明的默认时是成员；来源在 `sources` 里时，还要通过
    这个来源的 `models` 或 `exclude` 的选择。
    """
    if ref in profile.models or ref in profile.defaults.values():
        return True
    source_name, upstream = parse_ref(ref)
    if source_name not in profile.sources:
        return False
    source = config.sources[source_name]
    if source.models is not None:
        return upstream in source.models
    return not any(fnmatch.fnmatchcase(upstream, pattern) for pattern in source.exclude)


def profile_defaults(
    config: Config, name: str, *, skip: Collection[Tier] = ()
) -> ProfileDefaults:
    """按配置确定一个 profile 各级别的默认，不访问网络（设计 1.2）。

    参数
    ----------
    config : Config
        校验之后的配置。
    name : str
        profile 名，必须是配置里已有的。
    skip : Collection[Tier]
        不需要确定的级别，例如被启动选项替换的级别。

    返回
    ----------
    ProfileDefaults
        定出的级别、借用与定不出的原因；`skip` 里的级别三者都不出现。

    说明
    ----------
    写明的默认取写明的模型，它必须在 `[models]` 里带级别，级别不同时算借用；
    没有写明的级别取成员里标为这个级别的唯一一个模型，零个或几个都定不出。
    """
    profile = config.profiles[name]
    refs: dict[Tier, str] = {}
    borrowed: dict[Tier, Tier] = {}
    unresolved: dict[Tier, ConfigError] = {}
    for tier in TIERS:
        if tier in skip:
            continue
        written = profile.defaults.get(tier)
        if written is not None:
            override = config.models.get(written)
            own = override.tier if override is not None else None
            if own is None:
                unresolved[tier] = ConfigError(
                    f"profile {name} 的 {tier} 级写明的默认 {written} 没有级别",
                    f'在 [models."{written}"] 里写 tier = "<级别>"；{UPGRADE_HINT}',
                )
                continue
            refs[tier] = written
            if own != tier:
                borrowed[tier] = own
            continue
        candidates = [
            ref
            for ref, override in config.models.items()
            if override.tier == tier and is_member(config, profile, ref)
        ]
        if len(candidates) == 1:
            refs[tier] = candidates[0]
        elif not candidates:
            unresolved[tier] = ConfigError(
                f"profile {name} 的成员里没有标为 {tier} 级的模型",
                f'写明用哪个：在 [profiles.{name}] 里写 {tier} = "<模型引用>"',
            )
        else:
            unresolved[tier] = ConfigError(
                f"profile {name} 的成员里标为 {tier} 级的模型有几个："
                + "、".join(candidates),
                f'写明用哪一个：在 [profiles.{name}] 里写 {tier} = "<模型引用>"',
            )
    return ProfileDefaults(refs, borrowed, unresolved)


def _compact_factor(value: object, where: _Where) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise where.fail("应当是数")
    if not 0 < value <= 1:
        raise where.fail(f"取值 {value} 不在 0 到 1 之间（不含 0）")
    return float(value)


def _parse(data: dict[str, object], file: Path) -> Config:
    root = _Where(file)
    for key in data:
        if key in OLD_TOP_KEYS:
            raise (root / key).fail("旧版本的键，现在不再使用", OLD_TOP_KEYS[key])
    _check_keys(data, TOP_KEYS, root)
    compact_factor = DEFAULT_COMPACT_FACTOR
    if "compact_factor" in data:
        compact_factor = _compact_factor(
            data["compact_factor"], root / "compact_factor"
        )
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
                    f"取值 {value!r} 不对", "取 line 或 slots"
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
        compact_factor,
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
        文件不存在、不是合法的 TOML、有不认识的键或不合规则的取值。
    """
    if not path.is_file():
        raise ConfigError(f"找不到配置文件 {path}", "运行 claudex init 写出起步的配置")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(
            f"{path} 不是合法的 TOML：{error}", "按报错的行列改正"
        ) from None
    return _parse(data, path)


# -----------------------------------------------------------------------------


def _dig(document: Mapping[str, object], keys: tuple[str, ...]) -> tuple[bool, object]:
    """沿着 `keys` 往下取值；途中不是映射或者缺键时返回 (False, None)。"""
    current: object = document
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = cast("dict[str, object]", current)[key]
    return True, current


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
        `api-keys` 与 `requests.payload` 之下要合并的项不是列表。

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
    for key, hint in OLD_EXTRA_KEYS.items():
        if key in document:
            raise (root / key).fail("这是网关旧布局的写法", hint)
    api_keys = document.get("api-keys")
    if isinstance(api_keys, list):
        raise (root / "api-keys").fail(
            "值为列表的顶层 api-keys 是旧布局里客户端的 key",
            "v8 写作 access.api-keys，由 claudex 生成，片段里删去；"
            "v8 的 api-keys 是上游来源的分组",
        )
    for keys in RESERVED_EXTRA_PATHS:
        found, _value = _dig(document, keys)
        if found:
            raise _Where(path, keys).fail("这个路径由 claudex 生成，片段里不能写")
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


def load_claude_extra() -> dict[str, object]:
    """读取 `claude.extra.json`，作为启动设置的基底。

    返回
    ----------
    dict[str, object]
        文件的内容；文件不存在或只有空白时为空字典。

    异常
    ----------
    ConfigError
        不是合法的 JSON，或者顶层不是对象。
    """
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
    return cast("dict[str, object]", loaded)
