#!/usr/bin/env python3
"""Generate a Helmfile from Compose services and explicit chart conventions."""

from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

import jinja2
import yaml
from tqdm import tqdm


DEFAULT_ENV_VARS = {
    "DISPLAY",
    "DOCKER_GID",
    "DOCKER_UID",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "NVIDIA_DRIVER_CAPABILITIES",
    "NVIDIA_VISIBLE_DEVICES",
    "__NV_PRIME_RENDER_OFFLOAD",
    "__GLX_VENDOR_LIBRARY_NAME",
    "XAUTHORITY",
    # handled separately after Compose interpolation and service-name mapping
    "ZENOH_CONFIG_OVERRIDE",
}

IGNORED_VOLUME_TARGETS = {"/etc/localtime", "/etc/timezone", "/dev/null"}

# Generated values target the openadservice base chart. Charts built on it
# nest these values under this key.
VALUES_ROOT = "openadservice"
# Images tagged latest (or latest-slim, latest-dev, ...) are default-branch
# builds. Their chart is the newest <X.Y.Z>-main version in the registry.
LATEST_IMAGE_TAG = re.compile(r"latest(?:-[A-Za-z0-9]+)*")
MAIN_CHART_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)-main")
# Mounted YAML files containing this key become the chart's ROS parameter file.
ROS_PARAM_FILE_MARKER = "ros__parameters"
ROS_PARAM_FILE_NAME = "params.yml"
HELPERS_TEMPLATE = "templates/_helpers.tpl"

CHART_MAP_KEYS = {"excluded_profiles", "services", "volumes"}
SERVICE_MAPPING_KEYS = {
    "chart", "version", "values", "ros_params", "port_policies", "volume_policies",
    "inherit_defaults",
}
# Compose named volumes become PersistentVolumeClaims created by this release.
VOLUMES_RELEASE = "volumes"
VOLUME_SETTING_KEYS = {"size", "storage_class", "access_mode"}
# Compose has no size or storage class; omitting the storage class selects the
# cluster's default StorageClass.
DEFAULT_VOLUME_SETTINGS = {"size": "10Gi", "access_mode": "ReadWriteOnce"}
VOLUME_ACCESS_MODES = {
    "ReadWriteOnce", "ReadOnlyMany", "ReadWriteMany", "ReadWriteOncePod",
}
STORAGE_QUANTITY = re.compile(r"\d+(?:\.\d+)?(?:[KMGTPE]i|[kMGTPE])?")
# First openadservice version that mounts PersistentVolumeClaims.
PVC_BASE_CHART_VERSION = "1.3.2"
# Environment variables read when Helmfile runs.
# Prefix for release and resource names, so several stacks share a namespace.
NAME_PREFIX_ENV = "DEPLOYMENT_PREFIX"
# Kubernetes node (kubernetes.io/hostname) that runs all pods.
NODE_ENV = "NODE"
# Absolute path of the Compose directory on the node; root of hostPath mounts.
HOST_PATH_ROOT_ENV = "PROJECT_PATH"


class ConversionError(RuntimeError):
    """Raised when conversion cannot produce a complete output."""

    def __init__(self, message: str, *, reported: bool = False) -> None:
        super().__init__(message)
        self.reported = reported


class ChartUnavailableError(ConversionError):
    """Raised when no OCI chart exists for a derived chart reference."""


class ComposeSourceLoader(yaml.SafeLoader):
    """Read source fields inspected alongside the resolved Compose config."""


