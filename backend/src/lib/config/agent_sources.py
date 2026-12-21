"""Resolve agent configuration assets from package exports or explicit directories."""

from __future__ import annotations

import hashlib
import logging
import os

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from src.lib.packages import (
    AgentBundleRegistrationError,
    ExportKind,
    LoadedPackage,
    PackageExport,
    PackageRegistry,
    load_package_registry,
    validate_agent_bundle_directory_registration,
)
from src.lib.packages.paths import get_runtime_config_dir, get_runtime_packages_dir

logger = logging.getLogger(__name__)


def _find_project_root() -> Path | None:
    """Find the repository root by looking for common project markers."""
    current = Path(__file__).resolve()
    if current.is_file():
        current = current.parent

    for candidate in (current, *current.parents):
        if (candidate / "docker-compose.test.yml").exists():
            return candidate
        if (candidate / "backend").is_dir() and (candidate / "packages").is_dir():
            return candidate
        if (candidate / "packages").is_dir() and (
            candidate / "config" / "agents"
        ).is_dir():
            return candidate
    return None


def _get_fallback_packages_dir() -> Path:
    """Return the installed or source-checkout package root."""
    runtime_packages_dir = get_runtime_packages_dir()
    if runtime_packages_dir.exists():
        return runtime_packages_dir

    project_root = _find_project_root()
    if project_root:
        return project_root / "packages"

    return runtime_packages_dir


def get_default_agent_search_path() -> Path:
    """Return the authoritative package root for shipped agents."""
    return _get_fallback_packages_dir()


def get_default_agent_search_paths() -> tuple[Path, ...]:
    """Return packages plus the optional explicit runtime-config override."""
    search_paths = [
        _get_fallback_packages_dir().expanduser().resolve(strict=False),
    ]
    runtime_config_agents_dir = (
        (get_runtime_config_dir() / "agents").expanduser().resolve(strict=False)
    )
    if (
        runtime_config_agents_dir.exists()
        and runtime_config_agents_dir not in search_paths
    ):
        search_paths.append(runtime_config_agents_dir)

    return tuple(search_paths)


def _resolve_search_paths(
    search_path: Path | os.PathLike[str] | Sequence[Path | os.PathLike[str]] | None,
) -> tuple[tuple[Path, ...], bool]:
    """Resolve the configured search paths and whether they are the implicit defaults."""
    if search_path is not None:
        if isinstance(search_path, (str, os.PathLike)):
            return (Path(search_path).expanduser().resolve(strict=False),), False

        resolved = tuple(
            Path(path).expanduser().resolve(strict=False) for path in search_path
        )
        if not resolved:
            raise ValueError("search_path sequence must not be empty")
        return resolved, False

    return get_default_agent_search_paths(), True


# The single-path compatibility helper was removed after ALL-787; layered
# package/config search through _resolve_search_paths is canonical.


