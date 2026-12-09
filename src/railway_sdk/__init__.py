"""Thin Railway Infrastructure as Code authoring helpers for Python.

Mirrors `railway/iac` (TypeScript). Compiles to the same RailwayGraph shape;
plan/apply stay in the CLI. No Config as Code knowledge here.

Prefer one file that owns the whole environment. Set module-level
``PARTIAL = "api"`` only when split repos cannot share a file.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence, get_args

__all__ = [
    "EdgeRule",
    "EdgeRuleAction",
    "EdgeRuleExpr",
    "EdgeRuleThen",
    "EdgeRules",
    "FUNCTION_IMAGES",
    "FUNCTION_SOURCE_MAX_BYTES",
    "Project",
    "ScheduleWindow",
    "Service",
    "ServiceCdn",
    "bucket",
    "createRailwayContext",
    "create_railway_context",
    "database",
    "defineRailway",
    "define_railway",
    "empty",
    "fn",
    "function_image",
    "function_start_command",
    "github",
    "group",
    "image",
    "mongo",
    "mysql",
    "postgres",
    "preserve",
    "project",
    "redis",
    "ref",
    "service",
    "template",
    "volume",
]


class _EnvRefs:
    def __init__(self, address: str) -> None:
        self._address = address

    def __getattr__(self, name: str) -> dict[str, str]:
        if name.startswith("_"):
            raise AttributeError(name)
        return {"type": "reference", "resource": self._address, "output": name}

    def __getitem__(self, name: str) -> dict[str, str]:
        return {"type": "reference", "resource": self._address, "output": name}


class Service:
    """A service or database node with ``env`` variable refs."""

    def __init__(self, node: Mapping[str, Any]) -> None:
        self._node = dict(node)
        self.name = self._node["name"]
        self.address = self._node["address"]
        self.type = self._node.get("type", "service")
        self.env = _EnvRefs(self.address)

    def to_graph(self) -> dict[str, Any]:
        return dict(self._node)

    def with_fields(self, **fields: Any) -> Service:
        return Service({**self._node, **fields})


@dataclass(frozen=True)
class ScheduleWindow:
    """One weekly UTC maintenance window for image auto updates.

    ``day`` is the UTC weekday, 0 (Sunday) through 6 (Saturday). The window
    opens at ``start_hour`` (0-23, inclusive) and closes at ``end_hour`` (1-24,
    exclusive), so ``ScheduleWindow(6, 2, 6)`` is Saturday 02:00-06:00 UTC and
    ``ScheduleWindow(0, 0, 24)`` is all of Sunday. Serialises to the
    ``{"day", "startHour", "endHour"}`` shape Railway's config expects.
    """

    day: int
    start_hour: int
    end_hour: int

    def __post_init__(self) -> None:
        _check_int(self.day, "day", 0, 6)
        _check_int(self.start_hour, "start_hour", 0, 23)
        _check_int(self.end_hour, "end_hour", 1, 24)
        if self.end_hour <= self.start_hour:
            raise ValueError(
                f"ScheduleWindow end_hour ({self.end_hour}) must be after start_hour ({self.start_hour})."
            )

    def to_graph(self) -> dict[str, int]:
        return {"day": self.day, "startHour": self.start_hour, "endHour": self.end_hour}


_CDN_HTML_CACHING = ("auto", "force", "never")
_CDN_PURGE_ON_DEPLOY = ("off", "html", "all")
_CDN_FIELDS = ("enabled", "defaultTtlSeconds", "htmlCaching", "staleWhileRevalidate", "purgeOnDeploy")


@dataclass(frozen=True)
class ServiceCdn:
    """CDN caching for a service's public domains, Railway's ``services[id].cdn``.

    Settings live on the edge and apply without a deploy. Railway serialises
    the block only while caching is on, and only the knobs that differ from
    the defaults, so ``ServiceCdn(enabled=True)`` is a service caching with the
    defaults and an omitted block, ``enabled=False`` and ``None`` all mean off.
    Serialises to the camelCase shape Railway's config expects.

    ``enabled`` needs a public domain and cannot be combined with Railway
    Authentication. ``default_ttl_seconds`` is how long the edge keeps a
    cacheable response without ``Cache-Control`` headers of its own (default
    7200). ``html_caching`` is ``"auto"`` (follow the response headers),
    ``"force"`` or ``"never"`` (default ``"auto"``). ``stale_while_revalidate``
    honours ``stale-while-revalidate`` directives (default ``True``).
    ``purge_on_deploy`` is what a successful deploy purges: ``"html"`` keeps
    immutable assets warm, ``"all"`` clears everything, ``"off"`` purges
    nothing (default ``"html"``).
    """

    enabled: bool | None = None
    default_ttl_seconds: int | None = None
    html_caching: str | None = None
    stale_while_revalidate: bool | None = None
    purge_on_deploy: str | None = None

    def __post_init__(self) -> None:
        _check_cdn_fields(self._raw())

    def _raw(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "defaultTtlSeconds": self.default_ttl_seconds,
            "htmlCaching": self.html_caching,
            "staleWhileRevalidate": self.stale_while_revalidate,
            "purgeOnDeploy": self.purge_on_deploy,
        }

    def to_graph(self) -> dict[str, Any] | None:
        return _prune(self._raw())


EdgeRuleAction = Literal["block", "allow", "challenge", "redirect", "cache_override"]
"""What the edge does when a rule's condition matches."""

