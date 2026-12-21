"""
Prompt Loader for Config-Driven Architecture.

This module loads prompts from YAML files into the database at startup.
YAML files are the source of truth; the database is a runtime cache.

Flow:
1. Scan installed package agent exports for base prompts
2. Scan installed package agent exports for group-specific rules
3. Upsert into prompt_templates table (YAML overwrites DB)
4. cache.py then loads from database as usual

Usage:
    from src.lib.config.prompt_loader import load_prompts

    # At startup, before cache initialization
    with get_db() as db:
        counts = load_prompts(db=db)
        print(f"Loaded {counts['base_prompts']} base prompts, {counts['group_rules']} group rules")

Multi-worker safety:
    Uses PostgreSQL advisory lock to ensure only one worker loads prompts
    at a time, preventing duplicate versions or race conditions.
"""

import logging
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

import yaml
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.models.sql.prompts import PromptTemplate

from .agent_sources import (
    AgentConfigSource,
    get_default_agent_search_path,
    prompt_content_hash,
    resolve_group_rule_id,
    resolve_agent_config_sources,
)

logger = logging.getLogger(__name__)

# Advisory lock ID for prompt loading (arbitrary unique number)
PROMPT_LOADER_LOCK_ID = 948572631


def _get_default_agents_path() -> Path:
    """Return the default package-aware search path for prompt loading."""
    return get_default_agent_search_path()


def _resolve_prompt_sources(
    agents_path: Optional[Path],
) -> tuple[Path, tuple[AgentConfigSource, ...]]:
    """Return the effective prompt search path plus resolved agent sources."""
    if agents_path is None:
        return _get_default_agents_path(), resolve_agent_config_sources()

    return agents_path, resolve_agent_config_sources(agents_path)


# Thread safety lock for initialization (process-local)
_init_lock = threading.Lock()
_initialized: bool = False


def _content_hash(content: str) -> str:
    """Generate a hash of prompt content for comparison.

    Args:
        content: The prompt content string

    Returns:
        SHA256 hash of the content (first 16 chars)
    """
    return prompt_content_hash(content)


def _is_refreshable_legacy_source_file(source_file: str) -> bool:
    """Return True only for recognized legacy file-backed prompt provenance paths."""
    normalized = source_file.strip()
    return normalized.startswith(("config/agents/", "packages/"))


def _upsert_prompt(
    db: Session,
    agent_name: str,
    prompt_type: str,
    content: str,
    group_id: Optional[str] = None,
    source_file: Optional[str] = None,
    description: Optional[str] = None,
) -> Tuple[bool, int]:
    """
    Upsert a prompt into the database.

    Logic:
    1. Check if active prompt exists with same agent_name/prompt_type/group_id
    2. If exists and content matches (hash), do nothing
    3. If exists and content differs, deactivate old, create new version
    4. If not exists, create version 1

    Args:
        db: Database session
        agent_name: Short agent name (e.g., "gene", "pdf_extraction")
        prompt_type: "system" for base prompts, "group_rules" for group rules
        content: The prompt content
        group_id: None for base prompts, group ID for group rules
        source_file: Path to source YAML file (for provenance)
        description: Optional description

    Returns:
        Tuple of (created: bool, version: int)
        - created=True if new version was created
        - version is the current active version number
    """
    # Find current active prompt
    query = db.query(PromptTemplate).filter(
        PromptTemplate.agent_name == agent_name,
        PromptTemplate.prompt_type == prompt_type,
        PromptTemplate.is_active,
    )

    if group_id is not None:
        query = query.filter(PromptTemplate.group_id == group_id)
    else:
        query = query.filter(PromptTemplate.group_id.is_(None))

    existing = query.first()

    # Compare content by hash
    new_hash = _content_hash(content)

    if existing:
        existing_hash = _content_hash(existing.content)

        if new_hash == existing_hash:
            existing_source = getattr(existing, "source_file", None)
            if (
                source_file
                and isinstance(existing_source, str)
                and existing_source != source_file
                and _is_refreshable_legacy_source_file(existing_source)
            ):
                existing.source_file = source_file
                logger.info(
                    f"Prompt provenance refreshed: {agent_name}:{prompt_type}"
                    f"{f'/{group_id}' if group_id else ''} v{existing.version} -> {source_file}"
                )
            else:
                # Content unchanged, do nothing
                logger.debug(
                    f"Prompt unchanged: {agent_name}:{prompt_type}"
                    f"{f'/{group_id}' if group_id else ''} v{existing.version}"
                )
            return (False, existing.version)

        # Content changed - deactivate old, create new version
        existing.is_active = False
        new_version = existing.version + 1

        logger.info(
            f"Prompt updated: {agent_name}:{prompt_type}"
            f"{f'/{group_id}' if group_id else ''} v{existing.version} -> v{new_version}"
        )
    else:
        # No existing prompt - create version 1
        new_version = 1
        logger.info(
            f"Prompt created: {agent_name}:{prompt_type}"
            f"{f'/{group_id}' if group_id else ''} v{new_version}"
        )

    # Create new prompt
    new_prompt = PromptTemplate(
        agent_name=agent_name,
        prompt_type=prompt_type,
        group_id=group_id,
        content=content,
        version=new_version,
        is_active=True,
        source_file=source_file,
        description=description,
        change_notes="Loaded from YAML at startup",
    )

    db.add(new_prompt)
    return (True, new_version)