def _construct_compose_override(loader: ComposeSourceLoader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


ComposeSourceLoader.add_constructor("!override", _construct_compose_override)


@dataclass(frozen=True)
class ChartRef:
    """Resolved OCI Helm chart reference."""

    url: str
    version: str

    @property
    def values_root(self) -> str | None:
        """Key of the openadservice values; None for the base chart itself."""
        # OCI chart references end with the chart name.
        return None if self.url.rsplit("/", 1)[-1] == VALUES_ROOT else VALUES_ROOT


@dataclass
class ConvertedService:
    """Helmfile and values representation of one Compose service."""

    name: str
    release_name: str
    chart: ChartRef
    values_dir: str
    profiles: tuple[str, ...] = ()
    values: dict[str, Any] = field(default_factory=dict)
    # Chart map values beside the openadservice values.
    parent_values: dict[str, Any] = field(default_factory=dict)
    param_source: Path | None = None
    param_filename: str | None = None
    ros_params: dict[str, Any] = field(default_factory=dict)
    config_sources: dict[str, Path] = field(default_factory=dict)
    file_sources: dict[str, Path] = field(default_factory=dict)
    directory_sources: dict[str, Path] = field(default_factory=dict)
    runtime_environment: dict[str, str] = field(default_factory=dict)
    runtime_command: list[str] | None = None
    runtime_args: list[str] | None = None
    uses_name_helper: bool = False
    # Compose named volumes whose PersistentVolumeClaims the service mounts.
    volume_claims: tuple[str, ...] = ()
    warnings: list[str] = field(default_factory=list)


class ComposeToHelmfileConverter:
    """Convert all services from a resolved Compose project."""

    def __init__(
        self,
        compose_file: Path,
        profiles: list[str],
        output_dir: Path,
        verbose: bool = False,
        env_file: Path | None = None,
        chart_map: Path | None = None,
        active_profiles_only: bool = False,
    ) -> None:
        self.compose_file = compose_file.resolve()
        self.compose_dir = self.compose_file.parent
        self.env_file = (env_file.resolve() if env_file else self.compose_dir / ".env")
        self.profiles = profiles
        self.active_profiles_only = active_profiles_only
        self.output_dir = output_dir.resolve()
        self.verbose = verbose
        self.chart_values_cache: dict[tuple[str, str], dict[str, Any]] = {}
        # None if a fetched chart's PVC support is unknown.
        self.chart_pvc_support: dict[tuple[str, str], bool | None] = {}
        # Top-level volumes of the resolved Compose project.
        self.compose_volumes: dict[str, Any] = {}
        self.registry_tags_cache: dict[str, list[str]] = {}
        self.raw_services: dict[str, dict[str, Any]] = {}
        self.resolved_services: dict[str, dict[str, Any]] = {}
        self.raw_service_sources: dict[str, Path] = {}
        self.source_service_counts: dict[Path, int] = {}
        self.chart_map: dict[str, Any] = {}
        if chart_map:
            if not chart_map.is_file():
                raise ConversionError(f"chart map not found: {chart_map}")
            loaded_map = yaml.safe_load(chart_map.read_text()) or {}
            if not isinstance(loaded_map, dict):
                raise ConversionError("chart map must be a mapping")
            unknown_keys = sorted(set(loaded_map) - CHART_MAP_KEYS)
            if unknown_keys:
                raise ConversionError(
                    "unknown chart map keys: " + ", ".join(map(str, unknown_keys))
                )
            self.chart_map = loaded_map
        self.service_mappings = self.chart_map.get("services", {})
        if not isinstance(self.service_mappings, dict):
            raise ConversionError("services must be a mapping")
        self.port_policies: dict[str, dict[int, str]] = {}
        for name in ["_defaults", *(name for name in self.service_mappings if name != "_defaults")]:
            mapping = self.service_mappings.get(name, {})
            if not isinstance(mapping, dict):
                raise ConversionError(f"{name}: service mapping must be a mapping")
            if "inherit_defaults" in mapping:
                if name == "_defaults":
                    raise ConversionError("_defaults: inherit_defaults is only supported on services")
                if not isinstance(mapping["inherit_defaults"], bool):
                    raise ConversionError(f"{name}: inherit_defaults must be a boolean")
            mapping = self._service_mapping(name)
            if (
                not isinstance(mapping, dict)
                or bool(mapping.get("chart")) != bool(mapping.get("version"))
            ):
                raise ConversionError(
                    f"{name}: chart and version must be provided together"
                )
            unknown_keys = sorted(set(mapping) - SERVICE_MAPPING_KEYS)
            if unknown_keys:
                raise ConversionError(
                    f"{name}: unknown service keys: " + ", ".join(map(str, unknown_keys))
                )
            if not isinstance(mapping.get("ros_params", {}), dict):
                raise ConversionError(f"{name}: ros_params must be a mapping")
            if not isinstance(mapping.get("values", {}), dict):
                raise ConversionError(f"{name}: chart values must be a mapping")
            mounts = mapping.get("volume_policies", {})
            if not isinstance(mounts, dict) or any(
                not isinstance(target, str) or not target.startswith("/")
                or mode not in ("copy", "bind")
                for target, mode in mounts.items()
            ):
                raise ConversionError(
                    f"{name}: volume_policies must map absolute mount paths "
                    "to copy or bind"
                )
            policies = mapping.get("port_policies", {})
            if not isinstance(policies, dict):
                raise ConversionError(f"{name}: port_policies must be a mapping")
            self.port_policies[name] = {}
            for port, mode in policies.items():
                if (
                    isinstance(port, bool)
                    or not isinstance(port, (int, str))
                    or not str(port).isdigit()
                    or not 1 <= int(port) <= 65535
                    or mode not in ("hostPort", "nodePort")
                ):
                    raise ConversionError(
                        f"{name}: port_policies must map published ports (1-65535) "
                        "to hostPort or nodePort"
                    )
                if int(port) in self.port_policies[name]:
                    raise ConversionError(f"{name}: duplicate port policy for {port}")
                self.port_policies[name][int(port)] = mode
        excluded_profiles = self.chart_map.get("excluded_profiles", [])
        if (
            not isinstance(excluded_profiles, list)
            or not all(isinstance(profile, str) for profile in excluded_profiles)
        ):
            raise ConversionError("excluded_profiles must be a list of profile names")
        self.excluded_profiles = frozenset(excluded_profiles)
        self.volume_settings = self.chart_map.get("volumes", {})
        if not isinstance(self.volume_settings, dict):
            raise ConversionError("volumes must be a mapping")
        for name, settings in self.volume_settings.items():
            if not isinstance(settings, dict):
                raise ConversionError(f"volumes.{name}: settings must be a mapping")
            unknown_keys = sorted(set(settings) - VOLUME_SETTING_KEYS)
            if unknown_keys:
                raise ConversionError(
                    f"volumes.{name}: unknown keys: " + ", ".join(map(str, unknown_keys))
                )
            size = settings.get("size", DEFAULT_VOLUME_SETTINGS["size"])
            if not isinstance(size, str) or not STORAGE_QUANTITY.fullmatch(size):
                raise ConversionError(
                    f"volumes.{name}: size must be a storage quantity such as 10Gi"
                )
            storage_class = settings.get("storage_class", "default")
            if not isinstance(storage_class, str) or not storage_class:
                raise ConversionError(f"volumes.{name}: storage_class must be a name")
            if settings.get("access_mode", "ReadWriteOnce") not in VOLUME_ACCESS_MODES:
                raise ConversionError(
                    f"volumes.{name}: access_mode must be one of "
                    + ", ".join(sorted(VOLUME_ACCESS_MODES))
                )

        template_dir = Path(__file__).resolve().parent.parent / "templates"
        self.jinja_env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(template_dir)),
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
        self.jinja_env.filters["yaml_scalar"] = self._yaml_scalar
        self.jinja_env.filters["go_string"] = self._go_string

    def _service_mapping(self, service_name: str) -> dict[str, Any]:
        mapping = self.service_mappings.get(service_name, {})
        return self._merge_values(
            self.service_mappings.get("_defaults", {}) if mapping.get("inherit_defaults", True) else {},
            mapping,
        )

    def _volume_policy(self, service_name: str, target: str) -> str | None:
        return self._service_mapping(service_name).get("volume_policies", {}).get(target)

    def _volume_setting(self, volume_name: str) -> dict[str, Any]:
        return {
            **DEFAULT_VOLUME_SETTINGS,
            **self.volume_settings.get("_defaults", {}),
            **self.volume_settings.get(volume_name, {}),
        }

    @staticmethod
    def _merge_values(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(base)
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = ComposeToHelmfileConverter._merge_values(
                    result[key], value
                )
            else:
                result[key] = copy.deepcopy(value)
        return result

    @staticmethod
    def _contains_host_expression(value: Any) -> bool:
        return isinstance(value, str) and re.search(r"(?<!\$)\$\{", value) is not None

    @staticmethod
    def _go_string(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    def _compose_expression(self, value: str) -> str:
        """Translate Compose interpolation into a Helmfile Go-template expression."""
        parts: list[str] = []
        literal: list[str] = []
        index = 0

        def flush_literal() -> None:
            if literal:
                parts.append(self._go_string("".join(literal).replace("$$", "$")))
                literal.clear()

        while index < len(value):
            if value.startswith("$${", index):
                literal.append("${")
                index += 3
                continue
            if not value.startswith("${", index):
                literal.append(value[index])
                index += 1
                continue
            flush_literal()
            depth = 1
            end = index + 2
            while end < len(value) and depth:
                if value.startswith("${", end):
                    depth += 1
                    end += 2
                    continue
                if value[end] == "}":
                    depth -= 1
                end += 1
            if depth:
                raise ConversionError(f"unterminated Compose expression: {value}")
            body = value[index + 2:end - 1]
            match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(:?[-+?])?(.*)", body, re.S)
            if not match:
                raise ConversionError(f"unsupported Compose expression: ${{{body}}}")
            name, operator, word = match.groups()
            variable = f'(env {self._go_string(name)})'
            fallback = self._compose_expression(word) if word else '""'
            if operator in (":-", "-"):
                expression = f"(default {fallback} {variable})"
            elif operator in (":+", "+"):
                expression = f"(ternary {fallback} \"\" (not (empty {variable})))"
            elif operator in (":?", "?"):
                message = word or f"{name} is required"
                expression = f"(required {self._go_string(message)} {variable})"
            else:
                expression = variable
            parts.append(expression)
            index = end
        flush_literal()
        if not parts:
            return '""'
        if len(parts) == 1:
            return parts[0]
        return '(printf "' + "%s" * len(parts) + '" ' + " ".join(parts) + ")"

    @staticmethod
    def _environment_mapping(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        result: dict[str, Any] = {}
        if isinstance(value, list):
            for item in value:
                if not isinstance(item, str):
                    continue
                key, separator, item_value = item.partition("=")
                result[key] = item_value if separator else None
        return result

    @classmethod
    def _merge_raw_service(cls, base: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(base)
        for key, value in child.items():
            if key == "extends":
                continue
            if key == "environment":
                result[key] = {
                    **cls._environment_mapping(result.get(key)),
                    **cls._environment_mapping(value),
                }
            elif isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = cls._merge_raw_service(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    def _load_raw_service(
        self,
        compose_path: Path,
        service_name: str,
        seen: set[tuple[Path, str]] | None = None,
    ) -> dict[str, Any]:
        compose_path = compose_path.resolve()
        seen = set() if seen is None else seen
        marker = (compose_path, service_name)
        if marker in seen:
            raise ConversionError(f"cyclic Compose extends for {service_name}")
        seen.add(marker)
        try:
            document = yaml.load(
                compose_path.read_text(encoding="utf-8"), Loader=ComposeSourceLoader
            ) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConversionError(f"cannot read Compose source {compose_path}: {exc}") from exc
        services = document.get("services", {}) if isinstance(document, dict) else {}
        service = services.get(service_name, {}) if isinstance(services, dict) else {}
        if not isinstance(service, dict):
            return {}
        parent: dict[str, Any] = {}
        extends = service.get("extends")
        if isinstance(extends, dict) and extends.get("service"):
            parent_path = compose_path.parent / str(extends.get("file", compose_path.name))
            parent = self._load_raw_service(parent_path, str(extends["service"]), seen)
        return self._merge_raw_service(parent, service)

    def _discover_raw_services(self) -> dict[str, dict[str, Any]]:
        discovered: dict[str, dict[str, Any]] = {}
        visited: set[Path] = set()

        def visit(path: Path) -> None:
            path = path.resolve()
            if path in visited:
                return
            visited.add(path)
            try:
                document = yaml.load(
                    path.read_text(encoding="utf-8"), Loader=ComposeSourceLoader
                ) or {}
            except (OSError, yaml.YAMLError) as exc:
                raise ConversionError(f"cannot read Compose source {path}: {exc}") from exc
            if not isinstance(document, dict):
                return
            includes = document.get("include", [])
            if not isinstance(includes, list):
                includes = [includes]
            for include in includes:
                include_path = include.get("path") if isinstance(include, dict) else include
                if isinstance(include_path, list):
                    for item in include_path:
                        visit(path.parent / str(item))
                elif include_path:
                    visit(path.parent / str(include_path))
            services = document.get("services", {})
            if not isinstance(services, dict):
                return
            self.source_service_counts[path] = len(services)
            for name in services:
                raw = self._load_raw_service(path, str(name))
                discovered[str(name)] = self._merge_raw_service(discovered.get(str(name), {}), raw)
                self.raw_service_sources[str(name)] = path

        visit(self.compose_file)
        return discovered

    def _compose_values_location(
        self, service_name: str, release_name: str
    ) -> str:
        source = self.raw_service_sources.get(service_name)
        if source is None:
            return f"other/{release_name}"
        try:
            parent = source.parent.relative_to(self.compose_dir)
        except ValueError:
            return f"other/{release_name}"
        if parent == Path("."):
            return release_name
        if self.source_service_counts.get(source) == 1:
            return parent.as_posix()
        return (parent / release_name).as_posix()

    @staticmethod
    def _sanitize_name(name: str) -> str:
        value = re.sub(r"[_.]", "-", name.lower())
        value = re.sub(r"[^a-z0-9-]", "", value)
        value = re.sub(r"-+", "-", value).strip("-")
        return value or "service"

    def _release_name(self, service_name: str) -> str:
        short_name = self._sanitize_name(service_name.split(".")[-1])
        collisions = sum(
            self._sanitize_name(name.split(".")[-1]) == short_name
            for name in self.raw_services
        )
        return self._sanitize_name(service_name) if collisions > 1 else short_name

    @staticmethod
    def _yaml_scalar(value: Any) -> str:
        rendered = yaml.safe_dump(
            value,
            default_flow_style=True,
            allow_unicode=True,
            sort_keys=False,
        ).strip()
        if rendered.endswith("\n..."):
            rendered = rendered[:-4]
        return rendered

    @staticmethod
    def _coerce_scalar(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        lowered = value.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        if lowered in {"null", "~"}:
            return None
        if re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)", value):
            return int(value)
        if re.fullmatch(r"[-+]?(?:[0-9]+\.[0-9]*|[0-9]*\.[0-9]+)", value):
            return float(value)
        return value

    @staticmethod
    def _normalize_command(value: Any) -> list[str]:
        if value is None:
            return []
        items = value if isinstance(value, list) else [value]
        normalized: list[str] = []
        for item in items:
            text = (
                str(item)
                .replace("$$", "$")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
            if text:
                normalized.append(text)
        return normalized

    @staticmethod
    def _normalize_raw_command(value: Any) -> list[str]:
        if value is None:
            return []
        items = value if isinstance(value, list) else [value]
        normalized: list[str] = []
        for item in items:
            text = str(item).replace("\r\n", "\n").replace("\r", "\n")
            text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
            if text:
                normalized.append(text)
        return normalized

    @staticmethod
    def _commands_equal(left: list[str], right: list[str]) -> bool:
        def comparable(items: list[str]) -> list[str]:
            return [re.sub(r"\s+", " ", item).strip() for item in items]

        return comparable(left) == comparable(right)

    def _compose_command(
        self, compose_file: Path, profiles: list[str] | None = None
    ) -> list[str]:
        command = [
            "docker",
            "compose",
            "--env-file",
            str(self.env_file),
            "-f",
            str(compose_file),
        ]
        for profile in self.profiles if profiles is None else profiles:
            command.extend(["--profile", profile])
        command.extend(["config", "--format", "yaml"])
        return command

    def _resolve_compose(
        self, compose_file: Path, profiles: list[str] | None = None
    ) -> dict[str, Any]:
        try:
            result = subprocess.run(
                self._compose_command(compose_file, profiles),
                cwd=self.compose_dir,
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise ConversionError("docker compose is not available") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise ConversionError(
                f"failed to resolve {compose_file}: {detail}"
            ) from exc

        try:
            data = yaml.safe_load(result.stdout)
        except yaml.YAMLError as exc:
            raise ConversionError(
                f"docker compose returned invalid YAML for {compose_file}: {exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
            raise ConversionError(
                f"docker compose returned no services for {compose_file}"
            )
        return data

    def _chart_ref(self, service_name: str, image: str) -> ChartRef:
        mapping = self._service_mapping(service_name)
        if mapping and mapping.get("chart"):
            return ChartRef(
                mapping["chart"], str(mapping["version"]),
            )
        gitlab_match = re.fullmatch(
            r"(?P<registry>(?:registry\.)?gitlab\.[^/:]+(?::\d+)?)/"
            r"(?P<repository>[^:@]+):(?P<tag>[^@]+)(?:@.+)?",
            image,
        )
        if gitlab_match:
            registry, repository, tag = gitlab_match.group("registry", "repository", "tag")
            chart_name = self._sanitize_name(repository.rsplit("/", 1)[-1])
            return ChartRef(
                url=f"oci://{registry}/{repository}/helm/{chart_name}",
                version=tag.removeprefix("v"),
            )
        match = re.fullmatch(
            r"ghcr\.io/(?P<owner>[^/]+)/(?P<repository>[^:@]+):"
            r"(?P<tag>[^@]+)(?:@.+)?",
            image,
        )
        if not match:
            raise ConversionError(
                f"{service_name}: unsupported image '{image}'; "
                "add an explicit chart mapping"
            )

        tag = match.group("tag")
        chart_name = self._sanitize_name(match.group("repository"))
        chart_repository = (
            f"{match.group('owner')}/{match.group('repository')}/helm/{chart_name}"
        )
        if LATEST_IMAGE_TAG.fullmatch(tag):
            return ChartRef(
                url=f"oci://ghcr.io/{chart_repository}",
                version=self._latest_main_chart_version(chart_repository),
            )
        version_match = re.match(r"v?(\d+\.\d+\.\d+)", tag)
        version = (
            version_match.group(1)
            if version_match
            else (tag[1:] if tag.startswith("v") else tag)
        )
        if not version:
            raise ConversionError(
                f"{service_name}: image '{image}' has no usable version tag"
            )
        return ChartRef(url=f"oci://ghcr.io/{chart_repository}", version=version)

    def _latest_main_chart_version(self, repository: str) -> str:
        versions = [
            match
            for tag in self._registry_tags(repository)
            if (match := MAIN_CHART_VERSION.fullmatch(tag))
        ]
        if not versions:
            raise ChartUnavailableError(
                f"no -main chart available at oci://ghcr.io/{repository}; "
                "add an explicit chart mapping"
            )
        return max(versions, key=lambda match: tuple(map(int, match.groups()))).group(0)

    def _registry_tags(self, repository: str) -> list[str]:
        if repository in self.registry_tags_cache:
            return self.registry_tags_cache[repository]
        try:
            with urllib.request.urlopen(
                f"https://ghcr.io/token?scope=repository:{repository}:pull",
                timeout=30,
            ) as response:
                token = json.load(response)["token"]
            request = urllib.request.Request(
                f"https://ghcr.io/v2/{repository}/tags/list?n=1000",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                tags = json.load(response).get("tags") or []
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ChartUnavailableError(
                    f"no chart available at oci://ghcr.io/{repository}; "
                    "add an explicit chart mapping"
                ) from exc
            raise ConversionError(
                f"cannot list chart versions of ghcr.io/{repository}: {exc}"
            ) from exc
        except (OSError, ValueError, KeyError) as exc:
            raise ConversionError(
                f"cannot list chart versions of ghcr.io/{repository}: {exc}"
            ) from exc
        self.registry_tags_cache[repository] = tags
        return tags

    @staticmethod
    def _archive_root(archive: tarfile.TarFile) -> str:
        roots = [
            member.name.rsplit("/", 1)[0]
            for member in archive.getmembers()
            if member.isfile()
            and len(PurePosixPath(member.name).parts) == 2
            and PurePosixPath(member.name).name == "Chart.yaml"
        ]
        if len(roots) != 1:
            raise ConversionError("chart archive must contain one root Chart.yaml")
        return roots[0]

    @staticmethod
    def _read_chart_yaml(
        archive: tarfile.TarFile, root: str, path: str
    ) -> dict[str, Any]:
        try:
            source = archive.extractfile(f"{root}/{path}")
        except KeyError:
            return {}
        if source is None:
            raise ConversionError(f"chart entry is not a file: {path}")
        with source:
            data = yaml.safe_load(source) or {}
        if not isinstance(data, dict):
            raise ConversionError(f"chart entry must be a mapping: {path}")
        return data

    @classmethod
    def _bundled_base_charts(
        cls, archive: tarfile.TarFile, root: str
    ) -> Iterator[tuple[tarfile.TarFile, str]]:
        """Yield the archive and root of each bundled openadservice dependency."""
        for dependency in cls._read_chart_yaml(archive, root, "Chart.yaml").get(
            "dependencies", []
        ):
            name = dependency["name"]
            if dependency.get("alias", name) != VALUES_ROOT:
                continue
            unpacked_root = f"{root}/charts/{name}"
            if f"{unpacked_root}/Chart.yaml" in archive.getnames():
                yield archive, unpacked_root
                continue
            for member in archive.getmembers():
                if (
                    not member.isfile()
                    or PurePosixPath(member.name).parent != PurePosixPath(root) / "charts"
                    or not PurePosixPath(member.name).name.startswith(f"{name}-")
                    or not member.name.endswith(".tgz")
                ):
                    continue
                with archive.extractfile(member) as source:
                    with tarfile.open(fileobj=io.BytesIO(source.read()), mode="r:gz") as child:
                        yield child, cls._archive_root(child)
                break
            else:
                raise ConversionError(f"chart has no bundled dependency: {name}")

    @classmethod
    def _chart_values(cls, archive: tarfile.TarFile, root: str) -> dict[str, Any]:
        """Include the bundled base chart's defaults, then apply parent values."""
        values = cls._read_chart_yaml(archive, root, "values.yaml")
        for base_archive, base_root in cls._bundled_base_charts(archive, root):
            base_values = cls._chart_values(base_archive, base_root)
            overrides = values.get(VALUES_ROOT, {})
            if isinstance(overrides, dict):
                values[VALUES_ROOT] = cls._merge_values(base_values, overrides)
        return values

    @classmethod
    def _supports_pvc_volumes(
        cls, archive: tarfile.TarFile, root: str
    ) -> bool | None:
        """Whether the chart's openadservice templates mount PVC volumes."""
        if cls._read_chart_yaml(archive, root, "Chart.yaml").get("name") == VALUES_ROOT:
            try:
                source = archive.extractfile(f"{root}/templates/deployment.yaml")
            except KeyError:
                return None
            if source is None:
                return None
            with source:
                return b"persistentVolumeClaim" in source.read()
        for base_archive, base_root in cls._bundled_base_charts(archive, root):
            return cls._supports_pvc_volumes(base_archive, base_root)
        return None

    def _chart_defaults(self, chart: ChartRef) -> dict[str, Any]:
        key = (chart.url, chart.version)
        if key in self.chart_values_cache:
            return self.chart_values_cache[key]
        with tempfile.TemporaryDirectory(prefix="compose-to-helmfile-chart-") as temp_dir:
            defaults = self._fetch_chart_defaults(chart, Path(temp_dir))
        self.chart_values_cache[key] = defaults
        return defaults

    def _fetch_chart_defaults(self, chart: ChartRef, destination: Path) -> dict[str, Any]:
        command = [
            "helm",
            "pull",
            chart.url,
            "--version",
            chart.version,
            "--destination",
            str(destination),
        ]
        try:
            subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise ConversionError("helm is not available") from exc
        except subprocess.CalledProcessError as first_exc:
            with tempfile.TemporaryDirectory(
                prefix="compose-to-helmfile-helm-"
            ) as temp_dir:
                registry_config = Path(temp_dir) / "registry.json"
                registry_config.write_text(
                    json.dumps({"auths": {}}),
                    encoding="utf-8",
                )
                environment = os.environ.copy()
                environment["HELM_REGISTRY_CONFIG"] = str(registry_config)
                try:
                    subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        check=True,
                        env=environment,
                    )
                except subprocess.CalledProcessError as retry_exc:
                    detail = (
                        retry_exc.stderr
                        or retry_exc.stdout
                        or first_exc.stderr
                        or first_exc.stdout
                        or str(retry_exc)
                    ).strip()
                    if re.search(
                        r"(?:manifest unknown|name unknown|not found)",
                        detail,
                        flags=re.IGNORECASE,
                    ):
                        raise ChartUnavailableError(
                            f"no chart available at {chart.url} "
                            f"{chart.version}; add an explicit chart mapping"
                        ) from retry_exc
                    raise ConversionError(
                        f"failed to load values for {chart.url} "
                        f"{chart.version}: {detail}"
                    ) from retry_exc

        archives = list(destination.glob("*.tgz"))
        if len(archives) != 1:
            raise ConversionError(f"expected one downloaded chart for {chart.url}")
        try:
            with tarfile.open(archives[0], mode="r:gz") as archive:
                root = self._archive_root(archive)
                values = self._chart_values(archive, root)
                self.chart_pvc_support[(chart.url, chart.version)] = (
                    self._supports_pvc_volumes(archive, root)
                )
        except (OSError, tarfile.TarError, yaml.YAMLError) as exc:
            raise ConversionError(
                f"cannot read chart {chart.url} {chart.version}: {exc}"
            ) from exc
        defaults = values if chart.values_root is None else values.get(chart.values_root)
        if not isinstance(defaults, dict):
            raise ConversionError(
                f"chart {chart.url} {chart.version} is not based on {VALUES_ROOT}"
            )
        return defaults

    @staticmethod
    def _detect_gpu(service: dict[str, Any]) -> bool:
        devices = (
            service.get("deploy", {})
            .get("resources", {})
            .get("reservations", {})
            .get("devices", [])
        )
        return any(
            isinstance(device, dict)
            and device.get("driver") == "nvidia"
            and "gpu" in device.get("capabilities", [])
            for device in devices
        )

    @staticmethod
    def _detect_x11(service: dict[str, Any]) -> bool:
        environment = service.get("environment", {})
        if isinstance(environment, dict) and (
            "DISPLAY" in environment or "XAUTHORITY" in environment
        ):
            return True
        for volume in service.get("volumes", []):
            if not isinstance(volume, dict):
                continue
            target = str(volume.get("target", ""))
            if "/tmp/.X11-unix" in target or ".Xauthority" in target:
                return True
        return False

    def _environment(
        self,
        service_name: str,
        service: dict[str, Any],
        defaults: dict[str, Any],
        ignored_keys: set[str] | None = None,
    ) -> dict[str, Any]:
        raw_environment = service.get("environment", {})
        if not isinstance(raw_environment, dict):
            return {}
        ignored_keys = ignored_keys or set()
        chart_environment = defaults.get("env", {})
        if not isinstance(chart_environment, dict):
            chart_environment = {}

        source_environment = self._environment_mapping(
            self.raw_services.get(service_name, {}).get("environment")
        )
        ordered_keys = list(source_environment) + [
            key for key in raw_environment if key not in source_environment
        ]
        result: dict[str, Any] = {}
        for key in ordered_keys:
            if (
                key not in raw_environment
                or key in DEFAULT_ENV_VARS
                or key in ignored_keys
                or raw_environment[key] is None
            ):
                continue
            value = self._coerce_scalar(raw_environment[key])
            default_value = self._coerce_scalar(chart_environment.get(key))
            source_value = source_environment.get(key)
            service_host = self._service_host(value)
            if (
                key in chart_environment
                and value == default_value
                and not (
                    isinstance(source_value, str)
                    and self._contains_host_expression(source_value)
                )
                # kept for the deployment prefix applied by _translate_service_urls
                and not (service_host and service_host[1] in self.raw_services)
            ):
                continue
            result[key] = value
        return result

    def _ports(
        self, service: dict[str, Any], service_name: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ports: list[dict[str, Any]] = []
        expose: list[dict[str, Any]] = []
        for item in service.get("ports", []):
            if not isinstance(item, dict) or item.get("target") is None:
                continue
            entry = {
                "targetPort": int(item["target"]),
                "protocol": str(item.get("protocol", "tcp")).upper(),
            }
            expose.append(entry.copy())
            if item.get("published") is not None:
                published = int(item["published"])
                mode = self.port_policies.get(
                    service_name, self.port_policies.get("_defaults", {})
                ).get(published, "hostPort")
                entry[mode] = published
                ports.append(entry)
        for item in service.get("expose", []):
            if isinstance(item, int):
                expose.append({"targetPort": item, "protocol": "TCP"})
            elif isinstance(item, str):
                port_text, _, protocol = item.partition("/")
                expose.append(
                    {
                        "targetPort": int(port_text),
                        "protocol": (protocol or "tcp").upper(),
                    }
                )
        ports.sort(
            key=lambda item: (
                item.get("hostPort", item.get("nodePort", 0)),
                item["targetPort"],
                item["protocol"],
            )
        )
        expose = list({(item["targetPort"], item["protocol"]): item for item in expose}.values())
        expose.sort(key=lambda item: (item["targetPort"], item["protocol"]))
        return ports, expose

    @staticmethod
    def _zenoh_settings(override: str) -> list[tuple[str, str]]:
        """Split overrides without splitting semicolons inside JSON strings."""
        settings: list[tuple[str, str]] = []
        start = 0
        quoted = escaped = False
        for index, char in enumerate(override + ";"):
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif char == ";" and not quoted:
                setting = override[start:index].strip()
                start = index + 1
                if setting:
                    key, separator, value = setting.partition("=")
                    if not separator:
                        raise ConversionError(f"invalid Zenoh override: {setting}")
                    settings.append((key.strip(), value.strip()))
        if quoted:
            raise ConversionError("unterminated string in Zenoh override")
        return settings

    def _zenoh_config(self, override: str) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        for key, value in self._zenoh_settings(override):
            try:
                settings[key] = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ConversionError(f"Zenoh override {key} must use a JSON value") from exc
        return settings

    @staticmethod
    def _map_zenoh_endpoints(value: Any, transform: Callable[[str], str]) -> Any:
        if isinstance(value, str):
            return transform(value)
        if isinstance(value, list):
            return [
                ComposeToHelmfileConverter._map_zenoh_endpoints(item, transform)
                for item in value
            ]
        if isinstance(value, dict):
            return {
                key: ComposeToHelmfileConverter._map_zenoh_endpoints(item, transform)
                for key, item in value.items()
            }
        raise ConversionError("Zenoh endpoints must contain strings, lists or mappings")

    @staticmethod
    def _zenoh_network_endpoint(endpoint: str) -> re.Match[str] | None:
        return re.fullmatch(
            r"(?P<transport>tcp|udp|tls|quic|ws|wss)/"
            r"(?P<host>\[[^\]]+\]|[^:/?#]+):(?P<port>\d+)(?P<options>.*)",
            endpoint,
        )

    def _zenoh_listener_ports(self, settings: dict[str, Any]) -> list[dict[str, Any]]:
        if "listen/endpoints" not in settings:
            return []
        endpoints = settings["listen/endpoints"]
        if isinstance(endpoints, dict):
            mode = settings.get("mode", "client")
            endpoints = endpoints.get(mode, [])
        ports: list[dict[str, Any]] = []

        def collect(endpoint: str) -> str:
            match = self._zenoh_network_endpoint(endpoint)
            if match and match["host"] not in {"localhost", "127.0.0.1", "[::1]"}:
                port = int(match["port"])
                if port:
                    entry = {
                        "targetPort": port,
                        "protocol": "UDP" if match["transport"] in {"udp", "quic"} else "TCP",
                    }
                    if entry not in ports:
                        ports.append(entry)
            return endpoint

        self._map_zenoh_endpoints(endpoints, collect)
        return ports

    def _translate_zenoh_topology(
        self, services: list[ConvertedService],
    ) -> list[tuple[str, str, str, str]]:
        """Translate Compose DNS names after all generated resource names are known."""
        targets = {service.name: service for service in services}
        statuses: list[tuple[str, str, str, str]] = []
        for service in services:
            settings = service.values.get("rmw", {}).get("zenoh", {}).get("configOverrides", {})
            if "connect/endpoints" not in settings:
                continue
            external: set[str] = set()

            def translate(endpoint: str) -> str:
                match = self._zenoh_network_endpoint(endpoint)
                if not match:
                    return endpoint
                target = targets.get(match["host"])
                if target is None:
                    if match["host"] not in {"localhost", "127.0.0.1", "[::1]"}:
                        external.add(endpoint)
                    return endpoint
                defaults = self._chart_defaults(target.chart)
                effective = self._merge_values(defaults, target.values)
                if effective.get("instances"):
                    raise ConversionError(
                        f"{service.name}: Zenoh target {target.name} uses chart instances; "
                        "a single Compose endpoint cannot identify an instance"
                    )
                name = str(effective.get("name") or target.release_name)
                service.uses_name_helper = True
                # endpoint options can contain literal percent signs
                suffix = f':{match["port"]}{match["options"]}'.replace("%", "%%")
                address = f'{match["transport"]}/%s{suffix}'
                return (
                    "{{ printf " + self._go_string(address)
                    + ' (tpl $prefixedName (list (env "DEPLOYMENT_PREFIX") '
                    + self._go_string(name) + ")) | quote }}"
                )

            settings["connect/endpoints"] = self._map_zenoh_endpoints(
                settings["connect/endpoints"], translate,
            )
            for endpoint in sorted(external):
                statuses.append((
                    "⚠", service.name, service.values_dir,
                    f"Zenoh endpoint outside generated services left unchanged: {endpoint}",
                ))
        return statuses

    @staticmethod
    def _service_host(value: Any) -> tuple[int, str] | None:
        """Locate the host in a URL or a bare host[:port] value."""
        if not isinstance(value, str):
            return None
        match = re.fullmatch(r"(?P<host>[A-Za-z0-9][A-Za-z0-9._-]*)(?::\d+)?", value)
        if match:
            return 0, match["host"]
        try:
            url = urllib.parse.urlsplit(value)
            host = url.hostname
        except ValueError:
            return None
        if not url.scheme or not url.netloc or not host:
            return None
        return value.index("://") + 3 + url.netloc.rfind("@") + 1, host

    def _translate_service_urls(self, services: list[ConvertedService]) -> None:
        """Translate literal hosts that reference generated Compose services."""
        targets = {service.name: service for service in services}
        for service in services:
            for key, value in service.values.get("env", {}).items():
                if key in service.runtime_environment:
                    continue
                reference = self._service_host(value)
                if reference is None or reference[1] not in targets:
                    continue
                start, host = reference
                target = targets[host]
                effective = self._merge_values(self._chart_defaults(target.chart), target.values)
                if effective.get("instances"):
                    raise ConversionError(
                        f"{service.name}: URL target {target.name} uses chart instances; "
                        "a single Compose hostname cannot identify an instance"
                    )
                name = str(effective.get("name") or target.release_name)
                address = (
                    value[:start].replace("%", "%%") + "%s"
                    + value[start + len(host):].replace("%", "%%")
                )
                service.values["env"][key] = (
                    "{{ printf " + self._go_string(address)
                    + ' (tpl $prefixedName (list (env "DEPLOYMENT_PREFIX") '
                    + self._go_string(name) + ")) | quote }}"
                )
                service.uses_name_helper = True

    @staticmethod
    def _normalize_port_values(
        value: Any, published_port: bool
    ) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        normalized: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict) or item.get("targetPort") is None:
                continue
            entry = {
                "targetPort": int(item["targetPort"]),
                "protocol": str(item.get("protocol", "TCP")).upper(),
            }
            if item.get("port") is not None and int(item["port"]) != entry["targetPort"]:
                entry["port"] = int(item["port"])
            if published_port:
                for key in ("hostPort", "nodePort"):
                    if item.get(key) is not None:
                        entry[key] = int(item[key])
            normalized.append(entry)
        return sorted(
            normalized,
            key=lambda item: (
                item.get("hostPort", item.get("nodePort", 0)),
                item["targetPort"],
                item["protocol"],
            ),
        )

    def _depends_on(self, service: dict[str, Any]) -> list[dict[str, Any]]:
        """Translate Compose service dependencies to TCP readiness checks.

        Kubernetes does not provide Compose's startup ordering. The target
        chart implements the equivalent through its ``dependsOn`` value. A
        dependency without a TCP port cannot be represented and is omitted.
        """
        dependencies = service.get("depends_on", {})
        if isinstance(dependencies, list):
            names = [str(name) for name in dependencies]
        elif isinstance(dependencies, dict):
            names = [str(name) for name in dependencies]
        else:
            return []

        checks: list[dict[str, Any]] = []
        for name in sorted(set(names)):
            dependency = self.resolved_services.get(name, self.raw_services.get(name, {}))
            image = str(dependency.get("image", ""))
            defaults = self._chart_defaults(self._chart_ref(name, image))
            _, compose_expose = self._ports(dependency, name)
            chart_expose = self._normalize_port_values(
                defaults.get("expose"), published_port=False
            )
            exposed = compose_expose or chart_expose
            tcp_ports = [
                int(port["targetPort"])
                for port in exposed
                if port.get("protocol", "TCP").upper() == "TCP"
            ]
            if tcp_ports:
                checks.append({"host": self._release_name(name), "port": min(tcp_ports)})
        return checks

    @staticmethod
    def _contains_yaml_key(path: Path, marker: str) -> bool:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return False

        def visit(value: Any) -> bool:
            if isinstance(value, dict):
                return marker in value or any(visit(child) for child in value.values())
            if isinstance(value, list):
                return any(visit(child) for child in value)
            return False

        return visit(data)

    def _host_root_expression(self, source: Path) -> str:
        source = source.resolve()
        try:
            relative = source.relative_to(self.compose_dir)
        except ValueError:
            return self._go_string(str(source))
        root = f'(requiredEnv {self._go_string(HOST_PATH_ROOT_ENV)})'
        if relative == Path("."):
            return root
        return (
            f'(printf "%s/%s" {root} '
            f'{self._go_string(relative.as_posix())} | clean)'
        )

    def _host_path_value(self, source: Path) -> str:
        if not source.resolve().is_relative_to(self.compose_dir):
            return str(source)
        expression = self._host_root_expression(source)
        return f'{{{{ {expression} | quote }}}}'

    def _volumes(
        self,
        service_name: str,
        service: dict[str, Any],
        defaults: dict[str, Any],
        values_dir: str,
        runtime_targets: set[str] | None = None,
    ) -> tuple[
        list[dict[str, Any]], Path | None, str | None, dict[str, Path],
        dict[str, Path], dict[str, Path]
    ]:
        volumes: list[dict[str, Any]] = []
        param_source: Path | None = None
        param_filename: str | None = None
        config_sources: dict[str, Path] = {}
        file_sources: dict[str, Path] = {}
        directory_sources: dict[str, Path] = {}

        for volume in service.get("volumes", []):
            if not isinstance(volume, dict):
                continue
            volume_type = volume.get("type")
            if volume_type == "image":
                source_value = volume.get("source")
                target_value = volume.get("target")
                image_config = volume.get("image", {})
                if not isinstance(source_value, str) or not source_value.strip():
                    raise ConversionError(
                        f"{service_name}: image volume has no source"
                    )
                if not isinstance(target_value, str) or not target_value.strip():
                    raise ConversionError(
                        f"{service_name}: image volume has no target"
                    )
                source = source_value.strip()
                target = target_value.strip()
                if not target.startswith("/"):
                    raise ConversionError(
                        f"{service_name}: image volume target must be absolute: "
                        f"{target}"
                    )
                if volume.get("read_only") is False:
                    raise ConversionError(
                        f"{service_name}: image volumes must be read-only"
                    )
                if not isinstance(image_config, dict):
                    raise ConversionError(
                        f"{service_name}: image volume configuration is invalid"
                    )
                sub_path_value = image_config.get("subpath", "")
                if not isinstance(sub_path_value, str):
                    raise ConversionError(
                        f"{service_name}: image volume subpath is invalid"
                    )
                sub_path = sub_path_value.strip()
                path_parts = PurePosixPath(sub_path).parts
                if sub_path and (
                    PurePosixPath(sub_path).is_absolute() or ".." in path_parts
                ):
                    raise ConversionError(
                        f"{service_name}: image volume subpath must be relative: "
                        f"{sub_path}"
                    )
                image_volume: dict[str, Any] = {
                    "mountPath": target,
                    "image": source,
                }
                if sub_path:
                    image_volume["imagePath"] = sub_path
                volumes.append(image_volume)
                continue
            if volume_type != "bind":
                continue
            source = Path(str(volume.get("source", "")))
            target = str(volume.get("target", ""))
            if source.resolve() == self.env_file:
                raise ConversionError(
                    f"{service_name}: refusing to export the Compose environment file"
                )
            policy = self._volume_policy(service_name, target)
            if (
                target in (runtime_targets or set())
                or target in IGNORED_VOLUME_TARGETS
                or "/tmp/.X11-unix" in target
                or ".Xauthority" in target
            ):
                continue
            if not source.exists():
                raise ConversionError(
                    f"{service_name}: mounted source does not exist: {source}"
                )
            if policy == "bind":
                volumes.append({"mountPath": target, "hostPath": self._host_path_value(source)})
                continue
            if (
                source.is_file()
                and source.suffix.lower() in {".yml", ".yaml"}
                and self._contains_yaml_key(source, ROS_PARAM_FILE_MARKER)
            ):
                if param_source is not None:
                    raise ConversionError(
                        f"{service_name}: multiple parameter files are mounted"
                    )
                param_source = source
                param_filename = ROS_PARAM_FILE_NAME
                continue
            # Small text files become ConfigMaps. Other fixed files are copied
            # beside the values and mounted from that generated location.
            if source.is_file() and source.stat().st_size < 256 * 1024:
                try:
                    content = source.read_text(encoding="utf-8")
                    if "\x00" not in content:
                        filename = source.name
                        existing = config_sources.get(filename) or file_sources.get(filename)
                        if existing is not None and existing != source:
                            raise ConversionError(
                                f"{service_name}: configuration files share the name "
                                f"'{filename}'"
                            )
                        config_sources[filename] = source
                        volumes.append({"mountPath": target, "dataFile": filename})
                        continue
                except UnicodeDecodeError:
                    pass
            if source.is_file():
                filename = source.name
                existing = config_sources.get(filename) or file_sources.get(filename)
                if existing is not None and existing != source:
                    raise ConversionError(
                        f"{service_name}: mounted files share the name '{filename}'"
                    )
                file_sources[filename] = source
                destination = self.output_dir / values_dir / filename
                volumes.append({
                    "mountPath": target,
                    "hostPath": self._host_path_value(destination),
                })
                continue
            if source.is_dir():
                dirname = source.name
                existing = directory_sources.get(dirname)
                if existing is not None and existing != source:
                    raise ConversionError(
                        f"{service_name}: mounted directories share the name '{dirname}'"
                    )
                directory_sources[dirname] = source
                destination = self.output_dir / values_dir / dirname
                volumes.append({
                    "mountPath": target,
                    "hostPath": self._host_path_value(destination),
                })
                continue
            raise ConversionError(
                f"{service_name}: mounted source is neither file nor directory: {source}"
            )

        if volumes == defaults.get("volumes", []):
            volumes = []
        return (volumes, param_source, param_filename, config_sources,
                file_sources, directory_sources)

    @staticmethod
    def _split_volume_spec(value: str) -> list[str]:
        parts: list[str] = []
        start = index = depth = 0
        while index < len(value):
            if value.startswith("${", index):
                depth += 1
                index += 2
                continue
            if value[index] == "}" and depth:
                depth -= 1
            elif value[index] == ":" and not depth:
                parts.append(value[start:index])
                start = index + 1
            index += 1
        parts.append(value[start:])
        return parts

    def _runtime_volumes(
        self, service_name: str, service: dict[str, Any]
    ) -> list[dict[str, str]]:
        raw_service = self.raw_services.get(service_name, {})
        source_file = self.raw_service_sources.get(service_name)
        if source_file is None:
            return []
        volumes: list[dict[str, str]] = []
        # Compose uses /dev/null as the unset branch of this optional bind.
        # Keep the mount selectable when Helmfile runs with a different env.
        pattern = re.compile(
            r"\$\{(?P<variable>[A-Za-z_][A-Za-z0-9_]*):\+(?P<prefix>[^}]*)\}"
            r"\$\{(?P=variable):-/dev/null:/dev/null\}"
            r"\$\{(?P=variable):\+:(?P<target>/[^}]+)\}"
        )
        for raw_volume in raw_service.get("volumes", []):
            if not isinstance(raw_volume, str):
                continue
            match = pattern.fullmatch(raw_volume)
            if match is not None:
                variable = match.group("variable")
                root = self._host_root_expression(
                    source_file.parent / match.group("prefix")
                )
                volumes.append({
                    "mountPath": match.group("target"),
                    "hostPath": (
                        '{{ (ternary (printf "%s/%s" '
                        f'{root} (env {self._go_string(variable)}) | clean) '
                        f'"" (ne (env {self._go_string(variable)}) "")) | quote }}}}'
                    ),
                })
                continue
            parts = self._split_volume_spec(raw_volume)
            if len(parts) < 2 or not self._contains_host_expression(parts[0]):
                continue
            target = parts[1]
            if not target.startswith("/") or self._contains_host_expression(target):
                continue
            resolved = next(
                (volume for volume in service.get("volumes", [])
                 if isinstance(volume, dict) and volume.get("target") == target),
                None,
            )
            if resolved is None or resolved.get("type") != "bind":
                continue
            source = Path(str(resolved.get("source", "")))
            if not source.exists():
                continue
            if source.is_file() and source.stat().st_size < 256 * 1024:
                try:
                    if "\x00" not in source.read_text(encoding="utf-8"):
                        continue
                except UnicodeDecodeError:
                    pass
            prefix, _, dynamic_source = parts[0].partition("${")
            if prefix and not prefix.startswith("/") and prefix.endswith("/"):
                root = self._host_root_expression(source_file.parent / prefix)
                dynamic = self._compose_expression("${" + dynamic_source)
                expression = f'(printf "%s/%s" {root} {dynamic} | clean)'
            else:
                raw_source = self._compose_expression(parts[0])
                root = self._host_root_expression(source_file.parent)
                expression = (
                    f'(ternary ({raw_source} | clean) '
                    f'(printf "%s/%s" {root} {raw_source} | clean) '
                    f'(hasPrefix "/" {raw_source}))'
                )
            volumes.append({
                "mountPath": target,
                "hostPath": f'{{{{ {expression} | quote }}}}',
            })
        return volumes

    def _claim_name(self, volume_name: str) -> str:
        """Prefixed PersistentVolumeClaim name of a Compose named volume."""
        return (
            "{{ tpl $prefixedName (list (env " + self._go_string(NAME_PREFIX_ENV)
            + ") " + self._go_string(self._sanitize_name(volume_name)) + ") | quote }}"
        )

    def _named_volumes(
        self, service_name: str, service: dict[str, Any], chart: ChartRef
    ) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
        """Mount Compose named volumes as PersistentVolumeClaims.

        Returns the chart volumes, the Compose volume of each generated claim
        by mount path, and warnings for volumes that are not converted.
        """
        volumes: list[dict[str, Any]] = []
        claims: dict[str, str] = {}
        warnings: list[str] = []
        tmpfs = service.get("tmpfs") or []
        for target in [tmpfs] if isinstance(tmpfs, str) else tmpfs:
            warnings.append(f"tmpfs {target} is not converted")
        for volume in service.get("volumes", []):
            if not isinstance(volume, dict) or volume.get("type") not in ("volume", "tmpfs"):
                continue
            target = str(volume.get("target", ""))
            source = volume.get("source")
            if volume["type"] == "tmpfs":
                warnings.append(f"tmpfs {target} is not converted")
                continue
            if not source:
                warnings.append(f"anonymous volume {target} is not converted")
                continue
            definition = self.compose_volumes.get(source) or {}
            if definition.get("driver", "local") != "local" or definition.get("driver_opts"):
                warnings.append(
                    f"volume {source} at {target} uses a volume driver and is not converted"
                )
                continue
            if self.chart_pvc_support.get((chart.url, chart.version)) is False:
                warnings.append(
                    f"volume {source} at {target} is not converted: chart {chart.url} "
                    f"{chart.version} cannot mount PersistentVolumeClaims "
                    f"(requires {VALUES_ROOT} >= {PVC_BASE_CHART_VERSION})"
                )
                continue
            if definition.get("external"):
                # Compose does not create external volumes; neither does the generator.
                claim = self._sanitize_name(str(definition.get("name") or source))
            else:
                claim = self._claim_name(source)
                claims[target] = source
            mount: dict[str, Any] = {"mountPath": target, "persistentVolumeClaim": claim}
            options = volume.get("volume") or {}
            sub_path = str(options.get("subpath") or "").strip()
            if sub_path:
                if (
                    PurePosixPath(sub_path).is_absolute()
                    or ".." in PurePosixPath(sub_path).parts
                ):
                    raise ConversionError(
                        f"{service_name}: volume subpath must be relative: {sub_path}"
                    )
                mount["persistentVolumeClaimPath"] = sub_path
            if volume.get("read_only"):
                mount["readOnly"] = True
            volumes.append(mount)
        return volumes, claims, warnings

    def _volume_claims(self, services: list[ConvertedService]) -> list[dict[str, Any]]:
        """Collect one PersistentVolumeClaim per mounted Compose named volume."""
        releases: dict[str, list[str]] = {}
        for service in services:
            for volume_name in service.volume_claims:
                releases.setdefault(volume_name, []).append(service.release_name)
        claims: list[dict[str, Any]] = []
        volume_names: dict[str, str] = {}
        for volume_name in sorted(releases):
            name = self._sanitize_name(volume_name)
            if volume_names.setdefault(name, volume_name) != volume_name:
                raise ConversionError(
                    f"Compose volumes {volume_names[name]} and {volume_name} "
                    f"produce the same claim name {name}"
                )
            settings = self._volume_setting(volume_name)
            claims.append({
                "name": name,
                "releases": sorted(releases[volume_name]),
                "size": settings["size"],
                "access_mode": settings["access_mode"],
                "storage_class": settings.get("storage_class"),
            })
        if claims and any(
            service.release_name == VOLUMES_RELEASE
            or PurePosixPath(service.values_dir).parts[0] == VOLUMES_RELEASE
            for service in services
        ):
            raise ConversionError(
                f"the release name and directory '{VOLUMES_RELEASE}' are reserved "
                "for Compose volumes"
            )
        return claims

    def _convert_service(
        self, service_name: str, service: dict[str, Any]
    ) -> ConvertedService:
        image = str(service.get("image", ""))
        release_name = self._release_name(service_name)
        chart = self._chart_ref(service_name, image)
        values_dir = self._compose_values_location(service_name, release_name)
        defaults = self._chart_defaults(chart)
        values: dict[str, Any] = {}

        # Keep resource names unique when several releases share one chart.
        if release_name != defaults.get("name"):
            values["name"] = release_name

        if image and image != defaults.get("image"):
            values["image"] = image

        if "pull_policy" in service:
            pull_policy = service["pull_policy"]
            policies = {"always": "Always", "never": "Never", "missing": "IfNotPresent", "if_not_present": "IfNotPresent"}
            if not isinstance(pull_policy, str) or pull_policy not in policies:
                raise ConversionError(
                    f"{service_name}: unsupported Compose pull_policy {pull_policy!r}"
                )
            values["imagePullPolicy"] = policies[pull_policy]

        compose_command = self._normalize_command(service.get("entrypoint"))
        chart_command = self._normalize_command(defaults.get("command"))
        if not self._commands_equal(compose_command, chart_command):
            values["command"] = compose_command

        compose_args = self._normalize_command(service.get("command"))
        chart_args = self._normalize_command(defaults.get("args"))
        if not self._commands_equal(compose_args, chart_args):
            values["args"] = compose_args

        gpu = self._detect_gpu(service)
        if gpu != bool(defaults.get("gpu", False)):
            values["gpu"] = gpu

        x11 = self._detect_x11(service)
        default_x11 = bool(
            defaults.get("x11Display") or defaults.get("x11XauthorityFile")
        )
        if x11 != default_x11:
            values["x11"] = x11

        runtime_volumes = self._runtime_volumes(service_name, service)
        volumes, param_source, param_filename, config_sources, file_sources, directory_sources = self._volumes(
            service_name, service, defaults, values_dir,
            runtime_targets={volume["mountPath"] for volume in runtime_volumes},
        )
        volumes.extend(runtime_volumes)
        named_volumes, claim_sources, volume_warnings = self._named_volumes(
            service_name, service, chart,
        )
        volumes.extend(named_volumes)
        environment = self._environment(
            service_name, service, defaults, ignored_keys=set()
        )
        zenoh_override = service.get("environment", {}).get("ZENOH_CONFIG_OVERRIDE")
        zenoh_settings: dict[str, Any] = {}
        if zenoh_override is not None:
            if not isinstance(zenoh_override, str):
                raise ConversionError(f"{service_name}: ZENOH_CONFIG_OVERRIDE must be a string")
            zenoh_settings = self._zenoh_config(zenoh_override)
            values["rmw"] = {"zenoh": {"configOverrides": zenoh_settings}}
            if defaults.get("env", {}).get("ZENOH_CONFIG_OVERRIDE"):
                environment["ZENOH_CONFIG_OVERRIDE"] = None
        if environment:
            values["env"] = environment
        if volumes:
            values["volumes"] = volumes
        if param_source and param_filename:
            values["rosParamFileData"] = param_filename
            param_mount_path = next(
                v["target"] for v in service.get("volumes", [])
                if v.get("type") == "bind" and Path(v["source"]) == param_source
            )
            if param_mount_path != defaults.get("rosParamFileMountPath"):
                values["rosParamFileMountPath"] = param_mount_path

        ports, expose = self._ports(service, service_name)
        listeners = self._zenoh_listener_ports(zenoh_settings) if zenoh_override else []
        if expose or listeners:
            exposed_ports = {}
            for item in [*(defaults.get("expose") or []), *expose, *listeners]:
                key = (item.get("port", item["targetPort"]), item.get("protocol", "TCP").upper())
                exposed_ports[key] = copy.deepcopy(item)
            expose = list(exposed_ports.values())
        if ports and ports != self._normalize_port_values(
            defaults.get("ports"), published_port=True
        ):
            values["ports"] = ports
        if expose and self._normalize_port_values(
            expose, published_port=False
        ) != self._normalize_port_values(
            defaults.get("expose"), published_port=False
        ):
            values["expose"] = expose

        depends_on = self._depends_on(service)
        if depends_on:
            values["dependsOn"] = depends_on

        mapping = self._service_mapping(service_name)
        ros_params = mapping.get("ros_params", {})
        if ros_params and not (param_source and param_filename):
            raise ConversionError(
                f"{service_name}: ros_params require a mounted ROS parameter file"
            )
        release_values = mapping.get("values") or {}
        if not isinstance(release_values, dict):
            raise ConversionError(f"{service_name}: chart values must be a mapping")
        # chart map values are the release values. The converted values are the
        # openadservice values, which charts built on it nest under the root.
        parent_values = dict(release_values)
        if chart.values_root is None:
            value_overrides, parent_values = parent_values, {}
        else:
            value_overrides = parent_values.pop(chart.values_root, None) or {}
            if not isinstance(value_overrides, dict):
                raise ConversionError(
                    f"{service_name}: chart values {chart.values_root} must be a mapping"
                )
        if value_overrides:
            converted_volumes = values.get("volumes", [])
            values = self._merge_values(values, value_overrides)
            if "volumes" in value_overrides:
                override_targets = {
                    volume.get("mountPath")
                    for volume in value_overrides["volumes"]
                }
                values["volumes"].extend(
                    volume for volume in converted_volumes
                    if volume.get("mountPath") not in override_targets
                )
        for volume in values.get("volumes", []):
            host_path = volume.get("hostPath")
            if isinstance(host_path, str) and host_path and not host_path.startswith("/"):
                if not host_path.startswith("{{"):
                    volume["hostPath"] = self._host_path_value(
                        self.compose_dir / host_path
                    )
        # Chart map volumes can replace a claim mount.
        volume_claims = tuple(sorted({
            source
            for target, source in claim_sources.items()
            if any(
                volume.get("mountPath") == target
                and volume.get("persistentVolumeClaim") == self._claim_name(source)
                for volume in values.get("volumes", [])
            )
        }))

        raw_service = self.raw_services.get(service_name, {})
        raw_environment = self._environment_mapping(raw_service.get("environment"))
        runtime_environment = {
            key: value
            for key, value in raw_environment.items()
            if (
                key not in DEFAULT_ENV_VARS
                and self._contains_host_expression(value)
            )
        }
        raw_entrypoint = self._normalize_raw_command(raw_service.get("entrypoint"))
        raw_command = self._normalize_raw_command(raw_service.get("command"))

        profiles = tuple(sorted(
            str(profile)
            for profile in raw_service.get("profiles", [])
        ))
        return ConvertedService(
            name=service_name,
            release_name=release_name,
            chart=chart,
            values_dir=values_dir,
            profiles=profiles,
            values=values,
            parent_values=parent_values,
            param_source=param_source,
            param_filename=param_filename,
            ros_params=ros_params,
            config_sources=config_sources,
            file_sources=file_sources,
            directory_sources=directory_sources,
            runtime_environment=runtime_environment,
            runtime_command=(
                raw_entrypoint
                if any(self._contains_host_expression(item) for item in raw_entrypoint)
                else None
            ),
            runtime_args=(
                raw_command
                if any(self._contains_host_expression(item) for item in raw_command)
                else None
            ),
            uses_name_helper=bool(volume_claims),
            volume_claims=volume_claims,
            warnings=volume_warnings,
        )

    def _render_helmfile(
        self,
        services: list[ConvertedService],
        volume_claims: list[dict[str, Any]] | None = None,
    ) -> str:
        template = self.jinja_env.get_template("helmfile.j2")
        return template.render(
            services=services,
            prefix_env=NAME_PREFIX_ENV,
            volumes_release=VOLUMES_RELEASE if volume_claims else None,
        )

    def _render_volumes(self, volume_claims: list[dict[str, Any]]) -> str:
        template = self.jinja_env.get_template("volumes.yaml.gotmpl.j2")
        return template.render(
            claims=volume_claims,
            helper=os.path.relpath(HELPERS_TEMPLATE, VOLUMES_RELEASE),
            prefix_env=NAME_PREFIX_ENV,
        )

    def _render_services(self, services: list[ConvertedService]) -> str:
        template = self.jinja_env.get_template("services.yaml.gotmpl.j2")
        available_profiles = sorted({
            profile for service in services for profile in service.profiles
        })
        default_profiles = [
            profile.strip() for profile in self.profiles if profile.strip()
        ]
        if "*" in default_profiles:
            default_profiles = available_profiles
        return template.render(
            default_profiles=",".join(default_profiles),
            services=services,
        )

    def _render_values(self, service: ConvertedService) -> str:
        values = copy.deepcopy(service.values)
        replacements: dict[str, str] = {}
        root = service.chart.values_root
        # Indentation of the openadservice values in the values file.
        indent = 2 if root else 0

        def template_value(expression: str, quote: bool = True) -> str:
            marker = f"__HELMFILE_GOTMPL_{len(replacements)}__"
            suffix = " | quote" if quote else ""
            replacements[marker] = f"{{{{ {expression}{suffix} }}}}"
            return marker

        def template_block(expression: str, indent: int) -> str:
            marker = template_value(expression, quote=False)
            replacements[marker] = (
                f"|\n{{{{ {expression} | indent {indent} }}}}"
            )
            return marker

        def raw_template(value: str) -> str:
            marker = f"__HELMFILE_GOTMPL_{len(replacements)}__"
            replacements[marker] = value
            return marker

        def literal_block(value: str, indent: int) -> str:
            marker = f"__HELMFILE_GOTMPL_{len(replacements)}__"
            prefix = " " * indent
            # Keep a final newline, including after shell continuations.
            replacements[marker] = "|\n" + "\n".join(
                prefix + line for line in value.splitlines()
            )
            return marker

        def template_host_values(value: Any, key: str | None = None) -> Any:
            if isinstance(value, dict):
                return {
                    item_key: template_host_values(item_value, str(item_key))
                    for item_key, item_value in value.items()
                }
            if isinstance(value, list):
                return [template_host_values(item, key) for item in value]
            # Compose commands intentionally retain $${VAR} for expansion by
            # the container shell. They must not become Helm expressions.
            if key in {"command", "args"}:
                return value
            if (
                isinstance(value, str)
                and value.startswith("{{")
                and value.endswith("}}")
            ):
                return raw_template(value)
            if isinstance(value, str) and self._contains_host_expression(value):
                expression = self._compose_expression(value)
                if key in {"port", "targetPort", "nodePort", "hostPort"}:
                    expression = f"{expression} | int"
                return template_value(expression, quote=(key == "host"))
            return value

        values = template_host_values(values)
        parent_values = template_host_values(copy.deepcopy(service.parent_values))

        if service.param_source and service.param_filename:
            filename = service.param_filename
            values["rosParamFileData"] = template_value(
                f"readFile {self._go_string(filename)} | indent {indent + 2}", quote=False
            )
            param_data = f'|\n{{{{ readFile {self._go_string(filename)} | indent {indent + 2} }}}}'
            if service.ros_params:
                # append overrides within the parameter file's existing node scopes.
                def template_param(value: Any) -> Any:
                    if isinstance(value, dict):
                        return {k: template_param(v) for k, v in value.items()}
                    if isinstance(value, list):
                        return [template_param(item) for item in value]
                    if self._contains_host_expression(value):
                        # standalone boolean defaults remain ROS booleans at render time
                        boolean = re.fullmatch(
                            r"\$\{[A-Za-z_][A-Za-z0-9_]*:-(?:true|false)\}", value
                        )
                        array = re.fullmatch(
                            r"\$\{[A-Za-z_][A-Za-z0-9_]*:-(\[.*\])\}", value, re.S
                        )
                        expression = self._compose_expression(value)
                        if array:
                            # json flow arrays remain typed ROS arrays; malformed env values fail rendering.
                            return template_value(f"{expression} | mustFromJson | toJson", quote=False)
                        return template_value(expression, quote=not boolean)
                    return value

                parameter_overrides = template_param(service.ros_params)

                def override_scopes(node: Any) -> dict[str, Any]:
                    if not isinstance(node, dict):
                        return {}
                    if "ros__parameters" in node:
                        return {"ros__parameters": copy.deepcopy(parameter_overrides)}
                    return {
                        key: scoped
                        for key, value in node.items()
                        if (scoped := override_scopes(value))
                    }

                # reuse original scopes; a general /** override can lose to a more specific selector.
                scopes = override_scopes(yaml.safe_load(service.param_source.read_text(encoding="utf-8")))
                overrides = yaml.safe_dump(
                    scopes,
                    allow_unicode=True,
                    sort_keys=False,
                    width=1000,
                )
                param_data += "\n" + "\n".join(
                    " " * (indent + 2) + line for line in overrides.splitlines()
                )
            replacements[values["rosParamFileData"]] = param_data

        for volume in values.get("volumes", []):
            filename = volume.pop("dataFile", None)
            if filename is None:
                continue
            marker = template_value(f'readFile {self._go_string(filename)}', quote=False)
            volume["data"] = marker
            replacements[marker] = (
                f'|\n{{{{ readFile {self._go_string(filename)} | indent {indent + 4} }}}}'
            )

        x11 = values.pop("x11", None)

        environment = values.setdefault("env", {})
        if x11:
            values["x11Display"] = template_value(
                'env "DISPLAY_X11_DOCKER" | default (env "DISPLAY")'
            )
            values["x11XauthorityFile"] = template_value(
                'env "XAUTHORITY_DOCKER"'
            )
        for key, expression in service.runtime_environment.items():
            environment[key] = template_value(
                self._compose_expression(expression)
            )
        if not environment:
            values.pop("env")

        for key, runtime_items in (
            ("command", service.runtime_command),
            ("args", service.runtime_args),
        ):
            if runtime_items is not None:
                values[key] = [
                    (
                        template_block(self._compose_expression(item), indent=indent + 2)
                        if "\n" in item
                        else template_value(self._compose_expression(item))
                    )
                    for item in runtime_items
                ]

        for key in ("command", "args"):
            items = values.get(key)
            if isinstance(items, list):
                values[key] = [
                    literal_block(item, indent=indent + 2)
                    if isinstance(item, str) and "\n" in item
                    else item
                    for item in items
                ]

        if "env" in values and "rmw" in values:
            ordered_values = {}
            for key, value in values.items():
                if key != "rmw":
                    ordered_values[key] = value
                    if key == "env":
                        ordered_values["rmw"] = values["rmw"]
            values = ordered_values

        def dump(data: dict[str, Any]) -> str:
            return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000)

        prefix_env = self._go_string(NAME_PREFIX_ENV)
        node_env = self._go_string(NODE_ENV)
        pad = " " * indent
        content = (
            f'{pad}namePrefix: {{{{ env {prefix_env} | quote }}}}\n'
            f'{{{{- if env {node_env} }}}}\n'
            f"{pad}nodeSelector:\n"
            f'{pad}  kubernetes.io/hostname: {{{{ env {node_env} | quote }}}}\n'
            "{{- end }}\n"
        )
        if values:
            content += textwrap.indent(dump(values), pad)
        if root:
            content = f"{root}:\n" + content
        if parent_values:
            content += dump(parent_values)
        if service.uses_name_helper:
            helper = os.path.relpath(HELPERS_TEMPLATE, service.values_dir)
            content = (
                '{{- $prefixedName := readFile ' + self._go_string(helper) + ' -}}\n'
                + content
            )
        for marker, replacement in replacements.items():
            content = content.replace(marker, replacement)
        return content

    def _validate_inputs(self) -> None:
        for path, label in (
            (self.compose_file, "Compose file"),
            (self.env_file, "environment file"),
        ):
            if not path.is_file():
                raise ConversionError(f"{label} not found: {path}")

    @staticmethod
    def _print_summary(
        statuses: list[tuple[str, str, str, str]],
    ) -> None:
        grouped: dict[str, list[tuple[int, str]]] = {}
        for icon, service_name, _, message in statuses:
            severity = 2 if icon.startswith("❌") else 1 if icon.startswith("⚠") else 0
            grouped.setdefault(service_name, []).append((severity, message))
        for service_name, reports in grouped.items():
            severity = max(level for level, _ in reports)
            print(f"{('✅', '⚠️ ', '❌')[severity]} {service_name}")
            for level, message in reports:
                if level and message:
                    for line in message.splitlines():
                        print(f"   - {line}")

    def convert(self, dry_run: bool = False) -> None:
        self._validate_inputs()
        self.raw_services = self._discover_raw_services()
        # A value in a service's `environment:` block is container
        # configuration.  Only Compose interpolation (${...}) represents a
        # host-side input; a plain value such as PARAMS remains service-local.
        # By default export the full profile universe.  The optional focused
        # export uses the active Compose profiles instead.
        export_profiles = self.profiles if self.active_profiles_only else ["*"]
        full_config = self._resolve_compose(
            self.compose_file,
            profiles=export_profiles,
        )
        full_services = full_config["services"]
        self.resolved_services = full_services
        self.compose_volumes = full_config.get("volumes") or {}
        if self.verbose:
            print("Compose services: " + ", ".join(sorted(full_services)))

        converted: list[ConvertedService] = []
        statuses: list[tuple[str, str, str, str]] = []
        fatal_errors: list[str] = []
        progress = tqdm(
            sorted(full_services),
            desc="Converting",
            unit="service",
        )
        for name in progress:
            raw_profiles = {
                str(profile)
                for profile in self.raw_services.get(name, {}).get("profiles", [])
            }
            if raw_profiles & self.excluded_profiles:
                continue
            display_name = (
                f"{name[:29]}..." if len(name) > 32 else name
            )
            progress.set_postfix_str(display_name.ljust(32))
            try:
                service = self._convert_service(name, full_services[name])
                converted.append(service)
                statuses.append(("✅", name, service.values_dir, ""))
                statuses.extend(
                    ("⚠", name, service.values_dir, warning)
                    for warning in service.warnings
                )
            except ChartUnavailableError as exc:
                statuses.append(("❌", name, "failed", str(exc)))
                fatal_errors.append(str(exc))
            except ConversionError as exc:
                message = str(exc)
                statuses.append(("❌", name, "failed", message))
                fatal_errors.append(f"{name}: {message}")
        if fatal_errors:
            self._print_summary(statuses)
            raise ConversionError("; ".join(fatal_errors), reported=True)
        if len({s.release_name for s in converted}) != len(converted):
            raise ConversionError("Compose service names produce duplicate Helm release names")
        statuses.extend(self._translate_zenoh_topology(converted))
        self._translate_service_urls(converted)
        converted.sort(
            key=lambda service: (
                service.values_dir,
                service.release_name,
            )
        )

        volume_claims = self._volume_claims(converted)

        artifacts: dict[Path, str] = {
            Path("helmfile.yaml"): self._render_helmfile(converted, volume_claims),
            Path("environments/services.yaml.gotmpl"): self._render_services(converted),
        }
        if volume_claims or any(service.uses_name_helper for service in converted):
            artifacts[Path(HELPERS_TEMPLATE)] = self.jinja_env.loader.get_source(
                self.jinja_env, "_helpers.tpl",
            )[0]
        if volume_claims:
            artifacts[Path(VOLUMES_RELEASE) / "values.yaml.gotmpl"] = (
                self._render_volumes(volume_claims)
            )
            for template in self.jinja_env.list_templates():
                if template.startswith("volumes-chart/"):
                    artifacts[
                        Path(VOLUMES_RELEASE) / "chart" / template.removeprefix("volumes-chart/")
                    ] = self.jinja_env.loader.get_source(self.jinja_env, template)[0]
        for service in converted:
            artifacts[
                Path(service.values_dir) / "values.yaml.gotmpl"
            ] = self._render_values(service)
            if service.param_source and service.param_filename:
                artifacts[Path(service.values_dir) / service.param_filename] = (
                    service.param_source.read_text(encoding="utf-8")
                )
            for filename, source in service.config_sources.items():
                artifacts[Path(service.values_dir) / filename] = source.read_text(
                    encoding="utf-8"
                )

        if dry_run:
            self._print_summary(statuses)
            for relative_path, content in artifacts.items():
                print(f"--- {relative_path}")
                print(content, end="" if content.endswith("\n") else "\n")
            for service in converted:
                for filename, source in service.file_sources.items():
                    print(f"--- {Path(service.values_dir) / filename} (copy {source})")
                for dirname, source in service.directory_sources.items():
                    print(f"--- {Path(service.values_dir) / dirname}/ (copy {source}/)")
            return

        for relative_path, content in artifacts.items():
            destination = self.output_dir / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
        for service in converted:
            for filename, source in service.file_sources.items():
                destination = self.output_dir / service.values_dir / filename
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            for dirname, source in service.directory_sources.items():
                destination = self.output_dir / service.values_dir / dirname
                if destination.exists():
                    shutil.rmtree(destination)
                shutil.copytree(
                    source, destination,
                    ignore=shutil.ignore_patterns(".gitignore"),
                )
        self._print_summary(statuses)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Convert Compose services to Helmfile."
        )
    )
    parser.add_argument(
        "compose_file", type=Path, help="top-level Docker Compose file"
    )
    parser.add_argument(
        "--chart-map", type=Path, help="explicit service-to-OCI-chart mappings"
    )
    parser.add_argument(
        "--env-file", type=Path,
        help="Compose environment file (default: .env beside compose_file)",
    )
    parser.add_argument(
        "--profile",
        dest="profiles",
        action="append",
        default=[],
        help="default Compose profile (repeatable; overridden by COMPOSE_PROFILES)",
    )
    parser.add_argument(
        "--active-profiles-only",
        action="store_true",
        help="export only the active Compose profiles instead of every profile",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("./helm-output"),
        help="output directory (default: ./helm-output)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print output without writing files",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print conversion details",
    )
    args = parser.parse_args()

    try:
        ComposeToHelmfileConverter(
            compose_file=args.compose_file,
            profiles=args.profiles,
            output_dir=args.output_dir,
            verbose=args.verbose,
            env_file=args.env_file,
            chart_map=args.chart_map,
            active_profiles_only=args.active_profiles_only,
        ).convert(dry_run=args.dry_run)
    except ConversionError as exc:
        if not exc.reported:
            print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