_EDGE_RULE_ACTIONS: tuple[str, ...] = get_args(EdgeRuleAction)
_EDGE_RULE_MODES = ("enforce",)
_EDGE_RULE_FIELDS = ("description", "priority", "enabled", "mode", "if", "then")
_EDGE_RULE_THEN_FIELDS = ("action", "params")
_EDGE_RULE_CLAUSE_FIELDS = ("attr", "op", "value", "key")
_EDGE_RULE_COMBINATORS = ("and", "or", "not")

EdgeRuleExpr = Mapping[str, Any]
"""A rule's condition: one clause over a request attribute, or a combinator.

A clause is ``{"attr": ..., "op": ..., "value": ..., "key": ...}``. ``attr`` is
``ipv4.src``, ``http.host``, ``http.path`` or ``http.header`` (with ``key``
naming the header). ``op`` is ``eq``, ``neq``, ``in``, ``not_in``,
``contains`` or ``matches`` (glob), as the attribute allows. ``value`` is a
string, or a list of strings for ``in`` and ``not_in``. ``{"and": [...]}``,
``{"or": [...]}`` and ``{"not": ...}`` combine clauses. Attributes and
operators come from the edge's registry, which validates them when the change
is committed.
"""


@dataclass(frozen=True)
class EdgeRuleThen:
    """What the edge does when a rule matches: an ``action`` and its ``params``.

    ``params`` per action: ``status`` and ``body`` for ``block``; ``status``
    and either ``location`` or ``host`` (plus ``preserve_path`` and
    ``preserve_query``) for ``redirect``; ``ttl_seconds`` or ``bypass`` for
    ``cache_override``. The SDK types ``params`` loosely; the edge validates
    the whole ruleset when the change is committed.
    """

    action: str
    params: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _check_edge_rule_then(self._raw(), "then")

    def _raw(self) -> dict[str, Any]:
        return {"action": self.action, "params": self.params}

    def to_graph(self) -> dict[str, Any]:
        return _edge_rule_then_to_graph(self._raw())


@dataclass(frozen=True)
class EdgeRule:
    """One edge rule, an entry of Railway's ``services[id].edgeRules``.

    ``priority`` is the evaluation order, lowest first, and must be unique
    within the service. ``if_`` is the condition (see :data:`EdgeRuleExpr`),
    serialised as ``if``. ``then`` is an :class:`EdgeRuleThen` or a mapping
    with the same keys. ``description`` is free text, ``enabled=False`` keeps
    a rule without evaluating it (default ``True``) and ``mode`` is
    ``"enforce"``, the only mode today. Rules carry no id: the edge assigns
    one, and a staged change keeps a live rule's id when the priority matches.
    ``enabled`` and ``mode`` are omitted at their defaults.
    """

    priority: int
    if_: EdgeRuleExpr
    then: EdgeRuleThen | Mapping[str, Any]
    description: str | None = None
    enabled: bool | None = None
    mode: str | None = None

    def __post_init__(self) -> None:
        _check_edge_rule(self._raw(), "edgeRules[?]")

    def _raw(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "priority": self.priority,
            "enabled": self.enabled,
            "mode": self.mode,
            "if": self.if_,
            "then": self.then,
        }

    def to_graph(self) -> dict[str, Any]:
        return _edge_rule_to_graph(self._raw())


EdgeRules = Sequence["EdgeRule | Mapping[str, Any]"]
"""The service's edge rules in this environment, Railway's ``services[id].edgeRules``.

Evaluated at the edge before a request reaches the service, so they apply
without a deploy. Railway serialises the list sorted by ``priority`` and
without default-valued fields, so a reordered or default-laden copy does not
plan as drift. An omitted key, ``[]`` and ``None`` all mean no rules; the list
is replaced as a whole.
"""


class Project:
    def __init__(self, name: str, resources: Sequence[Any], extra: Mapping[str, Any] | None = None) -> None:
        self.name = name
        self.resources = list(resources)
        self._extra = dict(extra or {})

    def to_graph(self) -> dict[str, Any]:
        return {
            "name": self.name,
            **self._extra,
            "resources": [_to_graph(item) for item in _flatten(self.resources)],
        }


def define_railway(program: Callable[..., Any]) -> Callable[..., Any]:
    return program


defineRailway = define_railway


class _SharedRefs:
    def __getattr__(self, name: str) -> dict[str, str]:
        if name.startswith("_"):
            raise AttributeError(name)
        return {"type": "sharedReference", "name": name}

    def __getitem__(self, name: str) -> dict[str, str]:
        return {"type": "sharedReference", "name": name}


class RailwayContext(dict):
    def __init__(self, payload: Mapping[str, Any]) -> None:
        super().__init__(payload)
        self.environment = payload.get("environment") or payload.get("environmentName")
        self.shared = _SharedRefs()

    def random_string(self, label: str = "random", bytes: int = 12) -> str:
        seed = f"railway-iac:{self.environment or 'default'}:{label}"
        return hashlib.sha256(seed.encode()).hexdigest()[: bytes * 2]

    def is_environment(self, name: str) -> bool:
        return self.environment == name


def create_railway_context(input: Mapping[str, Any] | None = None, **kwargs: Any) -> RailwayContext:
    payload = {**(input or {}), **kwargs}
    environment = payload.get("environment") or payload.get("environmentName")
    if environment:
        payload["environment"] = environment
        payload["environmentName"] = environment
    return RailwayContext(payload)