def prompt_content_hash(content: str) -> str:
    """Return the canonical SHA-256 prefix hash for prompt template content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _resolved_relative_to_root(path: Path, root: Path) -> Path | None:
    """Return resolved ``path`` relative to ``root`` when both lexical and resolved paths stay inside ``root``."""
    try:
        lexical_path = Path(os.path.abspath(path))
        lexical_root = Path(os.path.abspath(root))
        if not lexical_path.is_relative_to(lexical_root):
            return None
        resolved_path = path.resolve(strict=False)
        resolved_root = root.resolve(strict=False)
        if not resolved_path.is_relative_to(resolved_root):
            return None
        return resolved_path.relative_to(resolved_root)
    except (OSError, ValueError):
        return None


def _yaml_prompt_content_hash(path: Path, payload: object | None = None) -> str | None:
    """Return the canonical content hash for a prompt or group-rule YAML file."""
    if payload is None:
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return None
    if not isinstance(payload, Mapping):
        return None
    content = payload.get("content")
    if not isinstance(content, str) or not content:
        return None
    return prompt_content_hash(content)


@dataclass(frozen=True)
class PromptAssetProvenance:
    """Resolved provenance for a single prompt or group-rule YAML file."""

    source_file: str
    package_id: str | None = None
    content_hash: str | None = None


@dataclass(frozen=True)
class GroupRuleSource:
    """Package provenance for one contributed or locally owned group rule."""

    path: Path
    package_id: str
    package_path: Path


@dataclass(frozen=True)
class AgentConfigSource:
    """Resolved filesystem assets for one agent configuration bundle."""

    folder_name: str
    agent_dir: Path
    agent_yaml: Path | None
    prompt_yaml: Path | None
    schema_py: Path | None
    docs_yaml: Path | None = None
    group_rule_files: tuple[Path, ...] = ()
    package_id: str | None = None
    package_path: Path | None = None
    group_rule_sources: tuple[GroupRuleSource, ...] = ()

    def prompt_provenance(self) -> PromptAssetProvenance | None:
        """Return resolved provenance for the effective base ``prompt.yaml``."""
        if self.prompt_yaml is None or not self.prompt_yaml.exists():
            return None
        owner_package_id = None
        if self.package_id and self.package_path is not None:
            relative_path = _resolved_relative_to_root(
                self.prompt_yaml, self.package_path
            )
            if relative_path is not None:
                owner_package_id = self.package_id
        return PromptAssetProvenance(
            source_file=self.source_file_display(self.prompt_yaml),
            package_id=owner_package_id,
            content_hash=_yaml_prompt_content_hash(self.prompt_yaml),
        )

    def group_rule_provenances(self) -> dict[str, PromptAssetProvenance]:
        """Return resolved provenance keyed by normalized group ID."""
        sources_by_path = {item.path: item for item in self.group_rule_sources}
        provenances: dict[str, PromptAssetProvenance] = {}
        for rule_path in self.group_rule_files:
            if not rule_path.exists():
                continue
            payload = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
            group_id = resolve_group_rule_id(rule_path, payload)
            rule_source = sources_by_path.get(rule_path)
            owner_package_id = None
            if rule_source is not None:
                relative_path = _resolved_relative_to_root(
                    rule_path, rule_source.package_path
                )
                if relative_path is not None:
                    owner_package_id = rule_source.package_id
            provenances[group_id] = PromptAssetProvenance(
                source_file=self.source_file_display(rule_path),
                package_id=owner_package_id,
                content_hash=_yaml_prompt_content_hash(rule_path, payload),
            )
        return provenances

    def source_file_display(self, path: Path) -> str:
        """Return a stable provenance string for an asset path."""
        rule_source = next(
            (item for item in self.group_rule_sources if item.path == path),
            None,
        )
        if rule_source is not None:
            relative_path = _resolved_relative_to_root(path, rule_source.package_path)
            if relative_path is not None:
                return f"packages/{rule_source.package_id}/{relative_path.as_posix()}"

        if self.package_id and self.package_path:
            relative_path = _resolved_relative_to_root(path, self.package_path)
            if relative_path is not None:
                return f"packages/{self.package_id}/{relative_path.as_posix()}"

        project_root = _find_project_root()
        if project_root:
            try:
                return str(path.relative_to(project_root))
            except ValueError:
                pass

        return str(path)


def _looks_like_single_package(path: Path) -> bool:
    return path.is_dir() and (path / "package.yaml").exists()


def _looks_like_packages_root(path: Path) -> bool:
    if not path.is_dir():
        return False
    return any(
        child.is_dir() and (child / "package.yaml").exists() for child in path.iterdir()
    )


def _looks_like_agent_directory(path: Path) -> bool:
    if not path.is_dir():
        return False
    return any(
        child.is_dir() and (child / "agent.yaml").exists() for child in path.iterdir()
    )


def resolve_group_rule_id(
    path: Path,
    payload: object | None = None,
) -> str:
    """Return one canonical group-rule identity shared by all config layers."""
    if payload is None:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))

    if isinstance(payload, Mapping) and "group_id" in payload:
        configured_group_id = payload["group_id"]
        if not isinstance(configured_group_id, str):
            raise ValueError(f"group_id in {path} must be a string")
        normalized_group_id = configured_group_id.strip()
        if not normalized_group_id:
            raise ValueError(f"group_id in {path} must not be empty")
        return normalized_group_id.upper()

    return path.stem.upper()


def _merge_group_rule_files(
    base_group_rule_files: tuple[Path, ...],
    override_group_rule_files: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Merge group-rule files by logical identity so later sources override."""
    merged: dict[str, Path] = {
        resolve_group_rule_id(path): path for path in base_group_rule_files
    }
    for path in override_group_rule_files:
        merged[resolve_group_rule_id(path)] = path

    return tuple(sorted(merged.values(), key=lambda item: item.name.casefold()))


