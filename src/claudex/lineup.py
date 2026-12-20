"""模型的清单与元数据：网关的模型定义、OpenRouter 目录与配置里的例外，带缓存。

在线清单区分路由出现和来源得到核实，使用逐凭据注册与配置型路由的独有见证核对
归属。来源筛选不参与注册证据的取得。每个模型的五项元数据按设计
§5 的次序取第一个有值的：配置里的例外；订阅来源取网关定义、`openrouter` 类来源取
目录；显示名最后退到上游的 id。参考单价与智能指数取自模型对应的同一个目录条目
（设计 1.6）。上下文换算成输入上限，小于 `MIN_INPUT` 或者取不到的模型不可用，
另列在 `Lineup.unusable` 里（0.5 设计 1.1）。订阅定义优先查询本机网关，离线或
请求失败时使用对应通道的缓存；OpenRouter 目录在 24 小时内优先使用缓存，显式
刷新除外。在线取不到目录时仍使用旧缓存。
代码里不带任何静态的模型表。
"""

import fnmatch
import http.client
import json
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast

from claudex import effort, paths, quota
from claudex.config import (
    GENERIC_TYPES,
    SUBSCRIPTION_TYPES,
    Config,
    GatewayRoutes,
    Source,
    gateway_id_for,
    parse_ref,
    read_gateway_routes,
    subscription_candidates,
)
from claudex.effort import EffortLevel
from claudex.gateway.client import GatewayClient
from claudex.output import GatewayError

type Origin = Literal["live", "cache", "none"]
# 输入上限的出处：配置的 context、网关模型定义、OpenRouter 目录，或者取不到
type LimitOrigin = Literal["config", "gateway", "catalog", "none"]
# 不可用的原因：输入上限不足阈值，或者取不到
type UnusableReason = Literal["insufficient", "unknown"]

# claudex 只使用一次请求最多能送入不少于这么多 token 输入的模型（设计 1.1）
MIN_INPUT = 900_000
# Claude Code 在每次请求的 max_tokens 里为回答预留的长度，外部给出的总窗口减去它
# 才是输入上限。Claude Code 2.1.337 实测（2026-12-05）：无法识别的 id 的请求
# `max_tokens` 是 32000，`/model` 行写了 `behavesAs` 的是 128000
RESERVE_DEFAULT = 32_000
RESERVE_BEHAVES = 128_000

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_SECONDS = 24 * 3600
FETCH_TIMEOUT = 10.0
LINEUP_POLL = 0.2
CACHE_FILE_MODE = 0o600
TEXT_ONLY = ["text"]
# 目录缓存里每个条目的分数字段；没有这个字段的缓存是旧格式
CACHE_SCORE_KEY = "intelligence"
type _CatalogData = tuple[dict[str, _CatalogEntry], Origin]
_CATALOG_SCOPE: ContextVar[dict[tuple[bool, bool], _CatalogData] | None] = ContextVar(
    "catalog_scope", default=None
)
_COLD_ROUTE_PROOF: ContextVar[Callable[[], GatewayRoutes | None] | None] = ContextVar(
    "cold_route_proof", default=None
)


@dataclass(frozen=True)
class Price:
    """四项单价，单位是每个 token 的美元；缺失或无效的单价为 None。"""

    input: float | None
    output: float | None
    cache_read: float | None
    cache_write: float | None


@dataclass(frozen=True)
class StaticMeta:
    """不依赖网关的元数据：配置里的例外与 OpenRouter 目录。"""

    name: str | None
    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    input: tuple[str, ...] | None


@dataclass(frozen=True)
class Model:
    """清单里的一个模型。

    `ref` 是模型引用 `<来源名>/<上游 id>`；`gateway_id` 是它在网关里的 id。`context`
    是输入上限，即一次请求最多能送入的输入（设计 1.1）：配置的 `context` 照用，
    网关定义或目录给出的总窗口减去预留；取不到时为 None。`efforts`
    为 None 表示取不到，空元组表示不支持推理档位。`price` 与 `intelligence` 取自
    同一个 OpenRouter 目录条目（设计 1.6）：参考单价，与 OpenRouter 转载的
    Artificial Analysis 智能指数；没有对应的条目或者条目里没有时为 None。
    """

    ref: str
    source: str
    source_type: str
    upstream_id: str
    gateway_id: str
    name: str
    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    price: Price | None
    input: tuple[str, ...] | None
    behaves_as: str | None
    intelligence: int | None = None


@dataclass(frozen=True)
class Unusable:
    """输入上限小于 `MIN_INPUT` 或者取不到、因而不可用的模型（设计 1.1）。

    `model` 是完整的元数据（`model.context` 与 `input_limit` 相同）；`reason` 是
    `insufficient`（不足）或 `unknown`（取不到）；`input_limit` 是换算之后的输入
    上限，取不到时为 None；`origin` 是输入上限的出处，取不到时为 `none`。

    `source_absent` 为真表示取不到的原因是这一次的数据源缺席：订阅来源的网关没有
    运行、只用缓存而缓存里没有这个 id，或者模型定义一份也没有取到；`openrouter` 类
    来源的目录一份也没有取到。这时诊断只作说明（设计 0.5 1.1 第 9 条）；启动时的
    判定不看它。
    """

    model: Model
    reason: UnusableReason
    input_limit: int | None
    origin: LimitOrigin
    source_absent: bool = False