createRailwayContext = create_railway_context


def project(name: str, definition: Mapping[str, Any] | None = None, **kwargs: Any) -> Project:
    payload = {**(definition or {}), **kwargs}
    resources = payload.pop("resources", None)
    services = payload.pop("services", None)
    return Project(name, _flatten(resources if resources is not None else services or []), payload)


def github(repo: str, **options: Any) -> dict[str, Any]:
    if options.get("autoUpdates") is not None or options.get("auto_updates") is not None:
        raise ValueError("Image auto updates are only supported for Docker image sources.")
    return _prune({"type": "github", "repo": repo, "branch": options.pop("branch", "main"), **options})


def image(image_name: str, **options: Any) -> dict[str, Any]:
    """A Docker image source.

    ``autoUpdates`` (or ``auto_updates``) opts the service into image auto
    updates: ``{"type": "patch" | "minor" | "disabled", "schedule": [...],
    "tagMode": "semver" | "sha"}``. ``schedule`` is a list of
    :class:`ScheduleWindow` (or equivalent ``{"day", "startHour", "endHour"}``
    mappings) naming the weekly UTC windows updates may run in. Only Docker Hub
    and GHCR images support auto updates.
    """
    auto_updates = options.pop("autoUpdates", None)
    if auto_updates is None:
        auto_updates = options.pop("auto_updates", None)
    else:
        options.pop("auto_updates", None)
    if auto_updates is not None and not _supports_image_auto_updates(image_name):
        raise ValueError("Image auto updates are only supported for Docker Hub and GHCR images.")
    return _prune({"type": "image", "image": image_name, "autoUpdates": _normalize_auto_updates(auto_updates), **options})


def template(template_name: str, **options: Any) -> dict[str, Any]:
    return _prune({"type": "template", "template": template_name, **options})


def empty(**options: Any) -> dict[str, Any]:
    return _prune({"type": "empty", **options})


def service(name: str, **config: Any) -> Service:
    return Service(_service_node(name, config))


FUNCTION_IMAGE_PREFIX = "ghcr.io/railwayapp/function-"

# Runtime name -> pinned image, the same pin the dashboard and
# `railway functions push` use. Pinned so a function plans the same on every
# machine; pass `runtime="bun:<version>"` or `source=image(...)` for another tag.
FUNCTION_IMAGES: Mapping[str, str] = {"bun": f"{FUNCTION_IMAGE_PREFIX}bun:1.4.0"}

_FUNCTION_RUN_PREFIX = "./run.sh "

# Largest function source `fn()` accepts, in UTF-8 bytes. The base64 payload is
# one argv entry of the container's start command and the kernel caps a single
# argument at 128 KiB (including the terminating NUL), so the decoded source
# tops out just under 96 KB. The API enforces the same number.
FUNCTION_SOURCE_MAX_BYTES = (128 * 1024 - 1 - len(_FUNCTION_RUN_PREFIX)) // 4 * 3


def function_image(runtime: str | None = None) -> str:
    """Resolve a function runtime to its image.

    ``runtime`` is a runtime name (``"bun"``), a runtime with a version
    (``"bun:1.2.16"``) or a full ``ghcr.io/railwayapp/function-*`` image.
    ``None`` picks the default Bun runtime.
    """
    if runtime is None:
        return FUNCTION_IMAGES["bun"]
    if not isinstance(runtime, str) or not runtime.strip():
        raise ValueError("runtime must be a non-empty string.")
    runtime = runtime.strip()
    if runtime.lower().startswith(FUNCTION_IMAGE_PREFIX):
        return runtime
    if runtime in FUNCTION_IMAGES:
        return FUNCTION_IMAGES[runtime]
    base, _, version = runtime.partition(":")
    if base in FUNCTION_IMAGES:
        if not version:
            raise ValueError(f"Function runtime {runtime!r} has an empty version; use {base!r} or {base}:<version>.")
        return f"{FUNCTION_IMAGE_PREFIX}{runtime}"
    known = ", ".join(sorted(FUNCTION_IMAGES))
    raise ValueError(f"Unknown function runtime {runtime!r}. Known runtimes: {known}.")


def function_start_command(code: str | bytes) -> str:
    """The ``./run.sh <base64>`` start command carrying a function's source.

    The function image's ``run.sh`` decodes the argument back into a single
    file and runs it. Raises ``ValueError`` when the source is over
    ``FUNCTION_SOURCE_MAX_BYTES``.
    """
    if isinstance(code, str):
        payload = code.encode("utf-8")
    elif isinstance(code, (bytes, bytearray)):
        payload = bytes(code)
    else:
        raise ValueError(f"code must be a string, got {type(code).__name__}.")
    if len(payload) > FUNCTION_SOURCE_MAX_BYTES:
        raise ValueError(
            f"Function source code is {len(payload)} bytes; the limit is {FUNCTION_SOURCE_MAX_BYTES} bytes."
        )
    return _FUNCTION_RUN_PREFIX + base64.b64encode(payload).decode("ascii")