def _merge_agent_config_source(
    base: AgentConfigSource,
    override: AgentConfigSource,
) -> AgentConfigSource:
    """Layer one agent-config source on top of another without dropping base assets."""

    def _pick_path(base_path: Path | None, override_path: Path | None) -> Path | None:
        if override_path is not None and override_path.exists():
            return override_path
        return base_path

    merged_group_rule_files = _merge_group_rule_files(
        base.group_rule_files,
        override.group_rule_files,
    )
    return AgentConfigSource(
        folder_name=override.folder_name,
        agent_dir=override.agent_dir,
        agent_yaml=_pick_path(base.agent_yaml, override.agent_yaml),
        prompt_yaml=_pick_path(base.prompt_yaml, override.prompt_yaml),
        schema_py=_pick_path(base.schema_py, override.schema_py),
        docs_yaml=_pick_path(base.docs_yaml, override.docs_yaml),
        group_rule_files=merged_group_rule_files,
        package_id=override.package_id
        if override.package_id is not None
        else base.package_id,
        package_path=(
            override.package_path
            if override.package_path is not None
            else base.package_path
        ),
        group_rule_sources=tuple(
            source
            for source in (*base.group_rule_sources, *override.group_rule_sources)
            if source.path in merged_group_rule_files
        ),
    )


def _warn_failed_packages_once(
    registry,
    warned_package_failures: set[tuple[str, str]],
) -> None:
    """Emit actionable warnings for packages that were discovered but not loaded."""
    for failure in registry.failed_packages:
        warning_key = (str(failure.manifest_path), failure.reason)
        if warning_key in warned_package_failures:
            continue
        warned_package_failures.add(warning_key)
        logger.warning(
            "Skipping runtime package '%s' at %s: %s",
            failure.package_id,
            failure.manifest_path,
            failure.reason,
        )


def _warn_undeclared_agent_bundles_once(
    package: LoadedPackage,
    warned_bundle_registration_failures: set[tuple[str, str]],
) -> None:
    """Emit actionable warnings for undeclared on-disk agent bundle directories."""
    try:
        validate_agent_bundle_directory_registration(
            package.manifest_path,
            package.manifest,
        )
    except AgentBundleRegistrationError as exc:
        warning_key = (str(package.manifest_path), str(exc))
        if warning_key in warned_bundle_registration_failures:
            return
        warned_bundle_registration_failures.add(warning_key)
        logger.warning(
            "Ignoring undeclared agent bundle directories for package '%s': %s",
            package.package_id,
            exc,
        )