def _load_base_prompt(source: AgentConfigSource, db: Session) -> Optional[str]:
    """Load a single prompt.yaml file into the database.

    Args:
        source: Resolved agent config source
        db: Database session

    Returns:
        Agent name if loaded successfully, None otherwise

    Note:
        The agent_name is derived from the folder name unless prompt.yaml
        declares an explicit `system_agent_key` for the unified runtime row.
        The PDF bundle also keeps its pre-release canonicalization to
        `pdf_extraction`.
    """
    prompt_yaml = source.prompt_yaml

    if prompt_yaml is None or not prompt_yaml.exists():
        logger.debug('No prompt.yaml in %s', source.folder_name)
        return None

    try:
        with open(prompt_yaml, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not data:
            logger.warning('Empty prompt.yaml in %s', source.folder_name)
            return None

        # Extract fields
        content = data.get("content")

        if not content:
            logger.warning('Missing content in %s', prompt_yaml)
            return None

        configured_system_agent_key = str(data.get("system_agent_key") or "").strip()
        agent_name = configured_system_agent_key or source.folder_name

        # Validate/consume agent_id if present.
        yaml_agent_id = data.get("agent_id")
        if (
            not configured_system_agent_key
            and yaml_agent_id
            and yaml_agent_id != agent_name
        ):
            # Pre-release canonicalization: load PDF prompts under `pdf_extraction`.
            if agent_name == "pdf" and yaml_agent_id == "pdf_extraction":
                agent_name = yaml_agent_id

        if yaml_agent_id and yaml_agent_id not in {source.folder_name, agent_name}:
            logger.warning(
                f"agent_id mismatch in {source.folder_name}/prompt.yaml: "
                f"agent_id='{yaml_agent_id}' but folder name is '{agent_name}'. "
                f"Using '{agent_name}' as canonical prompt agent_name."
            )

        # Upsert into database
        _upsert_prompt(
            db=db,
            agent_name=agent_name,
            prompt_type="system",
            content=content,
            group_id=None,
            source_file=source.source_file_display(prompt_yaml),
        )

        return agent_name

    except yaml.YAMLError as e:
        logger.error('Failed to parse %s: %s', prompt_yaml, e)
        raise
    except Exception as e:
        logger.error('Failed to load prompt from %s: %s', source.folder_name, e)
        raise


def _load_group_rules(
    source: AgentConfigSource,
    agent_name: str,
    db: Session,
) -> int:
    """Load all group_rules/*.yaml for an agent.

    Args:
        source: Resolved agent config source
        agent_name: Agent name (e.g., "gene", "go_annotations")
        db: Database session

    Returns:
        Number of group rules loaded
    """
    if not source.group_rule_files:
        return 0

    count = 0

    for rule_file in source.group_rule_files:
        try:
            with open(rule_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)

            if not data:
                logger.warning('Empty group rules file: %s', rule_file)
                continue

            # Extract fields
            group_id = resolve_group_rule_id(rule_file, data)
            content = data.get("content")

            if not content:
                logger.warning('Missing content in %s', rule_file)
                continue

            # Upsert into database
            _upsert_prompt(
                db=db,
                agent_name=agent_name,
                prompt_type="group_rules",
                content=content,
                group_id=group_id,
                source_file=source.source_file_display(rule_file),
            )

            count += 1

        except yaml.YAMLError as e:
            logger.error('Failed to parse %s: %s', rule_file, e)
            raise
        except Exception as e:
            logger.error('Failed to load group rule from %s: %s', rule_file, e)
            raise

    return count


def _acquire_advisory_lock(db: Session) -> tuple[bool, bool]:
    """Acquire PostgreSQL advisory lock for multi-worker safety.

    Strategy for multi-worker consistency:
    1. Try non-blocking transaction lock first (pg_try_advisory_xact_lock)
    2. If lock acquired, we're the loader - return (True, True)
    3. If lock NOT acquired, another worker is loading - wait for them
    4. Block on pg_advisory_xact_lock until other worker commits/rolls back
    5. After acquiring, return (True, False) to indicate "waited for loader"

    This ensures ALL workers wait for loading to complete before
    initializing cache, preventing stale/empty cache issues.

    Args:
        db: Database session

    Returns:
        Tuple of (lock_acquired: bool, is_loader: bool)
        - lock_acquired: True if we hold the lock
        - is_loader: True if we should load prompts, False if we waited for another loader
    """
    try:
        # First, try non-blocking transaction-scoped lock. A session-scoped
        # advisory lock can leak through SQLAlchemy's connection pool after
        # commit; xact locks release with the load transaction.
        result = db.execute(
            text(f"SELECT pg_try_advisory_xact_lock({PROMPT_LOADER_LOCK_ID})")
        )
        got_lock = result.scalar()

        if got_lock:
            # We're the loader
            return (True, True)

        # Another worker is loading - wait for them to finish
        logger.info("Waiting for another worker to finish loading prompts...")
        db.execute(text(f"SELECT pg_advisory_xact_lock({PROMPT_LOADER_LOCK_ID})"))
        logger.info("Other worker finished, acquired lock")

        # We got the lock after waiting - we're NOT the loader
        # (prompts were already loaded by the other worker)
        return (True, False)

    except Exception as e:
        # If advisory lock fails (e.g., SQLite in tests), proceed as loader
        logger.debug('Advisory lock not available (non-PostgreSQL?): %s', e)
        return (True, True)


def load_prompts(
    agents_path: Optional[Path] = None,
    db: Session = None,
    force_reload: bool = False,
) -> Dict[str, int]:
    """
    Load all prompts from YAML files into the database.

    This function scans resolved agent sources and loads:
    - package-owned or explicit `prompt.yaml` files -> base prompts
    - package-owned or explicit `group_rules/*.yaml` files -> group rules

    The database is treated as a cache - YAML files are the source of truth.
    Content is compared by hash; unchanged prompts don't create new versions.

    Multi-worker safety:
        Uses PostgreSQL advisory lock to coordinate loading across workers.
        If another worker is loading, this worker WAITS for completion
        (blocking lock) to ensure cache is initialized from loaded data.

    Thread safety:
        Uses process-local lock for thread safety within a single process.

    Args:
        agents_path: Optional search path. When omitted, scan installed packages.
        db: Database session (required)
        force_reload: Force reload even if already initialized

    Returns:
        Dictionary with counts: {"base_prompts": N, "group_rules": M}
        If skipped (already initialized or waited for another loader):
        {"base_prompts": 0, "group_rules": 0, "skipped": True}

    Raises:
        ValueError: If db is not provided
        FileNotFoundError: If agents_path doesn't exist
        yaml.YAMLError: If YAML parsing fails
    """
    global _initialized

    if db is None:
        raise ValueError("Database session is required for prompt loading")

    # Thread-safe initialization (process-local)
    with _init_lock:
        if _initialized and not force_reload:
            logger.debug("Prompt loader already initialized, skipping")
            return {"base_prompts": 0, "group_rules": 0, "skipped": True}

        effective_agents_path, sources = _resolve_prompt_sources(agents_path)

        # Multi-worker safety: acquire advisory lock
        # This may block if another worker is loading (ensures cache consistency)
        _, is_loader = _acquire_advisory_lock(db)

        if not is_loader:
            # We waited for another worker to finish loading
            # End the transaction-scoped lock and skip - prompts are already loaded
            db.commit()
            _initialized = True  # Mark as initialized since other worker loaded
            logger.info("Prompts loaded by another worker, skipping")
            return {"base_prompts": 0, "group_rules": 0, "skipped": True}

        try:
            # Always sync YAML to database - content-hash comparison ensures:
            # - Unchanged prompts: no new version created (hash match → no-op)
            # - Changed prompts: old version deactivated, new version created
            # - New prompts: version 1 created
            # This maintains YAML as the source of truth on every startup.
            logger.info('Loading prompts from YAML: %s', effective_agents_path)

            base_prompt_count = 0
            group_rules_count = 0

            for source in sources:
                agent_name = _load_base_prompt(source, db)

                if agent_name:
                    base_prompt_count += 1

                    rules_count = _load_group_rules(source, agent_name, db)
                    group_rules_count += rules_count

            # Commit all changes
            db.commit()

            _initialized = True

            logger.info(
                f"Prompt loader complete: {base_prompt_count} base prompts, "
                f"{group_rules_count} group rules"
            )

            return {"base_prompts": base_prompt_count, "group_rules": group_rules_count}

        except Exception:
            # Release the transaction-scoped advisory lock if loading fails before commit.
            db.rollback()
            raise


def is_initialized() -> bool:
    """Check if prompts have been loaded."""
    return _initialized


def reset_cache() -> None:
    """Reset the initialization flag (for testing)."""
    global _initialized
    _initialized = False
