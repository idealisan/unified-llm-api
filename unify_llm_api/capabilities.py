"""上游模型能力、上下文与推理档位的提取。

不同上游对模型能力的字段命名不一致：有的直接给 ``supportsImages``，有的
放在 ``metadata`` / ``capabilities``，也有的通过 ``input_modalities``、
``supported_parameters`` 表达。这里只做归一化转换，不按模型名猜测，也
不补默认能力；上游没声明的信息不会凭空出现在模型卡里。
"""

from __future__ import annotations

from typing import Any

_TRUE_WORDS = {"1", "true", "yes", "on"}
# 空字符串通常只是上游未填字段，不算显式 false。
_FALSE_WORDS = {"0", "false", "no", "off"}

_TOOL_KEYS = (
    "supports_tools", "supportsTools", "supports_tool_call", "supportsToolCall",
    "supports_tool_calls", "supportsToolCalls", "supports_tool_calling",
    "supportsToolCalling", "supports_function_calling",
    "supportsFunctionCalling", "trained_for_tool_use", "trainedForToolUse",
    "tool_call", "tool_calls", "tool_calling",
    "toolCalling", "tool_use", "toolUse", "function_calling", "functionCalling",
)
_IMAGE_KEYS = (
    "supports_images", "supportsImages", "supports_image", "supportsImage",
    "supports_vision", "supportsVision", "supports_image_input",
    "supportsImageInput", "supports_vision_input", "supportsVisionInput",
    "image_input", "imageInput", "vision_input", "visionInput", "vision", "image",
)
_AUDIO_KEYS = (
    "supports_audio", "supportsAudio", "supports_audio_input",
    "supportsAudioInput", "audio_input", "audioInput", "audio",
)
_VIDEO_KEYS = (
    "supports_video", "supportsVideo", "supports_video_input",
    "supportsVideoInput", "video_input", "videoInput", "video",
)
_REASONING_KEYS = (
    "supports_reasoning", "supportsReasoning", "supports_reasoning_effort",
    "supportsReasoningEffort", "supports_thinking", "supportsThinking",
    "reasoning", "thinking",
)
_TOOL_TOKENS = {
    "tool", "tools", "tool_call", "tool_calls", "tool_calling", "tool_use",
    "function_calling", "functions",
}
_IMAGE_TOKENS = {"image", "images", "vision", "multimodal", "image_input"}
_AUDIO_TOKENS = {"audio", "speech", "audio_input"}
_VIDEO_TOKENS = {"video", "video_input"}
_REASONING_TOKENS = {"reasoning", "thinking", "reasoning_effort"}


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_WORDS:
            return True
        if lowered in _FALSE_WORDS:
            return False
    return None


def _int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _strings(value: Any) -> list[str]:
    """把字符串或字符串数组规范成去重后的非空列表。"""
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = []
        for item in value:
            if isinstance(item, str):
                values.append(item)
            elif isinstance(item, dict):
                for key in ("id", "name", "value", "level", "effort"):
                    if isinstance(item.get(key), str):
                        values.append(item[key])
                        break
    else:
        return []
    result: list[str] = []
    for item in values:
        if item and item not in result:
            result.append(item)
    return result


def _reasoning_values(value: Any) -> list[Any]:
    """推理档位既可能是字符串，也可能是 Ollama 风格的布尔开关。"""
    values: list[Any] = []
    if isinstance(value, (str, bool)):
        values = [value]
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (str, bool)):
                values.append(item)
            elif isinstance(item, dict):
                for key in ("id", "name", "value", "level", "effort"):
                    if isinstance(item.get(key), (str, bool)):
                        values.append(item[key])
                        break
    result: list[Any] = []
    for item in values:
        if item != "" and item not in result:
            result.append(item)
    return result


def _declared_modalities(sources: list[dict], output: bool = False) -> tuple[bool, list[str]]:
    """保留上游声明的输入/输出模态，供各原生模型列表继续转换。"""
    if output:
        keys = ("output_modalities", "outputModalities", "output_modes", "outputModes")
        nested_names = ("output", "outputs")
    else:
        keys = ("input_modalities", "inputModalities", "input_modes", "inputModes")
        nested_names = ("input", "inputs")
    found = False
    values: list[str] = []
    for source in sources:
        for key in keys:
            if key not in source:
                continue
            parsed = _strings(source[key])
            if parsed:
                found = True
                for item in parsed:
                    if item not in values:
                        values.append(item)
        for key in ("modalities", "modality"):
            raw = source.get(key)
            if not isinstance(raw, dict):
                continue
            parsed = _strings(next((raw[name] for name in nested_names if name in raw), None))
            if parsed:
                found = True
                for item in parsed:
                    if item not in values:
                        values.append(item)
    return found, values