def _resolve_package_agent_sources(
    package: LoadedPackage,
) -> tuple[AgentConfigSource, ...]:
    """Resolve agent-owned config assets exported by one runtime package.

    Prompt and schema exports are adjunct assets of a same-package AGENT export,
    so those orphan exports fail fast. Group-rule targets are resolved across the
    selected package registry after all agent owners are known.
    """
    agent_exports = {
        export.name: export
        for export in package.manifest.exports
        if export.kind == ExportKind.AGENT
    }
    prompt_exports = {
        export.name[: -len(".system")]: export
        for export in package.manifest.exports
        if export.kind == ExportKind.PROMPT and export.name.endswith(".system")
    }
    schema_exports = {
        export.name[: -len(".schema")]: export
        for export in package.manifest.exports
        if export.kind == ExportKind.SCHEMA and export.name.endswith(".schema")
    }
    group_rule_exports: dict[str, list[PackageExport]] = {}
    for export in package.manifest.exports:
        if export.kind != ExportKind.GROUP_RULE:
            continue
        agent_name, _, _rule_name = export.name.partition(".")
        group_rule_exports.setdefault(agent_name, []).append(export)

    orphan_exports = sorted(
        (set(prompt_exports) | set(schema_exports)) - set(agent_exports)
    )
    if orphan_exports:
        missing = ", ".join(orphan_exports)
        raise ValueError(
            f"Package '{package.package_id}' exports prompt/schema assets for "
            f"unknown agent bundle(s): {missing}"
        )

    sources: list[AgentConfigSource] = []
    for folder_name, export in sorted(agent_exports.items()):
        agent_dir = package.package_path / export.path
        if not agent_dir.exists():
            raise FileNotFoundError(
                f"Package '{package.package_id}' agent export '{folder_name}' points to "
                f"missing directory: {agent_dir}"
            )
        if not agent_dir.is_dir():
            raise ValueError(
                f"Package '{package.package_id}' agent export '{folder_name}' must point "
                f"to a directory: {agent_dir}"
            )
        agent_yaml = agent_dir / "agent.yaml"
        if not agent_yaml.exists():
            raise FileNotFoundError(
                f"Package '{package.package_id}' agent bundle '{folder_name}' "
                f"is missing agent.yaml at {agent_yaml}"
            )

        prompt_yaml = None
        prompt_export = prompt_exports.get(folder_name)
        if prompt_export:
            prompt_yaml = package.package_path / prompt_export.path
            if not prompt_yaml.exists():
                raise FileNotFoundError(
                    f"Package '{package.package_id}' prompt export '{prompt_export.name}' "
                    f"points to missing file: {prompt_yaml}"
                )

        schema_py = None
        schema_export = schema_exports.get(folder_name)
        if schema_export:
            schema_py = package.package_path / schema_export.path
            if not schema_py.exists():
                raise FileNotFoundError(
                    f"Package '{package.package_id}' schema export '{schema_export.name}' "
                    f"points to missing file: {schema_py}"
                )

        group_rule_files: list[Path] = []
        for rule_export in sorted(
            group_rule_exports.get(folder_name, ()),
            key=lambda item: item.name,
        ):
            rule_path = package.package_path / rule_export.path
            if not rule_path.exists():
                raise FileNotFoundError(
                    f"Package '{package.package_id}' group rule export '{rule_export.name}' "
                    f"points to missing file: {rule_path}"
                )
            group_rule_files.append(rule_path)

        sources.append(
            AgentConfigSource(
                folder_name=folder_name,
                agent_dir=agent_dir,
                agent_yaml=agent_yaml,
                prompt_yaml=prompt_yaml,
                schema_py=schema_py,
                docs_yaml=(agent_dir / "docs.yaml")
                if (agent_dir / "docs.yaml").exists()
                else None,
                group_rule_files=tuple(group_rule_files),
                package_id=package.package_id,
                package_path=package.package_path,
                group_rule_sources=tuple(
                    GroupRuleSource(
                        path=path,
                        package_id=package.package_id,
                        package_path=package.package_path,
                    )
                    for path in group_rule_files
                ),
            )
        )

    return tuple(sources)