def fn(
    name: str,
    code_file: str | os.PathLike[str] | None = None,
    runtime: str | None = None,
    **config: Any,
) -> Service:
    """A Railway Function: a single file of code run by the function image.

    ``code_file`` is the path of that file, relative to the config file that
    calls ``fn`` (absolute paths are used as-is). The SDK reads it when the
    config is evaluated and compiles it to the runtime's image as the service
    source plus a base64 start command, the same shape the dashboard editor and
    ``railway functions push`` write. ``runtime`` picks the image (see
    :func:`function_image`); the default is Bun. An explicit ``source`` wins
    over the runtime image, so ``source=image(...)`` is another way to pin a tag.

    Without ``code_file`` this is a plain service node tagged ``kind: function``.
    """
    config = dict(config)
    if runtime is not None and config.get("source") is not None:
        raise ValueError("fn() takes either `runtime` or `source`, not both.")
    if code_file is not None:
        if _has_start_command(config):
            raise ValueError("fn() derives the start command from `code_file`; do not pass `start` as well.")
        if config.get("source") is None:
            config["source"] = image(function_image(runtime))
        config["start"] = function_start_command(_read_code_file(name, code_file))
    elif runtime is not None:
        config["source"] = image(function_image(runtime))
    return Service({**_service_node(name, config), "kind": "function"})


def _read_code_file(name: str, code_file: str | os.PathLike[str]) -> bytes:
    path = Path(code_file).expanduser()
    if not path.is_absolute():
        path = _config_directory() / path
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"fn({name!r}): code_file {os.fspath(code_file)!r} not found at {path}. "
            "Relative paths resolve against the config file that calls fn()."
        ) from None


def _config_directory() -> Path:
    """Directory of the user's config module, found as the nearest caller
    outside this package. Falls back to the working directory (REPL, ``-c``)."""
    here = Path(__file__).resolve()
    frame = inspect.currentframe()
    try:
        while frame is not None:
            file = frame.f_globals.get("__file__")
            if file and Path(file).resolve() != here:
                return Path(file).resolve().parent
            frame = frame.f_back
    finally:
        del frame
    return Path.cwd()


def _has_start_command(config: Mapping[str, Any]) -> bool:
    if config.get("start") or config.get("startCommand"):
        return True
    if (config.get("run") or {}).get("command"):
        return True
    return bool((config.get("deploy") or {}).get("startCommand"))


def postgres(name: str, **config: Any) -> Service:
    return database(
        name,
        "postgres",
        image="ghcr.io/railwayapp-templates/postgres-ssl:18",
        output="DATABASE_URL",
        defaultMountPath="/var/lib/postgresql/data",
        **config,
    )


def mysql(name: str, **config: Any) -> Service:
    return database(
        name,
        "mysql",
        image="mysql:9",
        output="MYSQL_URL",
        defaultMountPath="/var/lib/mysql",
        **config,
    )


def redis(name: str, **config: Any) -> Service:
    return database(
        name,
        "redis",
        image="redis:8.2",
        output="REDIS_URL",
        defaultMountPath="/bitnami",
        **config,
    )


def mongo(name: str, **config: Any) -> Service:
    return database(
        name,
        "mongo",
        image="mongo:8",
        output="MONGO_URL",
        defaultMountPath="/data/db",
        **config,
    )


def database(name: str, engine: str, **options: Any) -> Service:
    unknown = sorted(set(options) - {"image", "output", "defaultMountPath", "deploy", "region"})
    if unknown:
        raise TypeError(f"database() got unexpected keyword argument(s): {', '.join(unknown)}")
    image_name = options["image"]
    output = options.get("output") or "DATABASE_URL"
    node: dict[str, Any] = {
        "address": f"database.{name}",
        "type": "database",
        "kind": "database",
        "engine": engine,
        "name": name,
        "image": image_name,
        "output": output,
        "source": image(image_name),
    }
    if options.get("defaultMountPath"):
        node["defaultMountPath"] = options["defaultMountPath"]
    deploy = options.get("deploy")
    if isinstance(deploy, dict):
        node["deploy"] = dict(deploy)
    if options.get("region"):
        # Region is shorthand. An explicit deploy.multiRegionConfig wins.
        region = {"multiRegionConfig": {options["region"]: {"numReplicas": 1}}}
        node["deploy"] = {**region, **node.get("deploy", {})}
    return Service(node)


def volume(name: str, config: Mapping[str, Any] | None = None, **extra: Any) -> Service:
    merged = {**(config or {}), **extra}
    # Backup schedules belong to the mount, not the volume config.
    backup_schedules = merged.pop("backupSchedules", None)
    node: dict[str, Any] = {"address": f"volume.{name}", "type": "volume", "name": name, "config": merged}
    if backup_schedules is not None:
        node["backupSchedules"] = backup_schedules
    return Service(node)


def bucket(name: str, config: Mapping[str, Any] | None = None, **extra: Any) -> Service:
    return Service(
        {
            "address": f"bucket.{name}",
            "type": "bucket",
            "name": name,
            "config": {**(config or {}), **extra},
        }
    )


def group(name: str, resources: Sequence[Any] | Mapping[str, Any] | None = None, options: Mapping[str, Any] | None = None) -> Service | list[Any]:
    if isinstance(resources, Mapping) and options is None:
        options = resources
        resources = None
    node = Service({"address": f"group.{name}", "type": "group", "name": name, **(options or {})})
    if resources is None:
        return node
    tagged = []
    for item in _flatten(resources):
        if isinstance(item, Service):
            tagged.append(item.with_fields(groupId=name))
        elif isinstance(item, Mapping):
            tagged.append({**item, "groupId": name})
        else:
            tagged.append(item)
    return [node, *tagged]


def ref(resource: Any, output: str) -> dict[str, str]:
    address = resource.address if hasattr(resource, "address") else resource["address"]
    return {"type": "reference", "resource": address, "output": output}


