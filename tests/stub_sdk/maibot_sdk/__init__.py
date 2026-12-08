"""最小的 maibot_sdk 替身，仅用于本地测试：没有安装 MaiBot 时也能 import plugin.py。

它不是 MaiBot 的完整实现，只镜像插件用到的表面：

* ``PluginConfigBase`` / ``Field`` —— 用 dataclass 语义模拟配置模型
* ``Tool`` / ``HookHandler`` —— 仅打标记，便于测试里检查注册情况
* ``MaiBotPlugin`` —— 提供 ``ctx.logger`` / ``ctx.send.text`` / ``ctx.send.image``
"""

from __future__ import annotations

import base64
import dataclasses
import json
import typing
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

__version__ = "0.0.0-stub"


def Field(default: Any = None, description: str = "", **kwargs: Any) -> Any:
    """模拟 pydantic 的 Field，返回一个 dataclass field（保留 ge/le/gt/lt/长度校验元数据）。"""
    factory = kwargs.pop("default_factory", None)
    # 真 SDK 里 json_schema_extra 是 pydantic 的关键字，dataclass 不认，塞进 metadata
    extra = kwargs.pop("json_schema_extra", None) or {}
    constraints: Dict[str, Any] = {}
    for cname in ("ge", "le", "gt", "lt", "min_length", "max_length"):
        val = kwargs.pop(cname, None)
        if val is not None:
            constraints[cname] = val
    kwargs.pop("title", None)
    meta = {"description": description, "json_schema_extra": extra, "constraints": constraints}
    if factory is not None:
        return dataclasses.field(default_factory=factory, metadata=meta, **kwargs)
    if isinstance(default, (list, dict, set)):  # dataclass 不允可变默认值，转成工厂
        return dataclasses.field(default_factory=lambda: type(default)(default), metadata=meta, **kwargs)
    return dataclasses.field(default=default, metadata=meta, **kwargs)


class PluginConfigBase:
    """配置节点基类；子类用 dataclass 装饰即可获得默认值与边界校验。"""

    def __post_init__(self) -> None:
        if not dataclasses.is_dataclass(self):
            return
        for f in dataclasses.fields(self):
            constraints = (f.metadata or {}).get("constraints") or {}
            if not constraints:
                continue
            val = getattr(self, f.name)
            if val is None:
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if "ge" in constraints and val < constraints["ge"]:
                    raise ValueError(f"{f.name} must be >= {constraints['ge']}, got {val}")
                if "le" in constraints and val > constraints["le"]:
                    raise ValueError(f"{f.name} must be <= {constraints['le']}, got {val}")
                if "gt" in constraints and val <= constraints["gt"]:
                    raise ValueError(f"{f.name} must be > {constraints['gt']}, got {val}")
                if "lt" in constraints and val >= constraints["lt"]:
                    raise ValueError(f"{f.name} must be < {constraints['lt']}, got {val}")
            if isinstance(val, (str, list, dict, set, tuple)):
                if "min_length" in constraints and len(val) < constraints["min_length"]:
                    raise ValueError(f"{f.name} len must be >= {constraints['min_length']}, got {len(val)}")
                if "max_length" in constraints and len(val) > constraints["max_length"]:
                    raise ValueError(f"{f.name} len must be <= {constraints['max_length']}, got {len(val)}")


def _materialize(cls: type) -> type:
    """把配置类递归变成 dataclass（含 ``Field(default_factory=子配置)`` 的嵌套段）。"""
    if getattr(cls, "__stub_ready__", False):
        return cls
    try:  # 插件文件用了 ``from __future__ import annotations``，注解是字符串
        hints = typing.get_type_hints(cls)
    except Exception:
        hints = {}
    for annotation in hints.values():
        if isinstance(annotation, type) and issubclass(annotation, PluginConfigBase):
            _materialize(annotation)
    cls = dataclasses.dataclass(cls)
    cls.__stub_ready__ = True  # type: ignore[attr-defined]
    return cls