def _sources(model: dict) -> list[dict]:
    """收集上游模型卡里可能承载能力声明的对象。"""
    sources = [model]
    for key in ("metadata", "capabilities", "features", "architecture",
                "limits", "top_provider", "topProvider", "contextWindow",
                "context_window"):
        value = model.get(key)
        if isinstance(value, dict):
            sources.append(value)
    metadata = model.get("metadata")
    if isinstance(metadata, dict):
        for key in ("capabilities", "features", "architecture", "limits",
                    "top_provider", "topProvider"):
            value = metadata.get(key)
            if isinstance(value, dict):
                sources.append(value)
    return sources


def _pick(sources: list[dict], keys: tuple[str, ...]) -> Any:
    for source in sources:
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def _explicit_bool(sources: list[dict], keys: tuple[str, ...]) -> bool | None:
    for source in sources:
        for key in keys:
            if key in source:
                value = _bool(source[key])
                if value is not None:
                    return value
    return None


def _input_side(value: str) -> str:
    """``text+image->text`` 这类 modality 只取输入侧。"""
    return value.split("->", 1)[0] if "->" in value else value


def _input_modalities(sources: list[dict]) -> tuple[bool, set[str]]:
    found = False
    values: list[str] = []
    for source in sources:
        for key in ("input_modalities", "inputModalities", "input_modes", "inputModes"):
            if key not in source:
                continue
            parsed = _strings(source[key])
            if parsed:
                found = True
                values.extend(_input_side(value) for value in parsed)
        for key in ("modalities", "modality"):
            if key not in source:
                continue
            raw = source[key]
            if isinstance(raw, dict):
                parsed = _strings(raw.get("input") or raw.get("inputs"))
                if parsed:
                    found = True
                    values.extend(_input_side(value) for value in parsed)
            elif isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict):
                        parsed = _strings(item.get("input") or item.get("inputs"))
                    else:
                        parsed = _strings(item)
                    if parsed:
                        found = True
                        values.extend(_input_side(value) for value in parsed)
            else:
                parsed = _strings(raw)
                if parsed:
                    found = True
                    values.extend(_input_side(value) for value in parsed)
    return found, {value.lower() for value in values}


def _capability_tokens(model: dict) -> set[str]:
    tokens: set[str] = set()
    for container in (model, model.get("metadata")):
        if not isinstance(container, dict):
            continue
        for key in ("capabilities", "features"):
            raw = container.get(key)
            if isinstance(raw, (list, tuple)):
                tokens.update(value.lower() for value in _strings(raw))
            elif isinstance(raw, dict):
                for name, value in raw.items():
                    if _bool(value) is True:
                        tokens.add(str(name).lower())
    return tokens


def _supported_parameters(sources: list[dict]) -> set[str] | None:
    for source in sources:
        for key in ("supported_parameters", "supportedParameters"):
            raw = source.get(key)
            if isinstance(raw, (list, tuple)):
                return {value.lower() for value in _strings(raw)}
            if isinstance(raw, str) and raw:
                return {raw.lower()}
    return None


def _reasoning_metadata(sources: list[dict]) -> dict:
    efforts: list[Any] = []
    default: Any = None
    supports = _explicit_bool(sources, _REASONING_KEYS)
    found = False

    for source in sources:
        for key in ("reasoning", "thinking"):
            if key not in source:
                continue
            raw = source[key]
            if isinstance(raw, dict):
                values = _reasoning_values(_pick(
                    [raw],
                    ("supportedEfforts", "supported_efforts", "efforts", "levels",
                     "supportedLevels", "supported_levels", "allowedOptions",
                     "allowed_options", "values", "supported", "options"),
                ))
                candidate = _pick(
                    [raw],
                    ("defaultEffort", "default_effort", "default", "effort",
                     "level", "value"),
                )
                has_default = (isinstance(candidate, (str, bool))
                               and candidate != "")
                nested = _bool(raw.get("supported"))
                if nested is None:
                    nested = _bool(raw.get("enabled"))
                if values or has_default or nested is not None:
                    found = True
                efforts.extend(values)
                if default is None and has_default:
                    default = candidate
                if supports is None and nested is not None:
                    supports = nested
            elif isinstance(raw, bool):
                found = True
                if supports is None:
                    supports = raw
            elif isinstance(raw, str) and raw:
                found = True
                if supports is None:
                    supports = True
                if default is None:
                    default = raw
            elif isinstance(raw, (list, tuple)):
                values = _reasoning_values(raw)
                if values:
                    found = True
                    if supports is None:
                        supports = True
                    efforts.extend(values)

        for key in ("reasoning_efforts", "supported_reasoning_efforts",
                    "supportedReasoningEfforts", "reasoning_options",
                    "reasoningOptions", "thinking_levels", "thinkingLevels",
                    "supported_thinking_levels", "supportedThinkingLevels"):
            if key in source:
                values = _reasoning_values(source[key])
                if values:
                    found = True
                    efforts.extend(values)
        for key in ("default_reasoning_effort", "defaultReasoningEffort",
                    "default_thinking_level", "defaultThinkingLevel",
                    "thinking_level", "thinkingLevel", "reasoning_effort",
                    "reasoningEffort"):
            value = source.get(key)
            if isinstance(value, (str, bool)) and value != "":
                found = True
                if default is None:
                    default = value

    efforts = _reasoning_values(efforts)
    result: dict[str, Any] = {}
    if supports is None and found:
        supports = True
    if supports is not None:
        result["supports_reasoning"] = supports
    if efforts:
        result["reasoning_efforts"] = efforts
    if default is not None:
        result["default_reasoning_effort"] = default
    return result


