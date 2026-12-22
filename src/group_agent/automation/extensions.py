"""Only local administrators can install and pin executable packages."""

import importlib.util
from types import SimpleNamespace
import math
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from ..config import ENV_NAME, _read_env
from ..provider_adapters import protocol_adapter
from .inference import Pool, Roles
from .models import _validate_identifier
from .access import Access
from .forms import form_for, manifest as read_manifest
from .render import Renderer


@dataclass(frozen=True)
class Installation:
    directory: Path
    bot_id: str
    secrets: dict = field(repr=False)
    roles: dict


def amount(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid budget")
    return value


class Extensions:
    def __init__(self, host, settings, models_allowed, account=None):
        self.account = account
        self.host, self.settings = host, settings
        self.models_allowed = models_allowed
        self.root = host.store.path.parent
        self.bindings = {}
        self.forms = {}
        self.access = None
        self.modules = []
        self.renderer = Renderer()
        self.pool = None

    def load(self, config):
        path = self.root / "trusted.toml"
        errors = {}
        if not path.is_file() or not config.enabled:
            return errors
        local = tomllib.loads(path.read_text(encoding="utf8"))
        self.pool = Pool(
            self.host.store,
            self.settings,
            amount(local.get("daily_cny", 0)),
            self.account,
            decision_adc=local.get("decision_adc", {}),
        )
        for name, grant in local.get("plugins", {}).items():
            if not (
                config.plugins.get(name)
                and config.plugins[name].enabled
                and any(t.enabled and t.plugin_id == name for t in config.tasks.values())
            ):
                continue
            try:
                self.install(name, grant)
            except Exception as exc:
                errors[name] = type(exc).__name__
        try:
            self.access = Access(self, local, config)
        except Exception:
            self.host.access_stamp = lambda task, target: (
                None if task.plugin_id in self.bindings else (0, 0)
            )
            raise
        self.host.access_stamp = self.access.stamp
        return errors

    def install(self, name, grant):
        _validate_identifier(name, "id")
        if name in {m.plugin_id for m in self.host.registry.manifests()}:
            raise ValueError("duplicate plugin")
        root = self.root.resolve() / "extensions" / name
        package = root / "src" / name
        manifest, info = read_manifest(self.root, name, grant)
        capabilities = manifest.capabilities
        form = form_for(manifest, info)
        entry = package / "__init__.py"
        if entry.resolve() != entry or any(
            p.is_symlink() or p.is_junction() for p in package.rglob("*")
        ):
            raise ValueError("untrusted path")
        roles = grant.get("roles", {})
        if set(roles) - set(info.get("roles", [])) or (roles and "models" not in capabilities):
            raise PermissionError("role not declared")
        cfg = self.settings()
        budget = amount(grant.get("daily_cny", 0))
        for alias in roles.values():
            protocol_adapter(cfg.models[alias].protocol)
        refs = grant.get("secrets", {})
        if set(refs) != set(info.get("secrets", [])) or any(
            not ENV_NAME.fullmatch(r) for r in refs.values()
        ):
            raise PermissionError("credential mismatch")
        values = _read_env(cfg.credentials) if refs else {}
        secrets = {key: values[ref] for key, ref in refs.items()}
        directory = self.root / "data" / name
        if directory.resolve() != self.root.resolve() / "data" / name:
            raise PermissionError("invalid plugin directory")
        directory.mkdir(parents=True, exist_ok=True)
        prefix = "_qunbot_ext_" + uuid4().hex
        spec = importlib.util.spec_from_file_location(prefix, entry)
        module = importlib.util.module_from_spec(spec)
        self.modules.append(prefix)
        sys.modules[prefix] = module
        spec.loader.exec_module(module)
        plugin = module.create(Installation(directory, cfg.bot_id, secrets, dict(roles)))
        if plugin.manifest != manifest:
            raise ValueError("runtime manifest mismatch")
        self.host.register_plugin(plugin)
        if form:
            self.forms[name] = form
        self.bindings[name] = (
            roles,
            budget,
            "render" in capabilities,
            frozenset(grant.get("model_groups", [])),
        )

    def resources(self, task, execution, check):
        roles, limit, render, groups = self.bindings.get(task.plugin_id, ({}, 0, False, ()))

        async def authorized(target, role):
            if (
                not self.access.model_allowed(task, target, role, groups)
                or target not in self.host.context_groups(task.task_id)
                or task.task_id in self.host.restricted
            ):
                raise PermissionError("external model not authorized for target")

        models = None
        if self.models_allowed and roles and limit and self.pool.total:
            client = Roles(self.pool, task, execution, check, roles, limit, authorize=authorized)
            models = SimpleNamespace(
                generate=client.generate, structured=client.structured, decide=client.decide
            )
        return models, self.renderer if render else None

    def close(self):
        for prefix in self.modules:
            for name in list(sys.modules):
                if name == prefix or name.startswith(prefix + "."):
                    sys.modules.pop(name, None)
        self.modules.clear()