def preserve() -> dict[str, str]:
    return {"type": "preserve"}


def _service_node(name: str, config: Mapping[str, Any]) -> dict[str, Any]:
    source = _normalize_source(config.get("source"), config.get("root") or config.get("rootDirectory"))
    kind = "empty"
    if source:
        kind = {
            "github": "github",
            "image": "docker-image",
            "template": "template",
        }.get(source.get("type"), "empty")
    node: dict[str, Any] = {
        "address": f"service.{name}",
        "type": "service",
        "kind": kind,
        "name": name,
    }
    if source:
        node["source"] = source
    build = _normalize_build(config)
    if build is not None:
        node["build"] = build
    deploy = _normalize_deploy(config)
    if deploy is not None:
        node["deploy"] = deploy
    networking = _normalize_networking(config)
    if networking is not None:
        node["networking"] = networking
    tracing = _normalize_tracing(config.get("tracing"))
    if tracing is not None:
        node["tracing"] = tracing
    cdn = _normalize_cdn(config.get("cdn"))
    if cdn is not None:
        node["cdn"] = cdn
    edge_rules = _normalize_edge_rules(config.get("edgeRules"))
    if edge_rules is not None:
        node["edgeRules"] = edge_rules
    variables = config.get("env") or config.get("variables")
    if variables:
        merged = {**(config.get("variables") or {}), **(config.get("env") or {})}
        node["variables"] = _normalize_variables(merged)
    node.update(_normalize_volume_mounts(config.get("volumeMounts")))
    for key in ("configFile", "parentServiceId", "groupId", "clusterRole", "replicaConfig", "clusterDisplay"):
        if config.get(key) is not None:
            node[key] = config[key]
    return node


def _normalize_source(source: Any, root_directory: str | None) -> dict[str, Any] | None:
    if source is None:
        return {"type": "empty", "rootDirectory": root_directory} if root_directory else None
    if isinstance(source, Mapping) and source.get("type"):
        return _prune({**source, "rootDirectory": source.get("rootDirectory") or root_directory})
    if isinstance(source, Mapping) and source.get("repo"):
        return _prune({"type": "github", "repo": source["repo"], "branch": source.get("branch") or "main", "rootDirectory": root_directory})
    if isinstance(source, Mapping) and source.get("image"):
        return _prune({"type": "image", "image": source["image"], "rootDirectory": root_directory})
    return {"type": "empty", "rootDirectory": root_directory} if root_directory else None


def _normalize_build(config: Mapping[str, Any]) -> dict[str, Any] | None:
    build = config.get("build")
    if isinstance(build, str):
        return {"buildCommand": None} if build == "" else {"buildCommand": build}
    if isinstance(build, Mapping):
        clear_command = "buildCommand" in build and build.get("buildCommand") in (None, "")
        pruned = _prune(dict(build)) or {}
        if clear_command:
            return {**pruned, "buildCommand": None}
        return pruned or None
    return None


def _normalize_deploy(config: Mapping[str, Any]) -> dict[str, Any] | None:
    run = config.get("run") or {}
    deploy = dict(config.get("deploy") or {})
    pre_deploy = config.get("preDeploy", config.get("preDeployCommand", run.get("preDeploy")))
    if isinstance(pre_deploy, str):
        pre_deploy = [pre_deploy]
    replicas = _normalize_replicas(config.get("replicas"), config.get("regions"))
    payload = {
        **deploy,
        "startCommand": config.get("start")
        or config.get("startCommand")
        or run.get("command")
        or deploy.get("startCommand"),
        "preDeployCommand": pre_deploy if pre_deploy is not None else deploy.get("preDeployCommand"),
        "healthcheckPath": config.get("healthcheck")
        or config.get("healthcheckPath")
        or run.get("healthcheck")
        or deploy.get("healthcheckPath"),
        "healthcheckTimeout": config.get("healthcheckTimeout", run.get("healthcheckTimeout", deploy.get("healthcheckTimeout"))),
        **(replicas or {}),
    }
    if replicas and replicas.get("multiRegionConfig"):
        payload["multiRegionConfig"] = replicas["multiRegionConfig"]
    elif deploy.get("multiRegionConfig"):
        payload["multiRegionConfig"] = deploy["multiRegionConfig"]
    return _prune(payload)


def _normalize_replicas(replicas: Any, regions: Any) -> dict[str, Any] | None:
    if isinstance(replicas, int):
        return {"numReplicas": replicas}
    if isinstance(replicas, Mapping):
        return {"multiRegionConfig": _normalize_regions(replicas)}
    if isinstance(regions, Mapping):
        return {"multiRegionConfig": _normalize_regions(regions)}
    return None


