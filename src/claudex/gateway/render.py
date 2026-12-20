"""网关配置的生成、与片段的合并、是否重写的判定与写入。

生成的配置使用网关 v8 的布局：监听本机回环与配置的端口，客户端的 key、管理密钥、
OAuth 凭据目录与缓存库由 claudex 写入；每个有可用 key 的通用来源各一个来源项
（缺少 key 或者 key 文件的权限、格式不正确的来源一律略去，内容与所选的 profile
无关），模型
条目的 `thinking.levels` 一律写全五档，推理档位的换算交给 `requests.payload` 的
规则（规则的内容只出自 `effort.rewrites`）。默认启用强制模型前缀与 Codex 公开说明，
片段 `gateway.extra.yaml` 可以显式覆盖。运行中的来源切换无法核实时不写配置。

是否重写按输入判定：生成的文档与 claudex 的版本合成一个摘要，记在状态目录里；摘要
没有变化并且配置文件存在时不写。生成的文档完全由输入决定，所以网关写回的哈希与
标识不引起重写。重写时带入原文件里网关写下的 `server.server-id`，在同一个目录写出
临时文件、按 YAML 回读核对，再改名替换，权限 0600。
"""

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import cast

import yaml

from claudex import __version__, keys, paths
from claudex.config import (
    SUBSCRIPTION_TYPES,
    Config,
    GatewayRoute,
    GatewayRoutes,
    Source,
    gateway_id_for,
    gateway_routes,
    load_gateway_extra,
    parse_ref,
    read_gateway_routes,
)
from claudex.effort import LEVELS, rewrites
from claudex.gateway.client import GatewayClient
from claudex.lineup import StaticMeta, registered_providers
from claudex.output import ConfigError, GatewayError, KeyFileError

CONFIG_VERSION = 8
LISTEN_HOST = "127.0.0.1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
CONFIG_FILE_MODE = 0o600
# 通用来源的类型 → (网关里的分组, 规则的 protocol, 档位在发往上游的请求体里的路径)
_SOURCE_LAYOUT: dict[str, tuple[str, str, str]] = {
    "openrouter": ("openai-compatibility", "openai", "reasoning_effort"),
    "openai": ("openai-compatibility", "openai", "reasoning_effort"),
    "anthropic": ("claude", "claude", "output_config.effort"),
}
# 片段与生成的内容里，片段的项在前、生成的项追加在后的列表
_APPENDED_LISTS = (("api-keys",), ("requests", "payload"))
FAST_HEADER = "X-Claudex-Tier"
FAST_RULE: dict[str, object] = {
    "models": [{"name": "*", "protocol": "codex", "headers": {FAST_HEADER: "fast"}}],
    "params": {"service_tier": "priority"},
}


@dataclass(frozen=True)
class RenderResult:
    """生成的网关配置，以及因为缺少可用的 key 而没有写入的来源。"""

    document: dict[str, object]
    skipped_sources: tuple[str, ...]

    @cached_property
    def digest(self) -> str:
        """生成文档的输入摘要，网关写回的字段不参与。"""
        return _digest(self.document)

    def client(self, port: int) -> GatewayClient:
        """使用本次生成的本机鉴权信息，避免重启后另读一份输入。"""
        access = cast("dict[str, list[str]]", self.document["access"])
        management = cast("dict[str, str]", self.document["management"])
        return GatewayClient(port, access["api-keys"][0], management["secret-key"])

    def __repr__(self) -> str:
        """不写出文档，因为其中有 key。"""
        return f"RenderResult(skipped_sources={self.skipped_sources!r})"


@dataclass(frozen=True)
class SyncResult:
    """`sync` 的结果：这一次是否重写了配置文件，以及没有写入的来源。"""

    rewritten: bool
    skipped_sources: tuple[str, ...]


# -----------------------------------------------------------------------------
# 生成


def _model_entry(
    source: Source, upstream: str, meta: StaticMeta | None, *, with_input: bool
) -> dict[str, object]:
    alias = gateway_id_for(source, upstream).removeprefix(f"{source.name}/")
    entry: dict[str, object] = {"name": upstream, "alias": alias}
    if meta is not None:
        if meta.name is not None:
            entry["display-name"] = meta.name
        if meta.context is not None:
            entry["max-context-length"] = meta.context
        if with_input and meta.input is not None:
            entry["input-modalities"] = list(meta.input)
    entry["thinking"] = {"levels": list(LEVELS)}
    return entry