def model_limits(model: dict) -> dict:
    """提取上游声明的上下文与输出 token 限制。"""
    sources = _sources(model)
    max_model_len = _int(_pick(
        sources,
        ("max_model_len", "maxModelLen", "max_context_length", "maxContextLength"),
    ))
    max_input = _int(_pick(
        sources,
        ("max_input_tokens", "maxInputTokens", "max_input", "maxInput",
         "input_token_limit", "inputTokenLimit", "context_length",
         "contextLength", "context_window", "contextWindow",
         "max_context_tokens", "maxContextTokens", "max_sequence_length",
         "maxSequenceLength", "max_position_embeddings", "maxPositionEmbeddings"),
    ))
    max_output = _int(_pick(
        sources,
        ("max_output_tokens", "maxOutputTokens", "max_output", "maxOutput",
         "max_completion_tokens", "maxCompletionTokens", "output_token_limit",
         "outputTokenLimit"),
    ))
    lengths = _pick(
        sources,
        ("context_lengths", "contextLengths", "supported_context_lengths",
         "supportedContextLengths", "supportedLengths", "supported_lengths"),
    )
    context_lengths: list[int] = []
    if isinstance(lengths, (list, tuple)):
        for value in lengths:
            number = _int(value)
            if number is not None and number not in context_lengths:
                context_lengths.append(number)
    if max_model_len is None:
        max_model_len = max_input
    if max_model_len is None and context_lengths:
        max_model_len = max(context_lengths)
    result: dict[str, Any] = {}
    if max_model_len is not None:
        result["max_model_len"] = max_model_len
    if max_input is not None:
        result["max_input_tokens"] = max_input
    if max_output is not None:
        result["max_output_tokens"] = max_output
    if context_lengths:
        result["context_lengths"] = context_lengths
    return result


def model_metadata(model: dict) -> dict:
    """从上游模型卡提取能力、推理档位与限制；只返回上游明确给出的信息。"""
    sources = _sources(model)
    metadata: dict[str, Any] = {}
    upstream_metadata = model.get("metadata")
    if isinstance(upstream_metadata, dict):
        metadata.update(upstream_metadata)
    for key in ("capabilities", "features"):
        if key in model and key not in metadata:
            metadata[key] = model[key]

    for target, keys in (
        ("supports_tools", _TOOL_KEYS),
        ("supports_images", _IMAGE_KEYS),
        ("supports_audio", _AUDIO_KEYS),
        ("supports_video", _VIDEO_KEYS),
    ):
        value = _explicit_bool(sources, keys)
        if value is not None:
            metadata[target] = value

    tokens = _capability_tokens(model)
    if tokens:
        for target, words in (
            ("supports_tools", _TOOL_TOKENS),
            ("supports_images", _IMAGE_TOKENS),
            ("supports_audio", _AUDIO_TOKENS),
            ("supports_video", _VIDEO_TOKENS),
            ("supports_reasoning", _REASONING_TOKENS),
        ):
            if target not in metadata and tokens.intersection(words):
                metadata[target] = True

    found_modalities, modalities = _input_modalities(sources)
    if found_modalities:
        for target, word in (
            ("supports_images", "image"),
            ("supports_audio", "audio"),
            ("supports_video", "video"),
        ):
            if target not in metadata:
                metadata[target] = any(word in value for value in modalities)
    for target, output in (("input_modalities", False),
                           ("output_modalities", True)):
        found, values = _declared_modalities(sources, output=output)
        if found:
            metadata.setdefault(target, values)

    parameters = _supported_parameters(sources)
    if parameters is not None:
        if "supports_tools" not in metadata and parameters.intersection(
                {"tools", "tool_choice", "tool_calls", "function_call", "functions"}):
            metadata["supports_tools"] = True
        if "supports_reasoning" not in metadata and parameters.intersection(
                {"reasoning", "include_reasoning", "reasoning_effort"}):
            metadata["supports_reasoning"] = True

    for key, value in _reasoning_metadata(sources).items():
        metadata[key] = value
    for key, value in model_limits(model).items():
        metadata[key] = value
    # 统一输出为真正布尔值；上游若给了 null / 空字符串等无效值，
    # 不把它伪造成显式 false。
    for key in ("supports_tools", "supports_images", "supports_audio",
                "supports_video", "supports_reasoning"):
        if key in metadata and type(metadata[key]) is not bool:
            metadata.pop(key)
    return metadata