def _normalize_regions(regions: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for region, value in regions.items():
        if isinstance(value, int):
            out[region] = {"numReplicas": value}
        else:
            out[region] = _prune(
                {
                    "numReplicas": value.get("count", value.get("replicas")),
                    "stackerAssignment": value.get("stacker"),
                }
            ) or {}
    return out


def _normalize_networking(config: Mapping[str, Any]) -> dict[str, Any] | None:
    domains = config.get("domains")
    custom_domains = None
    if domains:
        custom_domains = {}
        for domain in domains:
            if isinstance(domain, str):
                custom_domains[domain] = {"port": 8080}
            else:
                custom_domains[domain["domain"]] = {"port": domain.get("port") or 8080}
    tcp_proxies = None
    if config.get("tcp"):
        tcp_proxies = {str(port): {} for port in config["tcp"]}
    elif config.get("tcpProxies"):
        tcp_proxies = {str(port): {} for port in config["tcpProxies"]}
    # Declared entries are kept, None ones included; shorthand entries go on top.
    declared = config.get("networking") or {}
    return _prune(
        {
            **declared,
            "customDomains": {**(declared.get("customDomains") or {}), **custom_domains}
            if custom_domains
            else declared.get("customDomains"),
            "tcpProxies": {**(declared.get("tcpProxies") or {}), **tcp_proxies}
            if tcp_proxies
            else declared.get("tcpProxies"),
        }
    )


_TRACING_SWITCHES = ("enabled", "autoInstrumentation")


def _normalize_tracing(tracing: Any) -> dict[str, bool] | None:
    """Per-environment tracing switches, Railway's ``services[id].tracing``.

    Railway only serialises the switches that are on, so a ``None`` switch is
    dropped and an empty block is no block at all.
    """
    if tracing is None:
        return None
    if not isinstance(tracing, Mapping):
        raise ValueError("tracing must be a mapping with `enabled` and/or `autoInstrumentation` booleans.")
    unknown = sorted(str(key) for key in tracing if key not in _TRACING_SWITCHES)
    if unknown:
        raise ValueError(
            f"Unknown tracing field(s): {', '.join(unknown)}. Allowed: {', '.join(_TRACING_SWITCHES)}."
        )
    for key, value in tracing.items():
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"tracing.{key} must be a boolean, got {type(value).__name__}.")
    return _prune(dict(tracing))


def _normalize_cdn(cdn: Any) -> dict[str, Any] | None:
    """Per-environment CDN block, Railway's ``services[id].cdn``.

    Accepts a :class:`ServiceCdn` or a camelCase mapping with the same keys.
    Railway only serialises the knobs that differ from the defaults, so the
    block passes through as written: ``None`` knobs are dropped and an empty
    block is no block at all.
    """
    if cdn is None:
        return None
    if isinstance(cdn, ServiceCdn):
        return cdn.to_graph()
    if not isinstance(cdn, Mapping):
        raise ValueError(
            "cdn must be a ServiceCdn or a mapping with `enabled`, `defaultTtlSeconds`, `htmlCaching`, "
            "`staleWhileRevalidate` and/or `purgeOnDeploy`."
        )
    unknown = sorted(str(key) for key in cdn if key not in _CDN_FIELDS)
    if unknown:
        raise ValueError(f"Unknown cdn field(s): {', '.join(unknown)}. Allowed: {', '.join(_CDN_FIELDS)}.")
    _check_cdn_fields(cdn)
    return _prune(dict(cdn))


def _check_cdn_fields(cdn: Mapping[str, Any]) -> None:
    for key in ("enabled", "staleWhileRevalidate"):
        value = cdn.get(key)
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"cdn.{key} must be a boolean, got {type(value).__name__}.")
    ttl = cdn.get("defaultTtlSeconds")
    if ttl is not None:
        if isinstance(ttl, bool) or not isinstance(ttl, int):
            raise ValueError(f"cdn.defaultTtlSeconds must be an integer, got {type(ttl).__name__}.")
        if ttl < 0:
            raise ValueError(f"cdn.defaultTtlSeconds must not be negative, got {ttl}.")
    for key, allowed in (("htmlCaching", _CDN_HTML_CACHING), ("purgeOnDeploy", _CDN_PURGE_ON_DEPLOY)):
        value = cdn.get(key)
        if value is not None and value not in allowed:
            raise ValueError(f"cdn.{key} must be one of {', '.join(allowed)}, got {value!r}.")


def _normalize_edge_rules(rules: Any) -> list[dict[str, Any]] | None:
    """Per-environment edge rules, Railway's ``services[id].edgeRules``.

    Accepts a list of :class:`EdgeRule` or camelCase mappings with the same
    keys. Backboard canonicalises the list (sorted by priority, defaults
    dropped), so the SDK checks the shape and passes the rules through as
    written. ``None`` means no key; ``[]`` is emitted as-is and means no rules.
    """
    if rules is None:
        return None
    if isinstance(rules, (str, bytes, Mapping)) or not isinstance(rules, Iterable):
        raise ValueError("edgeRules must be a list of EdgeRule or mappings with `priority`, `if` and `then`.")
    out: list[dict[str, Any]] = []
    seen: dict[int, int] = {}
    for index, rule in enumerate(rules):
        label = f"edgeRules[{index}]"
        if isinstance(rule, EdgeRule):
            raw = rule._raw()
        elif isinstance(rule, Mapping):
            raw = dict(rule)
        else:
            raise ValueError(f"{label} must be an EdgeRule or a mapping, got {type(rule).__name__}.")
        _check_edge_rule(raw, label)
        priority = raw["priority"]
        if priority in seen:
            raise ValueError(
                f"{label}.priority {priority} is already used by edgeRules[{seen[priority]}]; "
                "priorities must be unique within a service."
            )
        seen[priority] = index
        out.append(_edge_rule_to_graph(raw))
    return out


