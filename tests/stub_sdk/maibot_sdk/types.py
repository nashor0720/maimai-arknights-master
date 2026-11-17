"""maibot_sdk.types 的替身：只保留插件用到的枚举。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class ToolParamType(str, Enum):
    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    ARRAY = "array"
    OBJECT = "object"


class HookMode(str, Enum):
    BLOCKING = "blocking"
    NON_BLOCKING = "non_blocking"
    OBSERVE = "observe"


@dataclass
class ToolParameterInfo:
    name: str
    param_type: ToolParamType = ToolParamType.STRING
    description: str = ""
    required: bool = False
    default: Any = None
    enum: Optional[list] = None
    items: Optional[Any] = None
