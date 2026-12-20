"""对模型能力的探测（设计 §11）。

经网关向每个模型发出几个极小的请求，检验四项：能否应答、是否接受工具声明、各推理档位是否
被接受、上游是否接受带图片的请求；“被接受”只说明上游没有报错，不说明上游读到了
图片。一个模型的请求失败时只跳过这个模型，网关不健康时整批中止。档位集合已知的通用来源的模型有网关
的改写规则在，不受支持的档位到不了上游，所以只检验受支持的各档，并在结果里写明。
结果之后给出可以写入 `[models]` 的取值。
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus

from claudex import keys, lineup
from claudex.config import GENERIC_TYPES, Config, gateway_id_for, parse_ref
from claudex.effort import LEVELS, EffortLevel
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.output import ConfigError, GatewayError, UsageError

# 发给模型的请求的超时，单位秒；管理接口照旧用客户端缺省的超时。实测经网关送入约
# 87.6 万 token 的请求，首字用了约 15 秒（2026-12-05），探测的请求小得多
PROBE_TIMEOUT = 120.0
MAX_TOKENS = 32
HTTP_OK = 200
INPUT_SOURCE_TYPES = ("openrouter", "openai")
PROMPT = "Reply with the single word OK."
PROBE_TOOL = {
    "name": "probe_echo",
    "description": "Echo a single word back.",
    "input_schema": {
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
    },
}
# 1×1 像素的 PNG
TINY_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQ"
    "AAAABJRU5ErkJggg=="
)


@dataclass(frozen=True)
class ProbeResult:
    """一个模型的探测结果。

    `reply` 为假时其余各项没有检验：`tools` 与 `image` 为 None，`efforts` 为空。
    `tools` 表示是否接受工具声明，不验证模型是否调用了工具。
    `efforts` 是检验过的档位到是否被接受；`efforts_note` 说明没有检验全部五档的原因。
    `error` 说明失败类别或状态码，不复述应答。`suggestion` 给出配置建议。
    """

    ref: str
    gateway_id: str
    reply: bool
    tools: bool | None = None
    efforts: Mapping[EffortLevel, bool] = field(default_factory=dict)
    efforts_note: str | None = None
    image: bool | None = None
    error: str | None = None
    suggestion: tuple[str, ...] = ()


def _base(gateway_id: str) -> dict[str, object]:
    return {
        "model": gateway_id,
        "max_tokens": MAX_TOKENS,
        "messages": [{"role": "user", "content": PROMPT}],
    }


def _accepted(client: GatewayClient, body: Mapping[str, object], feature: str) -> bool:
    """只有错误明确拒绝本次检验的参数，才能给出否定结论。"""
    status, text = client.messages(body)
    if status == HTTP_OK:
        return True
    if status in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNPROCESSABLE_ENTITY):
        try:
            payload: object = json.loads(text)
        except ValueError:
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict) and error.get("type") == "invalid_request_error":
            message = error.get("message")
            if error.get("param") in (
                feature,
                f"output_config.{feature}",
            ) and error.get("code") in ("unsupported_parameter", "unsupported_value"):
                return False
            if isinstance(message, str) and re.search(
                rf"\b(?:rejected|unsupported|invalid)\s+{feature}\b"
                rf"|\b{feature} (?:is |are )?not supported\b",
                message,
                re.IGNORECASE,
            ):
                return False
    raise GatewayError(
        f"无法判定接口是否接受 {feature}，状态码 {status}；请检查来源和请求参数"
    )


def _suggestion(
    ref: str, source_type: str, efforts: Mapping[EffortLevel, bool], image: bool | None
) -> tuple[str, ...]:
    lines: list[str] = []
    accepted = [level for level in LEVELS if efforts.get(level)]
    if efforts:
        lines.append(f"efforts = {json.dumps(accepted)}")
    if image and source_type in INPUT_SOURCE_TYPES:
        lines.append('input = ["text", "image"]')
    return (f'[models."{ref}"]', *lines) if lines else ()


def _require_healthy(health: GatewayClient, ref: str) -> None:
    """一个模型的请求失败之后检查网关；不健康时整批中止（设计 0.5 1.3 第 2 条）。"""
    if not health.healthy():
        raise GatewayError(
            f"探测 {ref} 的请求失败之后，网关的健康检查未通过，探测已中止",
            "运行 claudex gateway status 查看网关，恢复之后再探测",
        )


def _skipped(error: GatewayError) -> str:
    return f"请求失败：{error.message}；网关仍然健康，已跳过这个模型其余的检验"


def _probe_one(
    client: GatewayClient,
    health: GatewayClient,
    config: Config,
    ref: str,
    found: lineup.Lineup,
) -> ProbeResult:
    """探测一个模型。

    `client` 发给模型的请求（超时 `PROBE_TIMEOUT`），`health` 做健康检查。一个请求
    失败（超时、连接中断、上游报错）之后检查网关：健康就把失败记在这个模型的结果里、
    跳过它其余的检验；不健康就抛 `GatewayError`，整批中止。
    """
    source_name, upstream = parse_ref(ref)
    source = config.sources[source_name]
    # 不可用的模型照样可以探测，元数据取它在不可用记录里的一份（设计 1.1 第 7 条）
    item = found.unusable.get(ref)
    model = item.model if item is not None else found.get(ref)
    gateway_id = model.gateway_id if model else gateway_id_for(source, upstream)
    try:
        status, _text = client.messages(_base(gateway_id))
    except GatewayError as error:
        _require_healthy(health, ref)
        return ProbeResult(ref, gateway_id, reply=False, error=_skipped(error))
    if status != HTTP_OK:
        _require_healthy(health, ref)
        return ProbeResult(
            ref,
            gateway_id,
            reply=False,
            error=f"请求失败，状态码 {status}；请检查来源与网关状态",
        )
    try:
        return _checks(client, ref, gateway_id, model, source.type)
    except GatewayError as error:
        _require_healthy(health, ref)
        return ProbeResult(ref, gateway_id, reply=True, error=_skipped(error))


def _checks(
    client: GatewayClient,
    ref: str,
    gateway_id: str,
    model: lineup.Model | None,
    source_type: str,
) -> ProbeResult:
    """应答正常之后的三项检验：工具调用、各推理档位、带图片的请求。"""
    tools = _accepted(client, {**_base(gateway_id), "tools": [PROBE_TOOL]}, "tools")
    known = model.efforts if model is not None else None
    note = None
    levels: tuple[EffortLevel, ...] = LEVELS
    if known == ():
        levels = ()
        note = (
            "配置里写了 efforts = []，网关不向上游发送档位，因此未检验"
            if source_type in GENERIC_TYPES
            else "配置里写了 efforts = []，因此未检验；不能保证网关省略订阅档位"
        )
    elif known and source_type in GENERIC_TYPES:
        levels = known
        note = (
            "档位集合已知，其余各档已被网关的规则改写，无法到达上游；如需重新检验"
            "全部五档，先在 [models] 里将 efforts 写成全部五档"
        )
    efforts: dict[EffortLevel, bool] = {}
    for level in levels:
        body = {
            **_base(gateway_id),
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": level},
        }
        efforts[level] = _accepted(client, body, "effort")
    image_message = {
        "role": "user",
        "content": [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": TINY_PNG,
                },
            },
            {"type": "text", "text": PROMPT},
        ],
    }
    image = _accepted(
        client, {**_base(gateway_id), "messages": [image_message]}, "image"
    )
    return ProbeResult(
        ref=ref,
        gateway_id=gateway_id,
        reply=True,
        tools=tools,
        efforts=efforts,
        efforts_note=note,
        image=image,
        suggestion=_suggestion(ref, source_type, efforts, image),
    )


def probe(config: Config, refs: Sequence[str]) -> list[ProbeResult]:
    """探测所给的每个模型。

    参数
    ----------
    config : Config
        校验之后的配置。
    refs : Sequence[str]
        模型引用；模型不必是哪个级别的默认，但来源要在配置里。

    异常
    ----------
    UsageError
        引用的写法不正确，或者指向配置里没有的来源。
    GatewayError
        网关拉不起来或者连不上。
    """
    for ref in refs:
        try:
            source_name, _upstream = parse_ref(ref)
        except ConfigError as error:
            raise UsageError(error.message, error.fix) from None
        if source_name not in config.sources:
            raise UsageError(f"引用 {ref!r} 指向配置里没有的来源 {source_name!r}")
    with lineup.catalog_scope():
        running = process.ensure_running(config, lineup.static_metadata(config))
        deadline = process.lineup_deadline(
            running.pid,
            started=running.started,
            rewritten=running.rewritten,
        )
        client_key, management_key = keys.read_client_key(), keys.read_management_key()
        # 管理接口与健康检查用缺省超时，发给模型的请求另用一个客户端。
        health = GatewayClient(config.port, client_key, management_key)
        with lineup.cold_route_scope(
            lambda: process.cold_route_proof(config, running.pid)
        ):
            found = lineup.wait_for_lineup(
                config,
                health,
                deadline=deadline,
                assess=lambda current: lineup.assess_registration(
                    config,
                    current,
                    refs,
                    routing_only=True,
                ),
            )
    client = GatewayClient(
        config.port, client_key, management_key, timeout=PROBE_TIMEOUT
    )
    results: list[ProbeResult] = []
    for ref in refs:
        name, upstream = parse_ref(ref)
        gateway_id = gateway_id_for(config.sources[name], upstream)
        if found.routable is None or gateway_id not in found.routable:
            results.append(
                ProbeResult(ref, gateway_id, False, error="网关未登记目标路由")
            )
        elif problem := (
            "无法核实模型来源：没有已写入的网关配置"
            if found.source_proofs is None
            else found.source_problem(config, ref)
        ):
            results.append(ProbeResult(ref, gateway_id, False, error=problem))
        else:
            results.append(_probe_one(client, health, config, ref, found))
    return results