def _check_edge_rule(rule: Mapping[str, Any], label: str) -> None:
    unknown = sorted(str(key) for key in rule if key not in _EDGE_RULE_FIELDS)
    if unknown:
        raise ValueError(
            f"Unknown {label} field(s): {', '.join(unknown)}. Allowed: {', '.join(_EDGE_RULE_FIELDS)}."
        )
    priority = rule.get("priority")
    if isinstance(priority, bool) or not isinstance(priority, int):
        got = "missing" if priority is None else type(priority).__name__
        raise ValueError(f"{label}.priority must be an integer, got {got}.")
    description = rule.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError(f"{label}.description must be a string, got {type(description).__name__}.")
    enabled = rule.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError(f"{label}.enabled must be a boolean, got {type(enabled).__name__}.")
    mode = rule.get("mode")
    if mode is not None and mode not in _EDGE_RULE_MODES:
        raise ValueError(f"{label}.mode must be one of {', '.join(_EDGE_RULE_MODES)}, got {mode!r}.")
    if rule.get("if") is None:
        raise ValueError(f"{label}.if is required.")
    _check_edge_rule_expr(rule["if"], f"{label}.if")
    if rule.get("then") is None:
        raise ValueError(f"{label}.then is required.")
    then = rule["then"]
    _check_edge_rule_then(then._raw() if isinstance(then, EdgeRuleThen) else then, f"{label}.then")


def _check_edge_rule_expr(expr: Any, label: str) -> None:
    if not isinstance(expr, Mapping):
        raise ValueError(
            f"{label} must be a mapping: a clause or an and/or/not combinator, got {type(expr).__name__}."
        )
    combinators = [key for key in _EDGE_RULE_COMBINATORS if key in expr]
    if combinators:
        if len(combinators) > 1 or len(expr) > 1:
            raise ValueError(
                f"{label} must be exactly one of and, or, not, got {', '.join(sorted(map(str, expr)))}."
            )
        (key,) = combinators
        if key == "not":
            _check_edge_rule_expr(expr["not"], f"{label}.not")
            return
        children = expr[key]
        if isinstance(children, (str, bytes, Mapping)) or not isinstance(children, Iterable):
            raise ValueError(f"{label}.{key} must be a list of conditions, got {type(children).__name__}.")
        for index, child in enumerate(children):
            _check_edge_rule_expr(child, f"{label}.{key}[{index}]")
        return
    unknown = sorted(str(key) for key in expr if key not in _EDGE_RULE_CLAUSE_FIELDS)
    if unknown:
        raise ValueError(
            f"Unknown {label} field(s): {', '.join(unknown)}. "
            f"A clause has {', '.join(_EDGE_RULE_CLAUSE_FIELDS)}; combinators are {', '.join(_EDGE_RULE_COMBINATORS)}."
        )
    for key in ("attr", "op"):
        value = expr.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label}.{key} must be a non-empty string.")
    value = expr.get("value")
    if isinstance(value, str):
        pass
    elif isinstance(value, (bytes, Mapping)) or not isinstance(value, Iterable):
        raise ValueError(f"{label}.value must be a string or a list of strings, got {type(value).__name__}.")
    elif not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label}.value must be a string or a list of strings.")
    key = expr.get("key")
    if key is not None and not isinstance(key, str):
        raise ValueError(f"{label}.key must be a string, got {type(key).__name__}.")


def _check_edge_rule_then(then: Any, label: str) -> None:
    if not isinstance(then, Mapping):
        raise ValueError(
            f"{label} must be an EdgeRuleThen or a mapping with `action` and `params`, got {type(then).__name__}."
        )
    unknown = sorted(str(key) for key in then if key not in _EDGE_RULE_THEN_FIELDS)
    if unknown:
        raise ValueError(
            f"Unknown {label} field(s): {', '.join(unknown)}. Allowed: {', '.join(_EDGE_RULE_THEN_FIELDS)}."
        )
    action = then.get("action")
    if action not in _EDGE_RULE_ACTIONS:
        raise ValueError(f"{label}.action must be one of {', '.join(_EDGE_RULE_ACTIONS)}, got {action!r}.")
    params = then.get("params")
    if params is not None and not isinstance(params, Mapping):
        raise ValueError(f"{label}.params must be a mapping, got {type(params).__name__}.")


def _edge_rule_to_graph(rule: Mapping[str, Any]) -> dict[str, Any]:
    then = rule["then"]
    return _prune(
        {
            "description": rule.get("description"),
            "priority": rule["priority"],
            "enabled": rule.get("enabled"),
            "mode": rule.get("mode"),
            "if": _edge_rule_expr_to_graph(rule["if"]),
            "then": then.to_graph() if isinstance(then, EdgeRuleThen) else _edge_rule_then_to_graph(then),
        }
    )


def _edge_rule_expr_to_graph(expr: Mapping[str, Any]) -> dict[str, Any]:
    if "not" in expr:
        return {"not": _edge_rule_expr_to_graph(expr["not"])}
    for key in ("and", "or"):
        if key in expr:
            return {key: [_edge_rule_expr_to_graph(child) for child in expr[key]]}
    value = expr["value"]
    return _prune(
        {
            "attr": expr["attr"],
            "op": expr["op"],
            "value": value if isinstance(value, str) else list(value),
            "key": expr.get("key"),
        }
    )


def _edge_rule_then_to_graph(then: Mapping[str, Any]) -> dict[str, Any]:
    params = then.get("params")
    return _prune({"action": then["action"], "params": dict(params) if params is not None else None})