def _resolve_registry_agent_sources(
    registry: PackageRegistry,
    *,
    root_package_ids: set[str] | None = None,
) -> tuple[AgentConfigSource, ...]:
    """Compose package-owned agents with dependency-scoped group-rule contributions."""
    selected_ids = set(root_package_ids or registry.packages_by_id)
    pending_ids = list(selected_ids)
    while pending_ids:
        package_id = pending_ids.pop()
        package = registry.get_package(package_id)
        if package is None:
            raise ValueError(f"Runtime package '{package_id}' is not loaded")
        for dependency in package.manifest.dependencies:
            if dependency.package_id not in selected_ids:
                selected_ids.add(dependency.package_id)
                pending_ids.append(dependency.package_id)

    packages = tuple(
        package
        for package in registry.loaded_packages
        if package.package_id in selected_ids
    )
    owners: dict[str, AgentConfigSource] = {}
    for package in packages:
        for source in _resolve_package_agent_sources(package):
            existing = owners.get(source.folder_name)
            if existing is not None:
                raise ValueError(
                    f"Duplicate agent bundle '{source.folder_name}' discovered in "
                    f"{existing.package_id or existing.agent_dir} and "
                    f"{source.package_id or source.agent_dir}"
                )
            owners[source.folder_name] = source

    rule_owners: dict[tuple[str, str], str] = {}
    for package in packages:
        contributor_agent_roots = {
            (package.package_path / agent_export.path).parent
            for agent_export in package.manifest.exports
            if agent_export.kind == ExportKind.AGENT
        } or {package.package_path / "agents"}
        for export in sorted(package.manifest.exports, key=lambda item: item.name):
            if export.kind != ExportKind.GROUP_RULE:
                continue
            agent_name, separator, rule_name = export.name.partition(".")
            if not separator or not rule_name:
                raise ValueError(
                    f"Package '{package.package_id}' group rule export "
                    f"'{export.name}' must use <agent>.<group>"
                )

            rule_path = package.package_path / export.path
            if not rule_path.is_file():
                raise FileNotFoundError(
                    f"Package '{package.package_id}' group rule export '{export.name}' "
                    f"points to missing file: {rule_path}"
                )
            effective_group_id = resolve_group_rule_id(rule_path)
            if effective_group_id != rule_name.upper():
                raise ValueError(
                    f"Package '{package.package_id}' group rule export '{export.name}' "
                    f"resolves group_id '{effective_group_id}'"
                )

            target = owners.get(agent_name)
            if target is None:
                raise ValueError(
                    f"Package '{package.package_id}' exports group rule '{export.name}' "
                    f"for unknown agent bundle '{agent_name}'"
                )
            target_package_id = target.package_id
            if target_package_id is None:
                raise ValueError(
                    f"Package '{package.package_id}' cannot contribute group rule "
                    f"'{export.name}' to an agent without package ownership"
                )
            if (
                package.package_id != target_package_id
                and any(
                    rule_path.is_relative_to(agent_root)
                    for agent_root in contributor_agent_roots
                )
            ):
                raise ValueError(
                    f"Package '{package.package_id}' must store contributed group rule "
                    f"'{export.name}' outside its agents directory; use "
                    f"group_rules/{agent_name}/"
                )
            if (
                package.package_id != target_package_id
                and not registry.package_declares_dependency(
                    package.package_id,
                    target_package_id,
                )
            ):
                raise ValueError(
                    f"Package '{package.package_id}' must declare dependency "
                    f"'{target_package_id}' before contributing group rule '{export.name}'"
                )

            collision_key = (agent_name, effective_group_id)
            existing_rule_owner = rule_owners.get(collision_key)
            if existing_rule_owner is not None:
                raise ValueError(
                    f"Group rule collision for '{agent_name}.{rule_name}': "
                    f"{existing_rule_owner} and {package.package_id}"
                )
            rule_owners[collision_key] = package.package_id

            if package.package_id == target_package_id:
                continue
            contributed_files = tuple(
                sorted(
                    (*target.group_rule_files, rule_path),
                    key=lambda item: item.name.casefold(),
                )
            )
            target = replace(
                target,
                group_rule_files=contributed_files,
                group_rule_sources=(
                    *target.group_rule_sources,
                    GroupRuleSource(
                        path=rule_path,
                        package_id=package.package_id,
                        package_path=package.package_path,
                    ),
                ),
            )
            owners[agent_name] = target

    return tuple(sorted(owners.values(), key=lambda item: item.folder_name))


def _resolve_legacy_agent_sources(agents_path: Path) -> tuple[AgentConfigSource, ...]:
    return tuple(
        AgentConfigSource(
            folder_name=folder.name,
            agent_dir=folder,
            agent_yaml=folder / "agent.yaml",
            prompt_yaml=folder / "prompt.yaml",
            schema_py=folder / "schema.py",
            docs_yaml=(folder / "docs.yaml")
            if (folder / "docs.yaml").exists()
            else None,
            group_rule_files=tuple(
                sorted(
                    path
                    for path in (folder / "group_rules").glob("*.yaml")
                    if path.name != "example.yaml" and not path.name.startswith("_")
                )
            )
            if (folder / "group_rules").exists()
            else (),
        )
        for folder in sorted(agents_path.iterdir())
        if folder.is_dir() and not folder.name.startswith("_")
    )