def _effort_rules(
    source: Source, upstream: str, meta: StaticMeta | None
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """一个模型的改写规则与删去档位的规则。"""
    if meta is None or meta.efforts is None:
        return [], []
    _group, protocol, path = _SOURCE_LAYOUT[source.type]
    name = gateway_id_for(source, upstream)
    if not meta.efforts:
        return [], [
            {"models": [{"name": name, "protocol": protocol}], "params": [path]}
        ]
    overrides: list[dict[str, object]] = [
        {
            "models": [{"name": name, "protocol": protocol, "match": [{path: asked}]}],
            "params": {path: actual},
        }
        for asked, actual in rewrites(meta.efforts).items()
    ]
    return overrides, []


def _generated(
    config: Config, metadata: Mapping[str, StaticMeta]
) -> tuple[dict[str, object], tuple[str, ...]]:
    groups: dict[str, list[dict[str, object]]] = {
        "openai-compatibility": [],
        "claude": [],
    }
    overrides: list[dict[str, object]] = []
    filters: list[dict[str, object]] = []
    skipped: list[str] = []
    for source in config.sources.values():
        if source.type not in _SOURCE_LAYOUT:
            continue
        try:
            key = keys.read_source_key(source.name)
        except KeyFileError:
            # key 文件的权限或格式不正确的来源一律略去，由诊断报告；这次启动用到它时，
            # 启动在生成网关配置之前就已中止（profile 设计 1.4）
            key = None
        if key is None:
            skipped.append(source.name)
            continue
        group, _protocol, _path = _SOURCE_LAYOUT[source.type]
        base_url = (
            OPENROUTER_BASE_URL if source.type == "openrouter" else source.base_url
        )
        models: list[dict[str, object]] = []
        for upstream in source.models or ():
            meta = metadata.get(f"{source.name}/{upstream}")
            models.append(
                _model_entry(
                    source, upstream, meta, with_input=group == "openai-compatibility"
                )
            )
            rule_overrides, rule_filters = _effort_rules(source, upstream, meta)
            overrides.extend(rule_overrides)
            filters.extend(rule_filters)
        groups[group].append(
            {
                "name": source.name,
                "prefix": source.name,
                "base-url": base_url,
                "keys": [{"api-key": key}],
                "models": models,
            }
        )
    overrides.append(FAST_RULE)
    document: dict[str, object] = {
        "config-version": CONFIG_VERSION,
        "server": {
            "host": LISTEN_HOST,
            "port": config.port,
            "kv-store": {"path": str(paths.gateway_kv_file())},
        },
        "access": {"api-keys": [keys.read_client_key()]},
        "management": {"secret-key": keys.read_management_key()},
        "oauth": {"auth-dir": str(paths.auth_dir())},
        "api-keys": dict(groups),
        "requests": {"payload": {"override": overrides, "filter": filters}},
        "routing": {"force-model-prefix": True},
        "client": {"claude": {"show-codex-commentary": True}},
    }
    return document, tuple(skipped)


def _check_source_names(extra: Mapping[str, object], config: Config) -> None:
    """片段的来源项不能与 claudex 的来源同名。"""
    api_keys = extra.get("api-keys")
    if not isinstance(api_keys, dict):
        return
    for group, items in cast("dict[str, object]", api_keys).items():
        if not isinstance(items, list):
            continue
        for index, item in enumerate(cast("list[object]", items)):
            if not isinstance(item, dict):
                continue
            name = cast("dict[str, object]", item).get("name")
            if isinstance(name, str) and name in config.sources:
                raise ConfigError(
                    f"{paths.gateway_extra_file()} 里 api-keys.{group}[{index}] 的 "
                    f"name {name!r} 与 claudex 的来源同名",
                    f"来源 {name} 由 claudex 生成；为片段里的条目改用另一个名字，"
                    "或者删除这个条目",
                )


def _merge(
    extra: Mapping[str, object],
    generated: Mapping[str, object],
    trail: tuple[str, ...] = (),
) -> dict[str, object]:
    """按设计 §4.3 合并：映射逐层合并，指定的列表片段在前，其余的键只取片段的。"""
    result: dict[str, object] = {}
    for key in [*extra, *(k for k in generated if k not in extra)]:
        if key not in generated:
            result[key] = extra[key]
            continue
        if key not in extra:
            result[key] = generated[key]
            continue
        mine, theirs = extra[key], generated[key]
        if isinstance(mine, dict) and isinstance(theirs, dict):
            result[key] = _merge(
                cast("dict[str, object]", mine),
                cast("dict[str, object]", theirs),
                (*trail, key),
            )
        elif (
            trail in _APPENDED_LISTS
            and isinstance(mine, list)
            and isinstance(theirs, list)
        ):
            result[key] = [*cast("list[object]", mine), *cast("list[object]", theirs)]
        else:
            result[key] = mine
    return result


def check_extra(config: Config) -> dict[str, object]:
    """读取并校验 `gateway.extra.yaml`，连同其中与 claudex 的来源同名的项。

    启动在任何网络请求之前调用它（设计 §6.1 第 2 步），结果交给 `render`。

    异常
    ----------
    ConfigError
        片段不合规则，或者其中的来源项与 claudex 的来源同名。
    """
    extra = load_gateway_extra()
    _check_source_names(extra, config)
    return extra


def render(
    config: Config,
    metadata: Mapping[str, StaticMeta],
    *,
    extra: Mapping[str, object] | None = None,
) -> RenderResult:
    """生成网关配置的文档。

    参数
    ----------
    config : Config
        校验之后的配置。
    metadata : Mapping[str, StaticMeta]
        `lineup.static_metadata` 的结果，键是通用来源的模型引用。
    extra : Mapping[str, object] | None
        `check_extra` 校验过的片段；为 None 时在这里读取并校验。

    返回
    ----------
    RenderResult
        合并了片段的完整文档，以及缺少 key 而没有写入的来源。

    异常
    ----------
    ConfigError
        片段不合规则，或者其中的来源项与 claudex 的来源同名。
    KeyFileError
        本机的两枚 key 读不到。来源的 key 文件缺失或者权限、格式不正确时不报错，
        这个来源略去，记进 `skipped_sources`，所以生成的内容与所选的 profile 无关。
    """
    if extra is None:
        extra = check_extra(config)
    generated, skipped = _generated(config, metadata)
    return RenderResult(_merge(extra, generated), skipped)


# -----------------------------------------------------------------------------
# 写入


def _digest(document: Mapping[str, object]) -> str:
    text = json.dumps(
        {"version": __version__, "document": document},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _existing_server_id() -> object:
    """原配置文件里网关写下的 `server.server-id`；没有时为 None。"""
    path = paths.gateway_config_file()
    try:
        loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(loaded, dict):
        return None
    server = cast("dict[str, object]", loaded).get("server")
    if not isinstance(server, dict):
        return None
    return cast("dict[str, object]", server).get("server-id")


def _write_private(path_name: str, text: str) -> None:
    """在状态目录里以临时文件加改名写入，权限 0600；写配置时按 YAML 回读核对。"""
    directory = paths.ensure_private_dir(paths.state_dir())
    target = directory / path_name
    temporary = directory / f".{path_name}.{os.getpid()}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, CONFIG_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), CONFIG_FILE_MODE)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if target == paths.gateway_config_file():
            reread: object = yaml.safe_load(temporary.read_text(encoding="utf-8"))
            if reread != yaml.safe_load(text):
                raise GatewayError(
                    f"网关配置 {temporary} 写入之后回读的内容与生成的内容不一致"
                )
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def is_current(config: Config, metadata: Mapping[str, StaticMeta]) -> bool:
    """生成的网关配置是否与现在的输入一致；只读，不写任何文件。"""
    digest_file = paths.gateway_digest_file()
    if not paths.gateway_config_file().is_file() or not digest_file.is_file():
        return False
    expected = render(config, metadata).digest
    return digest_file.read_text(encoding="utf-8").strip() == expected


def _unsafe_transition() -> GatewayError:
    """在线来源切换没有足够证据时，给出不改变旧网关的处理办法。"""
    return GatewayError(
        "无法核实运行中网关的来源切换，未改写网关配置或摘要",
        "择时运行 claudex gateway restart；重启会中断正在经网关通信的会话",
    )


def _declared_subscription_ids(config: Config) -> set[str]:
    """列出显式声明的订阅 ID，只用于识别潜在冲突，不作为注册证据。"""
    ids = {
        model_id
        for source in config.sources.values()
        if source.type in SUBSCRIPTION_TYPES
        for model_id in source.models or ()
    }
    refs = {
        ref
        for profile in config.profiles.values()
        for ref in (
            profile.main,
            *profile.tiers.values(),
            *(item for item in profile.menu if "/" in item),
        )
    }
    refs.update(config.models)
    for ref in refs:
        source, model_id = parse_ref(ref)
        if config.sources[source].type in SUBSCRIPTION_TYPES:
            ids.add(model_id)
    return ids


def _check_live_transition(
    client: GatewayClient,
    current: GatewayRoutes,
    desired: GatewayRoutes,
    config: Config,
) -> None:
    """拒绝运行中无法区别新旧来源的路由变化。"""
    ids = {
        model_id
        for table in (current, desired)
        for route in table.entries
        for model_id in route.possible_ids(force_prefix=table.force_prefix)
    }
    changes = {
        model_id: (current.owners(model_id), desired.owners(model_id))
        for model_id in ids
        if current.owners(model_id) != desired.owners(model_id)
    }
    if not changes:
        return
    bare = {
        model_id
        for model_id, (old, new) in changes.items()
        if any(model_id in (entry.alias, entry.upstream) for entry in old | new)
    }
    if not bare and not any(
        (old and new) or len(new) > 1 for old, new in changes.values()
    ):
        return
    try:
        live = frozenset(client.models())
        subscriptions = (
            registered_providers(client, client.credentials()) if bare else {}
        )
    except GatewayError:
        raise _unsafe_transition() from None
    possible_subscriptions = (
        subscriptions.keys() | _declared_subscription_ids(config) if bare else set()
    )
    for model_id, (old, new) in changes.items():
        can_change_owner = (
            bool(old and new)
            or bool(new and model_id in live and not old)
            or (model_id in bare and model_id in possible_subscriptions)
        )
        if not can_change_owner:
            continue
        if not _can_observe_prefix_change(
            current, desired, old | new, live, possible_subscriptions
        ):
            raise _unsafe_transition()


def _can_observe_prefix_change(
    current: GatewayRoutes,
    desired: GatewayRoutes,
    affected: frozenset[GatewayRoute],
    live: frozenset[str],
    subscriptions: set[str],
) -> bool:
    """只有前缀切换且同来源的独有见证仍可复查时，允许在线改写。"""
    if (
        current.force_prefix == desired.force_prefix
        or not affected <= current.entries & desired.entries
    ):
        return False
    return all(
        any(
            f"{witness.prefix}/{witness.alias}" in live
            and witness.alias not in subscriptions
            and current.owners(witness.alias)
            == (frozenset() if current.force_prefix else {witness})
            for witness in desired.prefix_witnesses(entry)
        )
        for entry in affected
    )


def sync(
    config: Config,
    metadata: Mapping[str, StaticMeta],
    *,
    extra: Mapping[str, object] | None = None,
    live_client: GatewayClient | None = None,
    before_route_change: Callable[[], None] | None = None,
) -> SyncResult:
    """按输入判定是否重写网关配置，需要时写入。

    参数
    ----------
    config : Config
        校验之后的配置。
    metadata : Mapping[str, StaticMeta]
        `lineup.static_metadata` 的结果。
    extra : Mapping[str, object] | None
        同 `render`。
    live_client : GatewayClient | None
        进程层在网关尚在运行时传入客户端，写入前必须核实路由切换。
    before_route_change : Callable[[], None] | None
        在线路由变更通过核对之后、写入之前调用，用于撤销已有的启动证明。

    返回
    ----------
    SyncResult
        这一次是否重写，以及缺少 key 而没有写入的来源。

    异常
    ----------
    ConfigError、KeyFileError
        同 `render`。
    """
    return apply_config(
        config,
        render(config, metadata, extra=extra),
        live_client=live_client,
        before_route_change=before_route_change,
    )


def apply_config(
    config: Config,
    result: RenderResult,
    *,
    live_client: GatewayClient | None = None,
    before_route_change: Callable[[], None] | None = None,
) -> SyncResult:
    """应用已核实的渲染结果，不重新读取片段或 key。"""
    digest = result.digest
    config_file = paths.gateway_config_file()
    digest_file = paths.gateway_digest_file()
    unchanged = (
        config_file.is_file()
        and digest_file.is_file()
        and digest_file.read_text(encoding="utf-8").strip() == digest
    )
    if unchanged:
        return SyncResult(False, result.skipped_sources)
    document = result.document
    if live_client is not None:
        current = read_gateway_routes()
        if current is None:
            raise _unsafe_transition()
        desired = gateway_routes(document)
        if current != desired:
            _check_live_transition(live_client, current, desired, config)
            if before_route_change is not None:
                before_route_change()
    server_id = _existing_server_id()
    if server_id is not None:
        server = dict(cast("dict[str, object]", document["server"]))
        server["server-id"] = server_id
        document = {**document, "server": server}
    _write_private(config_file.name, yaml.safe_dump(document, sort_keys=False))
    _write_private(digest_file.name, f"{digest}\n")
    return SyncResult(True, result.skipped_sources)