def _normalize_variables(variables: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in variables.items():
        if isinstance(value, str):
            out[key] = {"type": "literal", "value": value}
        elif isinstance(value, Mapping) and "type" in value:
            out[key] = value
        else:
            out[key] = {"type": "raw", "value": value}
    return out


def _normalize_volume_mounts(volume_mounts: Mapping[str, Any] | None) -> dict[str, Any]:
    if not volume_mounts:
        return {}
    raw_mounts: dict[str, Any] = {}
    attachments: dict[str, Any] = {}
    for key, value in volume_mounts.items():
        node = value.to_graph() if hasattr(value, "to_graph") else value
        if isinstance(node, Mapping) and node.get("type") == "volume":
            attachments[node["name"]] = _prune(
                {
                    "volume": node["address"],
                    "mountPath": key,
                    "backupSchedules": node.get("backupSchedules"),
                    "volumeConfig": node.get("config"),
                }
            )
            continue
        raw_mounts[key] = value
    return _prune({"volumeMounts": raw_mounts, "volumeAttachments": attachments}) or {}


_AUTO_UPDATES_TYPES = ("disabled", "patch", "minor")
_AUTO_UPDATES_TAG_MODES = ("semver", "sha")
_AUTO_UPDATES_FIELDS = ("type", "schedule", "tagMode")
_SCHEDULE_WINDOW_KEYS = ("day", "startHour", "endHour")


def _normalize_auto_updates(auto_updates: Any) -> dict[str, Any] | None:
    """Railway's ``source.autoUpdates`` block, validated and camelCased."""
    if auto_updates is None:
        return None
    if not isinstance(auto_updates, Mapping):
        raise ValueError("autoUpdates must be a mapping with `type`, `schedule` and/or `tagMode`.")
    unknown = sorted(str(key) for key in auto_updates if key not in _AUTO_UPDATES_FIELDS)
    if unknown:
        raise ValueError(
            f"Unknown autoUpdates field(s): {', '.join(unknown)}. Allowed: {', '.join(_AUTO_UPDATES_FIELDS)}."
        )
    out: dict[str, Any] = {}
    update_type = auto_updates.get("type")
    if update_type is not None:
        if update_type not in _AUTO_UPDATES_TYPES:
            raise ValueError(
                f"autoUpdates.type must be one of {', '.join(_AUTO_UPDATES_TYPES)}, got {update_type!r}."
            )
        out["type"] = update_type
    tag_mode = auto_updates.get("tagMode")
    if tag_mode is not None:
        if tag_mode not in _AUTO_UPDATES_TAG_MODES:
            raise ValueError(
                f"autoUpdates.tagMode must be one of {', '.join(_AUTO_UPDATES_TAG_MODES)}, got {tag_mode!r}."
            )
        out["tagMode"] = tag_mode
    schedule = auto_updates.get("schedule")
    if schedule is not None:
        out["schedule"] = _normalize_schedule(schedule)
    return _prune(out)


def _normalize_schedule(schedule: Any) -> list[dict[str, int]]:
    if isinstance(schedule, (str, bytes, Mapping)) or not isinstance(schedule, Iterable):
        raise ValueError("autoUpdates.schedule must be a list of ScheduleWindow entries.")
    windows = [_normalize_schedule_window(window) for window in schedule]
    if not windows:
        # An empty schedule stands auto updates down without saying so; use
        # type="disabled" for that.
        raise ValueError("autoUpdates.schedule needs at least one window; use type=\"disabled\" to turn updates off.")
    return windows


def _normalize_schedule_window(window: Any) -> dict[str, int]:
    if isinstance(window, ScheduleWindow):
        return window.to_graph()
    if not isinstance(window, Mapping):
        raise ValueError(
            f"autoUpdates.schedule entries must be ScheduleWindow or a day/startHour/endHour mapping, got {type(window).__name__}."
        )
    unknown = sorted(str(key) for key in window if key not in _SCHEDULE_WINDOW_KEYS)
    missing = [key for key in _SCHEDULE_WINDOW_KEYS if key not in window]
    if unknown or missing:
        raise ValueError(
            "autoUpdates.schedule entries take exactly day, startHour and endHour"
            + (f"; unknown: {', '.join(unknown)}" if unknown else "")
            + (f"; missing: {', '.join(missing)}" if missing else "")
            + "."
        )
    return ScheduleWindow(window["day"], window["startHour"], window["endHour"]).to_graph()


def _check_int(value: Any, name: str, low: int, high: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"ScheduleWindow {name} must be an integer, got {type(value).__name__}.")
    if not low <= value <= high:
        raise ValueError(f"ScheduleWindow {name} must be between {low} and {high}, got {value}.")


def _supports_image_auto_updates(image_name: str) -> bool:
    normalized = image_name.strip().lower()
    if not normalized:
        return False
    if "/" not in normalized:
        return True
    registry = normalized.split("/", 1)[0]
    return (
        ("." not in registry and ":" not in registry and registry != "localhost")
        or registry in {"docker.io", "ghcr.io"}
    )


def _flatten(items: Iterable[Any] | None) -> list[Any]:
    out: list[Any] = []
    for item in items or []:
        if isinstance(item, (list, tuple)):
            out.extend(_flatten(item))
        else:
            out.append(item)
    return out


def _to_graph(item: Any) -> Any:
    if hasattr(item, "to_graph"):
        return item.to_graph()
    return item


def _prune(value: Any) -> Any:
    if value is None or not isinstance(value, Mapping):
        return value
    entries = [(key, child) for key, child in value.items() if child is not None]
    if not entries:
        return None
    return dict(entries)
