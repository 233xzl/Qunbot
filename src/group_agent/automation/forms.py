"""Static plugin declarations. Reading a form never imports extension code."""

import math
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import ConfigError
from .models import PluginManifest, _validate_identifier


class Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Option(Declaration):
    type: Literal["string", "number", "integer", "boolean", "array"]
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    required: bool = False
    default: str | bool | int | float | list[str] | None = None
    minimum: float | None = None
    exclusiveMinimum: float | None = None
    maximum: float | None = None
    maxLength: int = Field(default=4000, ge=1, le=12000)
    enum: list[str] = Field(default_factory=list, max_length=100)
    widget: Literal["auto", "textarea", "tags"] = "auto"
    summary: bool = False

    def accepts(self, value):
        if self.type == "boolean":
            return type(value) is bool
        if self.type in ("integer", "number"):
            return (
                type(value) in (int, float)
                and (self.type != "integer" or type(value) is int)
                and (type(value) is int or math.isfinite(value))
                and (self.minimum is None or value >= self.minimum)
                and (self.exclusiveMinimum is None or value > self.exclusiveMinimum)
                and (self.maximum is None or value <= self.maximum)
            )
        if self.type == "array":
            return (
                isinstance(value, (tuple, list))
                and len(value) <= 100
                and all(
                    isinstance(x, str) and x.strip() and len(x) <= self.maxLength for x in value
                )
            )
        return (
            isinstance(value, str)
            and len(value) <= self.maxLength
            and (not self.required or bool(value.strip()))
            and (not self.enum or value in self.enum)
        )

    @model_validator(mode="after")
    def consistent(self):
        if self.default is not None and not self.accepts(self.default):
            raise ValueError("invalid default")
        if self.type not in ("integer", "number") and any(
            v is not None for v in (self.minimum, self.exclusiveMinimum, self.maximum)
        ):
            raise ValueError("only numeric fields have bounds")
        if self.enum and self.type != "string":
            raise ValueError("only string enums are supported")
        if (
            self.widget != "auto"
            and self.type != {"tags": "array", "textarea": "string"}[self.widget]
        ):
            raise ValueError("invalid widget")
        if self.maximum is not None and (
            (self.minimum is not None and self.minimum > self.maximum)
            or (self.exclusiveMinimum is not None and self.exclusiveMinimum >= self.maximum)
        ):
            raise ValueError("invalid bounds")
        return self


class Form(Declaration):
    version: Literal[1]
    title: str = Field(min_length=1, max_length=80)
    task: dict[str, Option] = Field(default_factory=dict, max_length=32)
    group: dict[str, Option] = Field(default_factory=dict, max_length=24)
    default_interval_seconds: int | None = Field(default=None, ge=1, le=2147483647)
    enabled_field: str = ""
    summary_only: bool = False
    model_role: str = ""
    metrics: dict[str, str] = Field(default_factory=dict, max_length=10)
    columns: dict[str, str] = Field(default_factory=dict, max_length=10)
    # Older configurations lacking this option keep the raw JSON editor.
    discriminator: str = ""

    @model_validator(mode="after")
    def consistent(self):
        for key in (*self.task, *self.group, *self.metrics, *self.columns):
            _validate_identifier(key, "field")
            if key in {"constructor", "prototype"}:
                raise ValueError("reserved field")
        if self.group and "groups" in self.task:
            raise ValueError("ambiguous group fields")
        if self.enabled_field and (
            self.enabled_field not in self.group or self.group[self.enabled_field].type != "boolean"
        ):
            raise ValueError("invalid activation field")
        if self.discriminator and (
            self.discriminator not in self.group or not self.group[self.discriminator].required
        ):
            raise ValueError("unknown discriminator")
        return self

    def applies(self, options, groups):
        if not self.discriminator:
            return True
        by_group = options.get("groups", {})
        return isinstance(by_group, Mapping) and any(
            isinstance(by_group.get(gid), Mapping) and self.discriminator in by_group[gid]
            for gid in groups
        )

    def group_enabled(self, options, target):
        if not self.enabled_field:
            return True
        groups = options.get("groups", {})
        values = groups.get(target, {}) if isinstance(groups, Mapping) else None
        return (
            isinstance(values, Mapping)
            and values.get(self.enabled_field, self.group[self.enabled_field].default) is True
        )

    def validate_task(self, key, task):
        options = task.get("options", {})
        groups = task["groups"]
        if not self.applies(options, groups):
            return

        def validate(fields, values):
            if not isinstance(values, Mapping):
                raise ConfigError(f"{key} 的插件参数必须是对象")
            for name, field in fields.items():
                if name in values and not field.accepts(values[name]):
                    raise ConfigError(f"{key} 的「{field.title}」值无效")
                if name not in values and field.required:
                    raise ConfigError(f"{key} 缺少「{field.title}」")

        validate(self.task, options)
        if not self.group:
            if (self.summary_only or self.model_role) and set(groups) - set(
                task.get("context_groups", [])
            ):
                raise ConfigError(f"{key} 的目标群缺少背景授权")
            return
        by_group = options.get("groups", {})
        if not isinstance(by_group, Mapping):
            raise ConfigError(f"{key} 的分群参数必须是对象")
        for gid in groups:
            values = by_group.get(gid, {})
            validate(self.group, values)
            if not self.group_enabled(options, gid):
                continue
            if (self.summary_only or self.model_role) and gid not in task.get("context_groups", []):
                raise ConfigError(f"{key} 的启用群缺少背景授权")


def manifest(root: Path, name, grant):
    _validate_identifier(name, "id")
    directory = root.resolve() / "extensions" / name
    path = directory / "plugin.toml"
    if path.resolve() != path or path.stat().st_size > 128 * 1024:
        raise PermissionError("invalid plugin manifest")
    info = tomllib.loads(path.read_text(encoding="utf8"))
    item = PluginManifest(
        info["id"], info["version"], info["sdk_major"], tuple(info.get("capabilities", []))
    )
    if (
        name != item.plugin_id
        or item.version != grant["version"]
        or info["entrypoint"] != "create"
        or info["config_version"] != 1
        or set(item.capabilities) - {"groups.read", "models", "render"}
        or set(item.capabilities) != set(grant.get("capabilities", []))
    ):
        raise PermissionError("plugin manifest mismatch")
    return item, info


def form_for(item, info):
    if "ui" not in info:
        return None
    form = Form.model_validate(info["ui"])
    if (form.summary_only or form.model_role) and "groups.read" not in item.capabilities:
        raise ValueError("missing groups.read")
    if form.model_role and (
        "models" not in item.capabilities or form.model_role not in info.get("roles", [])
    ):
        raise ValueError("undeclared model role")
    return form


def catalog(root):
    result = {}
    path = root / "trusted.toml"
    if not path.is_file():
        return result
    try:
        local = tomllib.loads(path.read_text(encoding="utf8"))
        grants = local.get("plugins", {})
        if not isinstance(grants, dict):
            return result
    except (OSError, ValueError):
        return result
    for name, grant in grants.items():
        try:
            item, info = manifest(root, name, grant)
            form = form_for(item, info)
            if form:
                result[name] = form
        except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError):
            result[name] = None
    return result


def validate_forms(root, config):
    forms = catalog(root)
    for key, task in config.get("tasks", {}).items():
        form = forms.get(task["plugin"])
        if form:
            form.validate_task(key, task)