def origin_text(source_type: str, origin: Origin) -> str | None:
    """一个来源的外部数据出自哪里的说法，按来源类型写（设计 0.5 1.6 第 3 条）。

    订阅来源说模型定义，`openrouter` 类来源说目录；`openai`、`anthropic` 类来源
    没有外部数据，为 None。取到时形如“模型定义取自网关”，取不到时形如“模型定义
    未取得，网关与缓存中均没有”；调用方以“来源 X 的”起头。
    """
    if source_type in SUBSCRIPTION_TYPES:
        what, live, after = "模型定义", "网关", "网关"
    elif source_type == "openrouter":
        # 汉字与英文之间加空格
        what, live, after = "目录", " OpenRouter", "OpenRouter "
    else:
        return None
    if origin == "live":
        return f"{what}取自{live}"
    if origin == "cache":
        return f"{what}取自缓存"
    return f"{what}未取得，{after}与缓存中均没有"


_LIMIT_ORIGIN_TEXT: dict[LimitOrigin, str] = {
    "config": "配置的 context",
    "gateway": "网关模型定义的总窗口减去预留",
    "catalog": "OpenRouter 目录的总窗口减去预留",
    "none": "无出处",
}


def unusable_fix(ref: str) -> str:
    """写给使用者的办法：为模型补上 context；调用方另写“或者改用另一个模型”。"""
    return f"在 [models] 里为 {ref} 写 context（一次请求最多能送入的输入）"


def unusable_text(item: Unusable) -> str:
    """不可用的原因与读数，供启动、`models` 与诊断共用的一句话。"""
    if item.reason == "unknown" or item.input_limit is None:
        return (
            "无法取得输入上限：配置里未写 context，网关的模型定义与 OpenRouter "
            "目录中也没有"
        )
    return (
        f"输入上限 {item.input_limit} 小于 {MIN_INPUT}"
        f"（取自{_LIMIT_ORIGIN_TEXT[item.origin]}）"
    )


@dataclass(frozen=True)
class SourceProof:
    """一个运行 ID 的来源判定；证据不足时可标为仍可等候。"""

    owners: frozenset[str]
    unknown: str | None = None
    pending: bool = False
    no_usable_credential: bool = False

    def problem(self, source: str) -> str | None:
        """先核对来源，再核对提供该模型的订阅凭据。"""
        if len(self.owners) > 1:
            return f"模型来源冲突：{'、'.join(sorted(self.owners))} 同时登记"
        if self.unknown is not None:
            return f"无法核实模型来源：{self.unknown}"
        if self.owners != {source}:
            return (
                "模型来源冲突：运行中的登记不属于指定来源"
                if self.owners
                else "无法核实模型来源：没有找到对应登记"
            )
        if self.no_usable_credential:
            return (
                f"来源 {source} 登记了此模型，但没有可用的凭据；请检查该来源的登录状态"
            )
        return None


@dataclass(frozen=True)
class CredentialSnapshot:
    """同轮诊断所需的凭据结果，不将条目写入对象的呈现文本。"""

    files: list[dict[str, object]] | None = field(repr=False)
    error: GatewayError | None = None


@dataclass(frozen=True)
class Lineup:
    """这次启动可以选到的全部模型。

    `origins` 的键是来源名，值是这个来源的外部数据出自哪一层：订阅来源指网关定义，
    `openrouter` 类来源指目录，其余来源没有外部数据，恒为 `none`。`missing` 是配置
    里明确列出、而网关的 `/v1/models` 里没有的模型引用。`unusable` 的键是模型
    引用，收输入上限不足或者取不到的模型；它们不在 `models` 里，也不计入
    `missing`。`routable` 取自本轮 `/v1/models`，离线时为 None；`defined` 以订阅
    通道为键，只收本轮成功读取的定义 id，包含非文本条目。
    """

    models: tuple[Model, ...]
    origins: Mapping[str, Origin]
    missing: tuple[str, ...]
    unusable: Mapping[str, Unusable] = field(default_factory=dict[str, Unusable])
    routable: frozenset[str] | None = None
    defined: Mapping[str, frozenset[str]] = field(
        default_factory=dict[str, frozenset[str]]
    )

    source_proofs: Mapping[str, SourceProof] | None = None
    credentials: CredentialSnapshot | None = field(default=None, repr=False)

    def source_problem(self, config: Config, ref: str) -> str | None:
        """返回模型引用的来源问题；未启用在线核对时不判定。"""
        if self.source_proofs is None:
            return None
        name, upstream = parse_ref(ref)
        proof = self.source_proofs.get(gateway_id_for(config.sources[name], upstream))
        return None if proof is None else proof.problem(name)

    def get(self, ref: str) -> Model | None:
        """按模型引用查找可用的模型；不可用的模型经 `unusable` 取。"""
        return next((model for model in self.models if model.ref == ref), None)

    def by_gateway_id(self, gateway_id: str) -> Model | None:
        """按网关里的 id 查找。"""
        return next((m for m in self.models if m.gateway_id == gateway_id), None)


@dataclass(frozen=True)
class WaitDecision:
    """本轮是否应继续等待，以及不应写入缓存的未齐全通道。"""

    pending: bool
    incomplete_channels: frozenset[str]


@dataclass(frozen=True)
class _CatalogEntry:
    name: str | None
    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    price: Price | None
    intelligence: int | None


@dataclass(frozen=True)
class _Definition:
    model_id: str
    name: str | None
    context: int | None
    efforts: tuple[EffortLevel, ...] | None
    text: bool


# -----------------------------------------------------------------------------
# 通用的小工具


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [item for item in cast("list[object]", value) if isinstance(item, str)]


