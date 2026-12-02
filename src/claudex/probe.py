"""对模型能力的探测（设计 §11）。

经网关向每个模型发出几个极小的请求，检验四项：能否应答、工具调用、各推理档位是否
被接受、图片输入；“被接受”只说明上游没有报错。档位集合已知的通用来源的模型有网关
的改写规则在，不受支持的档位到不了上游，所以只检验受支持的各档，并在结果里写明。
结果之后给出可以写进 `[models]` 的取值。
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from claudex import keys, lineup
from claudex.config import GENERIC_TYPES, Config, parse_ref
from claudex.effort import LEVELS, EffortLevel
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.output import ConfigError, UsageError

MAX_TOKENS = 32
HTTP_OK = 200
ERROR_TEXT_LIMIT = 200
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
    `efforts` 是检验过的档位到是否被接受；`efforts_note` 说明没有检验全部五档的原因。
    `error` 是应答失败时的状态码与上游的消息；`suggestion` 是可以写进配置的几行。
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


def _error_text(status: int, text: str) -> str:
    message = text
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError:
        loaded = None
    if isinstance(loaded, dict):
        error = cast("dict[str, object]", loaded).get("error")
        if isinstance(error, dict):
            message = str(cast("dict[str, object]", error).get("message", text))
        elif isinstance(error, str):
            message = error
    return f"状态码 {status}：{message[:ERROR_TEXT_LIMIT]}"


def _accepted(client: GatewayClient, body: Mapping[str, object]) -> bool:
    status, _text = client.messages(body)
    return status == HTTP_OK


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


def _probe_one(
    client: GatewayClient, config: Config, ref: str, found: lineup.Lineup
) -> ProbeResult:
    source_name, upstream = parse_ref(ref)
    source = config.sources[source_name]
    model = found.get(ref)
    gateway_id = model.gateway_id if model else lineup.gateway_id_for(source, upstream)
    status, text = client.messages(_base(gateway_id))
    if status != HTTP_OK:
        return ProbeResult(
            ref, gateway_id, reply=False, error=_error_text(status, text)
        )
    tools = _accepted(client, {**_base(gateway_id), "tools": [PROBE_TOOL]})
    known = model.efforts if model is not None else None
    note = None
    levels: tuple[EffortLevel, ...] = LEVELS
    if known == ():
        levels, note = (), "配置里写了 efforts = []，网关不向上游发送档位，没有检验"
    elif known and source.type in GENERIC_TYPES:
        levels = known
        note = (
            "档位集合已知，其余各档已被网关的规则改写、到不了上游；要重新检验全部五档，"
            "先在 [models] 里把 efforts 写成全部五档"
        )
    efforts: dict[EffortLevel, bool] = {}
    for level in levels:
        body = {
            **_base(gateway_id),
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": level},
        }
        efforts[level] = _accepted(client, body)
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
    image = _accepted(client, {**_base(gateway_id), "messages": [image_message]})
    return ProbeResult(
        ref=ref,
        gateway_id=gateway_id,
        reply=True,
        tools=tools,
        efforts=efforts,
        efforts_note=note,
        image=image,
        suggestion=_suggestion(ref, source.type, efforts, image),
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
        引用的写法不对，或者指向配置里没有的来源。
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
    process.ensure_running(config, lineup.static_metadata(config))
    client = GatewayClient(
        config.port, keys.read_client_key(), keys.read_management_key()
    )
    found = lineup.build_lineup(config, client)
    return [_probe_one(client, config, ref, found) for ref in refs]