def _resolve_agent_config_sources_for_path(
    resolved_path: Path,
    *,
    used_default_search_path: bool,
    warned_package_failures: set[tuple[str, str]],
    warned_bundle_registration_failures: set[tuple[str, str]],
) -> tuple[AgentConfigSource, ...]:
    """Resolve agent config bundles from one packages root, package dir, or legacy agents dir."""
    if not resolved_path.exists():
        raise FileNotFoundError(f"Agent source path not found: {resolved_path}")

    if _looks_like_single_package(resolved_path):
        registry = load_package_registry(
            resolved_path.parent,
            fail_on_validation_error=True,
        )
        _warn_failed_packages_once(registry, warned_package_failures)
        package = next(
            (
                item
                for item in registry.loaded_packages
                if item.package_path == resolved_path
            ),
            None,
        )
        if package is None:
            failed_package = next(
                (
                    item
                    for item in registry.failed_packages
                    if item.package_path == resolved_path
                ),
                None,
            )
            if failed_package is not None:
                raise ValueError(failed_package.reason)
            raise FileNotFoundError(
                f"Package directory is not a loaded runtime package: {resolved_path}"
            )
        _warn_undeclared_agent_bundles_once(
            package, warned_bundle_registration_failures
        )
        sources = _resolve_registry_agent_sources(
            registry,
            root_package_ids={package.package_id},
        )
    elif _looks_like_packages_root(resolved_path):
        registry = load_package_registry(
            resolved_path,
            fail_on_validation_error=True,
        )
        _warn_failed_packages_once(registry, warned_package_failures)
        for package in registry.loaded_packages:
            _warn_undeclared_agent_bundles_once(
                package, warned_bundle_registration_failures
            )
        sources = _resolve_registry_agent_sources(registry)
    elif used_default_search_path:
        raise FileNotFoundError(
            "No runtime packages with package manifests were found in the default "
            f"agent source path: {resolved_path}"
        )
    elif resolved_path.is_dir():
        sources = _resolve_legacy_agent_sources(resolved_path)
    else:
        raise FileNotFoundError(
            "Agent source path must be a runtime packages root, a package directory, "
            f"or a legacy agents directory: {resolved_path}"
        )

    owners: dict[str, AgentConfigSource] = {}
    for source in sources:
        existing = owners.get(source.folder_name)
        if existing is not None:
            raise ValueError(
                f"Duplicate agent bundle '{source.folder_name}' discovered in "
                f"{existing.package_id or existing.agent_dir} and "
                f"{source.package_id or source.agent_dir}"
            )
        owners[source.folder_name] = source

    return tuple(sorted(owners.values(), key=lambda item: item.folder_name))


def resolve_agent_config_sources(
    search_path: Path
    | os.PathLike[str]
    | Sequence[Path | os.PathLike[str]]
    | None = None,
) -> tuple[AgentConfigSource, ...]:
    """Resolve agent config bundles from layered package and override sources.

    Later search paths override earlier ones by folder name. Duplicate bundle
    names within a single search path remain hard failures.
    """
    resolved_paths, used_default_search_paths = _resolve_search_paths(search_path)

    owners: dict[str, AgentConfigSource] = {}
    warned_package_failures: set[tuple[str, str]] = set()
    warned_bundle_registration_failures: set[tuple[str, str]] = set()
    for index, resolved_path in enumerate(resolved_paths):
        sources = _resolve_agent_config_sources_for_path(
            resolved_path,
            used_default_search_path=bool(used_default_search_paths and index == 0),
            warned_package_failures=warned_package_failures,
            warned_bundle_registration_failures=warned_bundle_registration_failures,
        )
        for source in sources:
            existing = owners.get(source.folder_name)
            if existing is not None:
                merged_source = _merge_agent_config_source(existing, source)
                logger.info(
                    "Agent bundle override: '%s' from %s overrides %s",
                    source.folder_name,
                    source.package_id or source.agent_dir,
                    existing.package_id or existing.agent_dir,
                )
                owners[source.folder_name] = merged_source
                continue
            owners[source.folder_name] = source

    return tuple(sorted(owners.values(), key=lambda item: item.folder_name))