class Tool:  # noqa: D101 - 装饰器
    def __init__(self, name: str, description: str = "", parameters: Optional[List[Any]] = None,
                 visibility: str = "visible", **kwargs: Any) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters or []
        self.visibility = visibility
        self.kwargs = kwargs

    def __call__(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__tool__ = {  # type: ignore[attr-defined]
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "visibility": self.visibility,
        }
        return fn


class API:  # noqa: D101 - 装饰器（与真 SDK 一致：只挂元数据，返回值原样）
    def __init__(self, name: str, description: str = "", version: str = "1",
                 public: bool = False, **kwargs: Any) -> None:
        self.name = name
        self.description = description
        self.version = version
        self.public = public
        self.kwargs = kwargs

    def __call__(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__api__ = {  # type: ignore[attr-defined]
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "public": self.public,
        }
        return fn


class HookHandler:  # noqa: D101 - 装饰器
    def __init__(self, event: str, name: str = "", description: str = "",
                 mode: Any = None, **kwargs: Any) -> None:
        self.event = event
        self.name = name
        self.description = description
        self.mode = mode
        self.kwargs = kwargs

    def __call__(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__hook__ = {  # type: ignore[attr-defined]
            "event": self.event,
            "name": self.name,
            "description": self.description,
            "mode": self.mode,
        }
        return fn


class FakeLogger:
    def __init__(self) -> None:
        self.records: List[tuple] = []

    def _log(self, level: str, msg: str, *args: Any) -> None:
        try:
            text = msg % args if args else msg
        except Exception:
            text = f"{msg} {args}"
        self.records.append((level, text))

    def info(self, msg: str, *args: Any) -> None:
        self._log("info", msg, *args)

    def warning(self, msg: str, *args: Any) -> None:
        self._log("warning", msg, *args)

    def error(self, msg: str, *args: Any) -> None:
        self._log("error", msg, *args)

    def debug(self, msg: str, *args: Any) -> None:
        self._log("debug", msg, *args)


class FakeSend:
    def __init__(self) -> None:
        self.texts: List[tuple] = []
        self.images: List[tuple] = []

    async def text(self, text: str, stream_id: str = "") -> None:
        self.texts.append((stream_id, text))

    async def image(self, image_base64: str, stream_id: str = "") -> None:
        self.images.append((stream_id, image_base64))


class _FakeMaisakaReply:
    def __init__(self, ctx: "FakeCtx") -> None:
        self._ctx = ctx

    async def generate(
        self,
        stream_id: str,
        reference: str,
        *,
        format_instruction: str = "",
        model_name: str = "",
        timeout_ms: Any = None,
    ) -> Any:
        return await self._ctx.call_capability(
            "maisaka.reply.generate",
            stream_id=stream_id,
            reference=reference,
            format_instruction=format_instruction,
            model_name=model_name,
            timeout_ms=timeout_ms,
        )


class _FakeMaisaka:
    def __init__(self, ctx: "FakeCtx") -> None:
        self.reply = _FakeMaisakaReply(ctx)


class FakeCtx:
    def __init__(self) -> None:
        self.logger = FakeLogger()
        self.send = FakeSend()
        self.capabilities: List[tuple] = []
        self.persona_text = ""
        self.persona_error = ""
        self.maisaka = _FakeMaisaka(self)

    async def call_capability(self, method: str, **payload: Any) -> Dict[str, Any]:
        self.capabilities.append((method, payload))
        if method == "maisaka.reply.generate":
            if self.persona_text:
                return {"success": True, "text": self.persona_text, "selected_expression_ids": []}
            return {"success": False, "error": self.persona_error or "stub: 未预置人设文案"}
        return {"success": False, "error": f"stub 不支持能力 {method}"}


class MaiBotPlugin:
    """插件基类替身。"""

    config_model: Any = None

    def __init__(self) -> None:
        self.ctx = FakeCtx()
        model = _materialize(self.config_model) if self.config_model else None
        self.config = model() if model else None

    async def on_load(self) -> None:  # pragma: no cover - 由子类覆盖
        return None

    async def on_unload(self) -> None:  # pragma: no cover
        return None


def create_plugin():  # pragma: no cover - 便于外部调用
    raise NotImplementedError