def _read_json(path: Path) -> dict[str, object] | None:
    """读取一份缓存；不存在或者内容损坏时为 None。"""
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return cast("dict[str, object]", loaded) if isinstance(loaded, dict) else None


def _write_json(path: Path, content: Mapping[str, object]) -> None:
    """以同目录的临时文件加改名写入一份缓存，权限 0600。"""
    directory = paths.ensure_private_dir(path.parent)
    temporary = directory / f".{path.name}.{os.getpid()}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, CACHE_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(content, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _fresh(fetched_at: object, refresh: bool) -> bool:
    if refresh or not isinstance(fetched_at, int | float):
        return False
    return time.time() - fetched_at < CACHE_SECONDS


# -----------------------------------------------------------------------------
# OpenRouter 目录


def _parse_price(value: object) -> Price | None:
    if not isinstance(value, dict):
        return None
    pricing = cast("dict[str, object]", value)

    def number(key: str) -> float | None:
        raw = pricing.get(key)
        if not isinstance(raw, str | int | float) or isinstance(raw, bool):
            return None
        try:
            amount = float(raw)
        except (OverflowError, ValueError):
            return None
        return amount if math.isfinite(amount) and amount >= 0 else None

    units = tuple(
        number(key)
        for key in ("prompt", "completion", "input_cache_read", "input_cache_write")
    )
    if all(unit is None for unit in units):
        return None
    prompt, completion, cache_read, cache_write = units
    return Price(prompt, completion, cache_read, cache_write)


def _intelligence(value: object) -> int | None:
    """`benchmarks.artificial_analysis.intelligence_index`：整数，否则为 None。"""
    if not isinstance(value, dict):
        return None
    group = cast("dict[str, object]", value).get("artificial_analysis")
    if not isinstance(group, dict):
        return None
    return _cached_score(cast("dict[str, object]", group).get("intelligence_index"))


def _parse_catalog(payload: object) -> dict[str, _CatalogEntry]:
    """从目录的应答里只取用得到的字段：名字、上下文长度、档位、四项单价与智能指数。"""
    if not isinstance(payload, dict):
        raise ValueError("顶层不是对象")
    data = cast("dict[str, object]", payload).get("data")
    if not isinstance(data, list):
        raise ValueError("缺少 data 列表")
    result: dict[str, _CatalogEntry] = {}
    for item in cast("list[object]", data):
        if not isinstance(item, dict):
            continue
        entry = cast("dict[str, object]", item)
        model_id = entry.get("id")
        if not isinstance(model_id, str):
            continue
        reasoning = entry.get("reasoning")
        efforts = None
        if isinstance(reasoning, dict):
            supported = cast("dict[str, object]", reasoning).get("supported_efforts")
            efforts = effort.normalize(_string_list(supported))
        result[model_id] = _CatalogEntry(
            name=_text(entry.get("name")),
            context=_positive_int(entry.get("context_length")),
            efforts=efforts,
            price=_parse_price(entry.get("pricing")),
            intelligence=_intelligence(entry.get("benchmarks")),
        )
    return result


def _catalog_to_json(entries: Mapping[str, _CatalogEntry]) -> dict[str, object]:
    def price(value: Price | None) -> object:
        if value is None:
            return None
        return {
            "input": value.input,
            "output": value.output,
            "cache_read": value.cache_read,
            "cache_write": value.cache_write,
        }

    return {
        model_id: {
            "name": entry.name,
            "context": entry.context,
            "efforts": None if entry.efforts is None else list(entry.efforts),
            "price": price(entry.price),
            CACHE_SCORE_KEY: entry.intelligence,
        }
        for model_id, entry in entries.items()
    }


def _has_scores(stored: Mapping[str, object]) -> bool:
    """缓存是不是带分数的格式：每个条目都有分数字段（取值可以是 null）。"""
    models = stored.get("models")
    if not isinstance(models, dict):
        return False
    return all(
        isinstance(item, dict) and CACHE_SCORE_KEY in item
        for item in cast("dict[str, object]", models).values()
    )


def _catalog_from_cache(stored: Mapping[str, object]) -> dict[str, _CatalogEntry]:
    models = stored.get("models")
    if not isinstance(models, dict):
        return {}
    result: dict[str, _CatalogEntry] = {}
    for model_id, raw in cast("dict[str, object]", models).items():
        if not isinstance(raw, dict):
            continue
        item = cast("dict[str, object]", raw)
        price_raw = item.get("price")
        price = None
        if isinstance(price_raw, dict):
            p = cast("dict[str, object]", price_raw)
            price = _parse_price(
                {
                    "prompt": p.get("input"),
                    "completion": p.get("output"),
                    "input_cache_read": p.get("cache_read"),
                    "input_cache_write": p.get("cache_write"),
                }
            )
        result[model_id] = _CatalogEntry(
            name=_text(item.get("name")),
            context=_positive_int(item.get("context")),
            efforts=effort.normalize(_string_list(item.get("efforts"))),
            price=price,
            intelligence=_cached_score(item.get(CACHE_SCORE_KEY)),
        )
    return result


def _cached_score(value: object) -> int | None:
    """分数只认整数，`null` 与其他类型都当作没有分数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _fetch_catalog() -> dict[str, _CatalogEntry]:
    """在线取得目录；失败时抛 `GatewayError`（只在本模块内部捕获）。"""
    url = OPENROUTER_MODELS_URL
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT) as response:
            return _parse_catalog(json.loads(response.read()))
    except urllib.error.HTTPError as error:
        error.close()
        raise GatewayError(
            f"无法取得 OpenRouter 目录 {url}：状态码 {error.code}"
        ) from None
    except (
        urllib.error.URLError,
        OSError,
        ValueError,
        http.client.IncompleteRead,
    ) as error:
        raise GatewayError(f"无法取得 OpenRouter 目录 {url}：{error}") from None


def _catalog(refresh: bool, *, readonly: bool = False) -> _CatalogData:
    """同一命令以同一种读取方式复用一次目录结果，包括无结果。"""
    scope = _CATALOG_SCOPE.get()
    if scope is None:
        return _load_catalog(refresh, readonly=readonly)
    key = (refresh, readonly)
    if key not in scope:
        scope[key] = _load_catalog(refresh, readonly=readonly)
    return scope[key]


def _load_catalog(refresh: bool, *, readonly: bool) -> _CatalogData:
    """OpenRouter 目录：新鲜的缓存、在线取得、旧的缓存、没有数据，依次退。

    `readonly` 为真时不在线取，也不写缓存，缓存不论新旧都用。没有分数字段的旧格式
    缓存当作过期：在线取不到时仍然使用，只是没有分数（设计 1.6）。
    """
    path = paths.openrouter_cache_file()
    stored = _read_json(path)
    if stored is not None and (
        readonly or (_has_scores(stored) and _fresh(stored.get("fetched_at"), refresh))
    ):
        return _catalog_from_cache(stored), "cache"
    if readonly:
        return {}, "none"
    try:
        entries = _fetch_catalog()
    except GatewayError:
        if stored is not None:
            return _catalog_from_cache(stored), "cache"
        return {}, "none"
    _write_json(path, {"fetched_at": time.time(), "models": _catalog_to_json(entries)})
    return entries, "live"


def _needs_catalog(config: Config) -> bool:
    has_openrouter = any(s.type == "openrouter" for s in config.sources.values())
    has_catalog = any(m.catalog is not None for m in config.models.values())
    return has_openrouter or has_catalog


def _catalog_key(upstream_id: str) -> str:
    """`openrouter` 类模型的计价条目：去掉 `:` 之后的变体后缀。"""
    return upstream_id.split(":", 1)[0]


# -----------------------------------------------------------------------------
# 网关的模型定义


def _parse_definition(raw: Mapping[str, object]) -> _Definition | None:
    model_id = raw.get("id")
    if not isinstance(model_id, str):
        return None
    thinking = raw.get("thinking")
    efforts = None
    if isinstance(thinking, dict):
        levels = cast("dict[str, object]", thinking).get("levels")
        efforts = effort.normalize(_string_list(levels))
    return _Definition(
        model_id=model_id,
        name=_text(raw.get("display_name")),
        context=_positive_int(raw.get("context_length")),
        efforts=efforts,
        text=raw.get("supportedOutputModalities") == TEXT_ONLY,
    )


def _definition_to_json(item: _Definition) -> dict[str, object]:
    return {
        "id": item.model_id,
        "name": item.name,
        "context": item.context,
        "efforts": None if item.efforts is None else list(item.efforts),
        "text": item.text,
    }


def _definition_from_cache(raw: Mapping[str, object]) -> _Definition | None:
    model_id = raw.get("id")
    if not isinstance(model_id, str):
        return None
    return _Definition(
        model_id=model_id,
        name=_text(raw.get("name")),
        context=_positive_int(raw.get("context")),
        efforts=effort.normalize(_string_list(raw.get("efforts"))),
        text=raw.get("text") is True,
    )


def cached_definition_ids() -> dict[str, frozenset[str]]:
    """网关模型定义的缓存里，各订阅通道有哪些模型 id；只读缓存，不访问网络。

    返回
    ----------
    dict[str, frozenset[str]]
        键是通道（订阅来源的类型），值是这个通道缓存过的文本模型的 id（与清单只取
        文本模型同一口径）；没有缓存、缓存损坏或者某个通道没有缓存时，相应的键不
        出现。

    说明
    ----------
    供启动在网络请求之前把订阅来源的网关 id 换成模型引用（设计 1.5）：订阅来源的
    网关 id 就是上游 id，只有定义里确实出现在某个通道的 id 才算这个通道的。缓存
    不论新旧都用。
    """
    stored = _read_json(paths.definitions_cache_file()) or {}
    channels = stored.get("channels")
    if not isinstance(channels, dict):
        return {}
    result: dict[str, frozenset[str]] = {}
    for channel, entry in cast("dict[str, object]", channels).items():
        if not isinstance(entry, dict):
            continue
        models = cast("dict[str, object]", entry).get("models")
        if not isinstance(models, list):
            continue
        result[channel] = frozenset(
            item.model_id
            for raw in cast("list[object]", models)
            if isinstance(raw, dict)
            and (item := _definition_from_cache(cast("dict[str, object]", raw)))
            is not None
            and item.text
        )
    return result


def _cached_channels() -> dict[str, object]:
    """读取订阅定义的缓存容器，保留本次未查询的通道。"""
    stored = _read_json(paths.definitions_cache_file()) or {}
    channels = stored.get("channels")
    return cast("dict[str, object]", channels) if isinstance(channels, dict) else {}


def _cached_items(entry: object) -> list[_Definition] | None:
    """读出单通道的已缓存定义；区分有效空列表和没有有效缓存。"""
    models = (
        cast("dict[str, object]", entry).get("models")
        if isinstance(entry, dict)
        else None
    )
    if not isinstance(models, list):
        return None
    return [
        item
        for raw in cast("list[object]", models)
        if isinstance(raw, dict)
        and (item := _definition_from_cache(cast("dict[str, object]", raw))) is not None
    ]


def _definitions(
    channels: list[str],
    client: GatewayClient | None,
    cached: Mapping[str, object],
    failed: set[str],
) -> dict[str, tuple[list[_Definition], Origin]]:
    """按通道查询在线定义；请求失败时在本次查询余下轮次只使用缓存。"""
    result: dict[str, tuple[list[_Definition], Origin]] = {}
    for channel in channels:
        raws = None
        if client is not None and channel not in failed:
            try:
                raws = client.model_definitions(channel)
            except GatewayError:
                failed.add(channel)
        if raws is not None:
            live = [d for d in map(_parse_definition, raws) if d is not None]
            result[channel] = (live, "live")
            continue
        items = _cached_items(cached.get(channel))
        result[channel] = ([], "none") if items is None else (items, "cache")
    return result


def _save_definitions(
    cached: Mapping[str, object],
    definitions: Mapping[str, tuple[list[_Definition], Origin]],
    found: Lineup,
    decision: WaitDecision,
    *,
    starting: bool,
) -> None:
    """只保存完整的在线通道，早期的成功应答可以用于清单而不改写缓存。"""
    updated = dict(cached)
    for channel, (items, origin) in definitions.items():
        if origin != "live":
            continue
        if starting:
            old = _cached_items(cached.get(channel)) or []
            still_routed = {item.model_id for item in old} & (
                found.routable or frozenset()
            )
            if (
                not items
                or channel in decision.incomplete_channels
                or still_routed - found.defined[channel]
            ):
                continue
        models = [_definition_to_json(item) for item in items]
        entry = cached.get(channel)
        if (
            isinstance(entry, dict)
            and cast("dict[str, object]", entry).get("models") == models
        ):
            continue
        updated[channel] = {"fetched_at": time.time(), "models": models}
    if updated != cached:
        _write_json(paths.definitions_cache_file(), {"channels": updated})


# -----------------------------------------------------------------------------
# 清单与元数据


def _generic_refs(config: Config) -> list[tuple[Source, str]]:
    return [
        (source, upstream)
        for source in config.sources.values()
        if source.type in GENERIC_TYPES
        for upstream in source.models or ()
    ]


def _static(
    config: Config, source: Source, upstream: str, catalog: Mapping[str, _CatalogEntry]
) -> StaticMeta:
    override = config.models.get(f"{source.name}/{upstream}")
    entry = catalog.get(_catalog_key(upstream)) if source.type == "openrouter" else None
    name = override.name if override and override.name else None
    context = override.context if override and override.context else None
    efforts = override.efforts if override and override.efforts is not None else None
    if entry is not None:
        name = name or entry.name
        context = context or entry.context
        if efforts is None:
            efforts = entry.efforts
    return StaticMeta(
        name=name,
        context=context,
        efforts=efforts,
        input=override.input if override else None,
    )


@contextmanager
def catalog_scope() -> Generator[None]:
    """在一个命令的配置生成和清单查询之间共享同一次目录读取。"""
    token = _CATALOG_SCOPE.set({})
    try:
        yield
    finally:
        _CATALOG_SCOPE.reset(token)


@contextmanager
def cold_route_scope(read_proof: Callable[[], GatewayRoutes | None]) -> Generator[None]:
    """每轮重新读取启动证据，避免在线改写撤销证据后继续使用旧证明。"""
    token = _COLD_ROUTE_PROOF.set(read_proof)
    try:
        yield
    finally:
        _COLD_ROUTE_PROOF.reset(token)


def static_metadata(
    config: Config, *, refresh: bool = False, readonly: bool = False
) -> Mapping[str, StaticMeta]:
    """不依赖网关的元数据，供网关配置的生成在网关运行之前调用。

    参数
    ----------
    config : Config
        校验之后的配置。
    refresh : bool
        为真时不论缓存是否新鲜都在线取一次 OpenRouter 目录。
    readonly : bool
        为真时 OpenRouter 目录只用缓存（不论新旧），不在线取，也不写缓存；供不带
        `--fix` 的诊断使用。

    返回
    ----------
    Mapping[str, StaticMeta]
        键是通用来源的每个模型引用。
    """
    catalog, _origin = (
        _catalog(refresh, readonly=readonly) if _needs_catalog(config) else ({}, "none")
    )
    return {
        f"{source.name}/{upstream}": _static(config, source, upstream, catalog)
        for source, upstream in _generic_refs(config)
    }


def _candidates(source: Source, definitions: list[_Definition]) -> list[str]:
    """一个来源选中的上游 id，按配置或定义里的次序。"""
    if source.models is not None:
        return list(source.models)
    texts = [item.model_id for item in definitions if item.text]
    return [
        model_id
        for model_id in texts
        if not any(fnmatch.fnmatchcase(model_id, pattern) for pattern in source.exclude)
    ]


def _catalog_entry(
    config: Config, source: Source, upstream: str, catalog: Mapping[str, _CatalogEntry]
) -> _CatalogEntry | None:
    """模型对应的目录条目（设计 1.6）：写了 `catalog` 就取它；`openrouter` 类来源取
    上游 id 去掉变体后缀；其余来源没有条目。参考单价与分数都取自这个条目。
    """
    override = config.models.get(f"{source.name}/{upstream}")
    if override is not None and override.catalog is not None:
        key: str | None = override.catalog
    elif source.type == "openrouter":
        key = _catalog_key(upstream)
    else:
        key = None
    return catalog.get(key) if key is not None else None


def _catalog_name(entry: _CatalogEntry | None) -> str | None:
    """目录条目的名字去掉开头的“<厂商>: ”；没有条目或者条目没有名字时为 None。"""
    if entry is None or entry.name is None:
        return None
    _vendor, separator, rest = entry.name.partition(": ")
    return rest if separator and rest else entry.name


def _display_name(
    config: Config,
    ref: str,
    entry: _CatalogEntry | None,
    defined: str | None,
    upstream: str,
) -> str:
    """显示名的取值次序（设计 0.5 1.5）：配置的 `name`；模型对应的目录条目（经
    `catalog` 或 `openrouter` 类来源自身的条目，与参考单价同一个）的名字去掉厂商
    前缀；网关模型定义的名字；上游 id。"""
    override = config.models.get(ref)
    if override is not None and override.name:
        return override.name
    return _catalog_name(entry) or defined or upstream


def _input_limit(
    config: Config, ref: str, total: int | None, total_origin: LimitOrigin
) -> tuple[int | None, LimitOrigin]:
    """输入上限与出处（设计 1.1 取值第 1、2 条）。

    配置的 `context` 是输入上限，照用；否则外部给出的总窗口 `total` 减去预留：写了
    `behaves_as` 时 `RESERVE_BEHAVES`，否则 `RESERVE_DEFAULT`；减出负数时记为 0。
    厂商报的回答上限不参与。两处都没有时为 (None, "none")。
    """
    override = config.models.get(ref)
    if override is not None and override.context:
        return override.context, "config"
    if total is None:
        return None, "none"
    reserve = (
        RESERVE_BEHAVES
        if override is not None and override.behaves_as
        else RESERVE_DEFAULT
    )
    return max(total - reserve, 0), total_origin


def _subscription_model(
    config: Config,
    source: Source,
    upstream: str,
    found: _Definition | None,
    catalog: Mapping[str, _CatalogEntry],
) -> tuple[Model, LimitOrigin]:
    """订阅来源的一个模型与输入上限的出处：元数据取配置的例外，其次模型定义；
    计价条目同通用来源，目录不提供上下文。"""
    ref = f"{source.name}/{upstream}"
    override = config.models.get(ref)
    efforts = override.efforts if override and override.efforts is not None else None
    if found is not None and efforts is None:
        efforts = found.efforts
    context, origin = _input_limit(
        config, ref, found.context if found is not None else None, "gateway"
    )
    entry = _catalog_entry(config, source, upstream, catalog)
    model = Model(
        ref=ref,
        source=source.name,
        source_type=source.type,
        upstream_id=upstream,
        gateway_id=gateway_id_for(source, upstream),
        name=_display_name(
            config, ref, entry, found.name if found is not None else None, upstream
        ),
        context=context,
        efforts=efforts,
        price=entry.price if entry is not None else None,
        input=override.input if override else None,
        behaves_as=override.behaves_as if override else None,
        intelligence=entry.intelligence if entry is not None else None,
    )
    return model, origin


def _generic_model(
    config: Config,
    source: Source,
    upstream: str,
    catalog: Mapping[str, _CatalogEntry],
) -> tuple[Model, LimitOrigin]:
    """通用来源的一个模型与输入上限的出处。

    总窗口只取 `openrouter` 类来源自身的目录条目；`openai`、`anthropic` 类来源没有
    外部数据，写了 `catalog` 也不从目录取上下文（设计 1.1 取值第 3 条）。
    """
    ref = f"{source.name}/{upstream}"
    meta = _static(config, source, upstream, catalog)
    override = config.models.get(ref)
    own = catalog.get(_catalog_key(upstream)) if source.type == "openrouter" else None
    context, origin = _input_limit(
        config, ref, own.context if own is not None else None, "catalog"
    )
    entry = _catalog_entry(config, source, upstream, catalog)
    model = Model(
        ref=ref,
        source=source.name,
        source_type=source.type,
        upstream_id=upstream,
        gateway_id=gateway_id_for(source, upstream),
        name=_display_name(config, ref, entry, None, upstream),
        context=context,
        efforts=meta.efforts,
        price=entry.price if entry is not None else None,
        input=meta.input,
        behaves_as=override.behaves_as if override else None,
        intelligence=entry.intelligence if entry is not None else None,
    )
    return model, origin


def _unusable(
    model: Model, origin: LimitOrigin, *, source_absent: bool
) -> Unusable | None:
    """输入上限取不到或者小于 `MIN_INPUT` 时的记录；达标时为 None。

    `source_absent` 只对取不到的情形有意义，见 `Unusable`。
    """
    if model.context is None:
        return Unusable(model, "unknown", None, "none", source_absent=source_absent)
    if model.context < MIN_INPUT:
        return Unusable(model, "insufficient", model.context, origin)
    return None


def build_lineup(
    config: Config,
    client: GatewayClient | None,
    *,
    refresh: bool = False,
    readonly: bool = False,
) -> Lineup:
    """取得这次启动的清单与全部元数据。

    参数
    ----------
    config : Config
        校验之后的配置。
    client : GatewayClient | None
        网关的客户端；为 None 时订阅定义只用缓存，不与 `/v1/models` 求交。
    refresh : bool
        为真时忽略 OpenRouter 目录的有效期，除只读模式外在线取一次。
    readonly : bool
        为真时不写任何缓存：OpenRouter 目录只用缓存（不论新旧），不在线取；模型
        定义照常向网关查询，查到的不写入缓存。供不带 `--fix` 的诊断使用。

    返回
    ----------
    Lineup
        清单，次序是配置里来源的次序，来源之内按配置或定义里的次序。

    异常
    ----------
    GatewayError
        `client` 不为 None 而 `/v1/models` 取不到。模型定义与目录取不到不是错误。
    """
    return wait_for_lineup(
        config,
        client,
        deadline=None,
        assess=lambda _: WaitDecision(False, frozenset()),
        refresh=refresh,
        readonly=readonly,
    )


@dataclass(frozen=True, slots=True)
class Registration:
    """同轮各模型的凭据可用性，以及至少有一份凭据尚无注册的提供方。"""

    providers: dict[str, dict[str, bool]]
    empty_providers: frozenset[str]


def registered_providers(
    client: GatewayClient, files: Iterable[Mapping[str, object]]
) -> Registration:
    """按模型 ID 和提供方汇总注册，值表示是否至少有一份可用凭据。

    需要重新登录的凭据若仍有注册，仍参与同名冲突和在线路由变更的判断。
    """
    providers: dict[str, dict[str, bool]] = {}
    empty: set[str] = set()
    for entry in files:
        state = quota.credential_state(entry)
        if state == "disabled":
            continue
        provider = entry.get("provider")
        filename = entry.get("name")
        name = filename if isinstance(filename, str) and filename else entry.get("id")
        if (
            not isinstance(provider, str)
            or not provider
            or not isinstance(name, str)
            or not name
        ):
            raise GatewayError("无法核实网关的凭据注册：凭据清单缺少提供方或注册标识")
        ids = client.registered_model_ids(name)
        if not ids:
            empty.add(provider)
        for model_id in ids:
            owners = providers.setdefault(model_id, {})
            owners[provider] = state in quota.USABLE_STATES or owners.get(
                provider, False
            )
    return Registration(providers, frozenset(empty))


def _proof_for_model(
    model_id: str,
    routes: frozenset[str],
    table: GatewayRoutes,
    registration: Registration | None,
    subscription_names: Mapping[str, str],
    *,
    cold_loaded: bool,
    candidates: Mapping[str, set[str]],
) -> SourceProof:
    """同名线索决定是否还缺证据，只有实际登记能证明订阅归属。"""
    configured = table.owners(model_id)
    names = {entry.source or "额外配置" for entry in configured}
    if len(configured) > 1 and len(names) == 1:
        return SourceProof(frozenset(), "多个配置条目匹配同一模型 ID，存在来源冲突")
    if registration is None:
        return SourceProof(frozenset(names), "未能读取逐凭据注册")
    registered = registration.providers.get(model_id, {})
    names.update(
        subscription_names.get(provider, f"订阅通道 {provider}")
        for provider in registered
    )
    owners = frozenset(names)
    if len(owners) > 1:
        return SourceProof(owners)
    empty = registration.empty_providers
    if empty and (empty - registered.keys()) & candidates.get(model_id, set()):
        return SourceProof(owners, "同名订阅候选的注册清单为空", pending=True)
    unresolved = [
        entry
        for entry in table.shadowing.get(model_id, ())
        if not (cold_loaded and f"{entry.prefix}/{entry.alias}" in routes)
        and not table.prefix_is_observed(entry, routes)
    ]
    if unresolved:
        pending = all(table.prefix_witnesses(entry) for entry in unresolved)
        return SourceProof(owners, "未确认同来源的裸路由已经消失", pending)
    # 凭据可以自带别名。没有同名线索时，窗口到期后仍按本轮实际注册判断。
    usable = {provider for provider, ready in registered.items() if ready}
    return SourceProof(
        owners,
        pending=bool(empty - usable),
        no_usable_credential=bool(registered) and not usable,
    )


def _verify_sources(
    config: Config,
    found: Lineup,
    table: GatewayRoutes,
    registration: Registration | None,
    credentials: CredentialSnapshot,
) -> Lineup:
    """在外层按网关 ID 证明归属，显示过滤不参与证据的取得。"""
    assert found.routable is not None
    names = {
        source.type: source.name
        for source in config.sources.values()
        if source.type in SUBSCRIPTION_TYPES
    }
    candidates: dict[str, set[str]] = {}
    if registration and registration.empty_providers:
        candidates = subscription_candidates(config, table)
        for provider in registration.empty_providers:
            for model_id in found.defined.get(provider, ()):
                candidates.setdefault(model_id, set()).add(provider)
    read_proof = _COLD_ROUTE_PROOF.get()
    cold_loaded = read_proof is not None and read_proof() == table
    proofs = {
        model_id: _proof_for_model(
            model_id,
            found.routable,
            table,
            registration,
            names,
            cold_loaded=cold_loaded,
            candidates=candidates,
        )
        for model_id in found.routable
    }
    # 保留已知的输入上限问题，不能因来源尚未核实而丢掉停止等待的依据。
    return replace(
        found,
        source_proofs=proofs,
        credentials=credentials,
        models=tuple(
            model
            for model in found.models
            if not proofs[model.gateway_id].problem(model.source)
        ),
    )


def _registration_snapshot(
    client: GatewayClient,
) -> tuple[CredentialSnapshot, Registration | None]:
    """注册读取失败时仍保留已经取得的凭据清单，供诊断使用。"""
    try:
        files = client.credentials()
    except GatewayError as error:
        return CredentialSnapshot(None, error), None
    snapshot = CredentialSnapshot(files)
    try:
        return snapshot, registered_providers(client, files)
    except GatewayError:
        return snapshot, None


def assess_registration(
    config: Config, found: Lineup, refs: Iterable[str], *, routing_only: bool = False
) -> WaitDecision:
    """判断指定模型的路由与定义是否齐全；探测只等待路由，不判断输入上限。"""
    pending = False
    incomplete: set[str] = set()
    if found.routable is None:
        return WaitDecision(False, frozenset())
    for ref in refs:
        name, upstream = parse_ref(ref)
        source = config.sources[name]
        model_id = gateway_id_for(source, upstream)
        routed = model_id in found.routable
        live_ids = found.defined.get(source.type)
        missing_definition = live_ids is not None and upstream not in live_ids
        if missing_definition:
            incomplete.add(source.type)
        proof = (found.source_proofs or {}).get(model_id)
        if not routing_only:
            item = found.unusable.get(ref)
            if item is not None and (
                item.reason == "insufficient" or not missing_definition
            ):
                continue
        if proof is not None:
            pending |= proof.pending
            if proof.problem(name):
                continue
        pending |= not routed or (not routing_only and missing_definition)
    return WaitDecision(pending, frozenset(incomplete))


def wait_for_lineup(
    config: Config,
    client: GatewayClient | None,
    *,
    deadline: float | None,
    assess: Callable[[Lineup], WaitDecision],
    refresh: bool = False,
    readonly: bool = False,
) -> Lineup:
    """复查本机路由与定义，直至本轮满足 `assess` 或到达单调时钟截止点。

    每轮只判定一次，OpenRouter 目录在整次查询中只取得一次。给定启动截止点时，
    即使首轮即可返回或截止时仍未齐全，也不以不完整的应答覆盖缓存。
    """
    channels = [s.type for s in config.sources.values() if s.type in SUBSCRIPTION_TYPES]
    catalog, catalog_origin = (
        _catalog(refresh, readonly=readonly)
        if _needs_catalog(config)
        else ({}, cast("Origin", "none"))
    )
    failed_channels: set[str] = set()
    table = read_gateway_routes() if client is not None else None
    failed_snapshot: CredentialSnapshot | None = None
    while True:
        routable = frozenset(client.models()) if client is not None else None
        cached = _cached_channels() if channels else {}
        definitions = _definitions(channels, client, cached, failed_channels)
        found = _assemble_lineup(config, definitions, catalog, catalog_origin, routable)
        if client is not None and table is not None:
            if failed_snapshot is None:
                credentials, registration = _registration_snapshot(client)
                if registration is None:
                    failed_snapshot = credentials
            else:
                credentials, registration = failed_snapshot, None
            found = _verify_sources(config, found, table, registration, credentials)
        elif routable is not None and _COLD_ROUTE_PROOF.get() is not None:
            # 在线命令要求核实来源，不能退回只组装元数据的候选清单。
            unknown = SourceProof(
                frozenset(), "无法读取网关配置，请运行 claudex doctor"
            )
            found = replace(
                found, models=(), source_proofs=dict.fromkeys(routable, unknown)
            )
        decision = assess(found)
        if not readonly:
            _save_definitions(
                cached, definitions, found, decision, starting=deadline is not None
            )
        if not decision.pending or deadline is None or client is None:
            return found
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return found
        time.sleep(min(LINEUP_POLL, remaining))
        if time.monotonic() >= deadline:
            return found


def _assemble_lineup(
    config: Config,
    definitions: Mapping[str, tuple[list[_Definition], Origin]],
    catalog: Mapping[str, _CatalogEntry],
    catalog_origin: Origin,
    routable: frozenset[str] | None,
) -> Lineup:
    """在同一轮路由和定义上应用来源筛选与模型元数据。"""
    models: list[Model] = []
    missing: list[str] = []
    unusable: dict[str, Unusable] = {}
    origins: dict[str, Origin] = {}
    for source in config.sources.values():
        if source.type in SUBSCRIPTION_TYPES:
            items, origin = definitions[source.type]
            by_id = {item.model_id: item for item in items}
            built = [
                _subscription_model(
                    config, source, upstream, by_id.get(upstream), catalog
                )
                for upstream in _candidates(source, items)
            ]
        else:
            origin = catalog_origin if source.type == "openrouter" else "none"
            by_id = {}
            built = [
                _generic_model(config, source, upstream, catalog)
                for upstream in source.models or ()
            ]
        origins[source.name] = origin
        for model, limit_origin in built:
            routed = routable is None or model.gateway_id in routable
            if source.type in SUBSCRIPTION_TYPES:
                absent = model.upstream_id not in by_id and (
                    routable is None or origin == "none"
                )
            else:
                absent = source.type == "openrouter" and origin == "none"
            item = _unusable(model, limit_origin, source_absent=absent)
            # 配置列出而网关里没有的模型：通用来源与读到了不足的上限的，记为不可用
            # （不依赖网关就能判定，启动不为它等待）；订阅来源既没有定义也不在网关
            # 里的，记为不在网关的清单里
            settled = item is not None and (
                routed or item.reason == "insufficient" or source.type in GENERIC_TYPES
            )
            if item is not None:
                if settled and (
                    routed or source.models is not None or item.reason == "insufficient"
                ):
                    unusable[model.ref] = item
                elif source.models is not None:
                    missing.append(model.ref)
            elif routed:
                models.append(model)
            elif source.models is not None:
                missing.append(model.ref)
    defined = {
        channel: frozenset(item.model_id for item in items)
        for channel, (items, origin) in definitions.items()
        if origin == "live"
    }
    return Lineup(tuple(models), origins, tuple(missing), unusable, routable, defined)
