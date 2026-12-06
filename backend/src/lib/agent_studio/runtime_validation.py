"""Runtime validation and diagnostics for unified agents table records."""

from __future__ import annotations

import logging
import os
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from src.lib.packages.tool_roles import (
    forbidden_tools_on_validator, validator_tool_message,
    extraction_identity_lookup_message,
    identity_lookup_tools_on_extraction_agent,
)
from src.lib.agent_studio.agent_finalize_invariant import (
    validate_agent_finalize_tool_invariant,
)
from src.lib.config.models_loader import index_models, list_models, load_models
from src.lib.observability.runtime import (
    report_runtime_exception,
    sanitized_runtime_error,
)
from src.models.sql.agent import Agent as DBAgent
from src.models.sql.agent_execution_revision import AgentExecutionRevision
from src.models.sql.database import SessionLocal


_startup_report: Optional[Dict[str, Any]] = None
logger = logging.getLogger(__name__)

ValidationSeverity = Literal["warning", "error"]
_VALID_SEVERITIES = frozenset({"warning", "error"})
_LOG_LINE_BREAK_TRANSLATION = str.maketrans(
    {
        "\\": "\\\\",
        "\n": "\\n",
        "\r": "\\r",
        "\x0b": "\\x0b",
        "\x0c": "\\x0c",
        "\x1c": "\\x1c",
        "\x1d": "\\x1d",
        "\x1e": "\\x1e",
        "\x85": "\\x85",
        "\u2028": "\\u2028",
        "\u2029": "\\u2029",
    }
)


@dataclass(frozen=True)
class AgentRuntimeValidationFinding:
    """One structured agent runtime validation warning or error."""

    code: str
    severity: ValidationSeverity
    message: str
    agent_key: Optional[str] = None
    visibility: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str):
            raise TypeError(
                f"Runtime validation finding code must be str, got {type(self.code).__name__}"
            )
        if not self.code.strip():
            raise ValueError("Runtime validation finding code must be a non-empty string")
        if not isinstance(self.severity, str):
            raise TypeError(
                f"Runtime validation finding severity must be str, got {type(self.severity).__name__}"
            )
        if self.severity not in _VALID_SEVERITIES:
            raise ValueError(
                f"Invalid runtime validation finding severity: {self.severity!r}"
            )
        if not isinstance(self.message, str):
            raise TypeError(
                f"Runtime validation finding message must be str, got {type(self.message).__name__}"
            )
        if not self.message.strip():
            raise ValueError("Runtime validation finding message must be a non-empty string")
        if self.agent_key is not None:
            if not isinstance(self.agent_key, str):
                raise TypeError(
                    "Runtime validation finding agent_key must be str or None, "
                    f"got {type(self.agent_key).__name__}"
                )
            if not self.agent_key.strip():
                raise ValueError(
                    "Runtime validation finding agent_key must be None or a non-empty string"
                )
        if self.visibility is not None:
            if not isinstance(self.visibility, str):
                raise TypeError(
                    "Runtime validation finding visibility must be str or None, "
                    f"got {type(self.visibility).__name__}"
                )
            if not self.visibility.strip():
                raise ValueError(
                    "Runtime validation finding visibility must be None or a non-empty string"
                )


def _escape_log_value(value: str) -> str:
    """Escape ASCII and Unicode line breaks so each finding stays on one line."""
    return value.translate(_LOG_LINE_BREAK_TRANSLATION)


def _format_finding_scope(
    finding: AgentRuntimeValidationFinding,
) -> Tuple[str, str, str]:
    agent_key = (
        "<global>"
        if finding.agent_key is None
        else _escape_log_value(finding.agent_key)
    )
    code = _escape_log_value(finding.code)
    visibility = (
        "<none>"
        if finding.visibility is None
        else _escape_log_value(finding.visibility)
    )
    return agent_key, code, visibility


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = str(os.getenv(name, str(default))).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_agent_runtime_validation_strict_mode() -> bool:
    """Whether startup should fail fast for critical agent-config issues."""
    return _parse_bool_env("AGENT_RUNTIME_STRICT_MODE", False)


def _resolve_output_schema(schema_key: str) -> Optional[Any]:
    """Resolve output schema class by canonical package registration first."""
    from src.lib.config.schema_discovery import resolve_output_schema

    return resolve_output_schema(schema_key)


def agent_runtime_compatibility_errors(
    *, model_id: str, model_reasoning: Any, output_schema_key: Optional[str],
    models_by_id: Dict[str, Any],
) -> Dict[str, str]:
    """Catalog/schema contracts shared by startup and pre-commit import checks.

    Keys are flow finding codes, so import preserves the existing refusal reasons.
    These checks concern runtime availability, not an agent's semantic judgment.
    """
    from src.lib.openai_agents.config import unsupported_reasoning_effort

    errors: Dict[str, str] = {}
    model_id = str(model_id or "").strip()
    model = models_by_id.get(model_id)
    if not model_id:
        errors["unavailable_model"] = "model_id is required"
    elif model is None:
        errors["unavailable_model"] = f"Unknown model_id '{model_id}'"
    else:
        unsupported = unsupported_reasoning_effort(model, model_reasoning)
        if unsupported is not None:
            errors["unsupported_reasoning_effort"] = (
                f"model_reasoning '{unsupported}' is not supported by model '{model_id}'"
            )
    schema_key = str(output_schema_key or "").strip()
    if schema_key and _resolve_output_schema(schema_key) is None:
        errors["unknown_output_schema"] = f"Unknown output_schema_key '{schema_key}'"
    return errors


def _load_runtime_policy() -> Dict[str, Any]:
    """Load catalog-backed runtime policy primitives lazily."""
    from src.lib.agent_studio import catalog_service

    package_required_tool_ids = {
        tool_id
        for tool_id, tool in catalog_service.get_tool_registry().items()
        if isinstance(tool.get("required_tool_call"), dict)
        and bool(tool["required_tool_call"].get("enforce"))
    }

    return {
        "tool_bindings": catalog_service.TOOL_BINDINGS,
        "canonicalize_tool_id": catalog_service._canonicalize_tool_id,  # intentional internal reuse
        "document_tool_ids": set(catalog_service.DOCUMENT_TOOL_IDS),
        "package_required_tool_ids": package_required_tool_ids,
    }


def _fetch_active_agents() -> List[Any]:
    """Fetch active agent rows from unified agents table."""
    db = SessionLocal()
    try:
        return (
            db.query(DBAgent)
            .filter(DBAgent.is_active == True)  # noqa: E712
            .order_by(DBAgent.agent_key.asc())
            .all()
        )
    finally:
        db.close()


def _fetch_head_output_contracts(agents: List[Any]) -> Dict[Any, Tuple[str, Optional[str]]]:
    """Output state and schema of each agent's head revision, as the runtime reads them."""
    revision_ids = [
        revision_id
        for revision_id in (getattr(row, "execution_revision_id", None) for row in agents)
        if revision_id is not None
    ]
    if not revision_ids:
        return {}
    db = SessionLocal()
    try:
        return {
            revision.id: (revision.output_state, revision.output_schema_key)
            for revision in db.query(
                AgentExecutionRevision.id,
                AgentExecutionRevision.output_state,
                AgentExecutionRevision.output_schema_key,
            ).filter(AgentExecutionRevision.id.in_(revision_ids))
        }
    finally:
        db.close()


def _normalize_tool_ids(raw_tool_ids: Any) -> Tuple[List[str], Optional[str]]:
    """Normalize DB tool_ids into a cleaned list; return error for invalid shapes."""
    if raw_tool_ids in (None, ""):
        return [], None
    if not isinstance(raw_tool_ids, list):
        return [], f"tool_ids must be a list, got {type(raw_tool_ids).__name__}"

    normalized: List[str] = []
    for item in raw_tool_ids:
        tool_id = str(item or "").strip()
        if not tool_id:
            continue
        if tool_id not in normalized:
            normalized.append(tool_id)
    return normalized, None


def _load_expected_system_agent_keys() -> Tuple[set[str], Optional[str]]:
    """Load expected system-agent keys from layered runtime agent definitions."""
    try:
        from src.lib.config.agent_loader import (
            canonical_system_agent_key,
            load_agent_definitions,
        )

        agent_defs = load_agent_definitions()
        expected_keys = {
            canonical_system_agent_key(agent)
            for agent in agent_defs.values()
        }
        return expected_keys, None
    except Exception as exc:
        return set(), f"Failed to load expected system agents from layered sources: {exc}"


def _allow_unseeded_package_runtime(
    *,
    actual_system_agent_keys: set[str],
    agent_count: int,
) -> bool:
    """Whether an empty database may bootstrap the active package profile."""
    return agent_count == 0 and not actual_system_agent_keys


@dataclass(frozen=True)
class _UnconfirmedDeactivation:
    """Finding updates for candidates whose deactivation was not confirmed."""

    finding_code: str
    details_by_key: Dict[str, str]


def _reconcile_unconfirmed_deactivations(
    report: Dict[str, Any],
    *,
    disable_reasons: Dict[str, str],
    confirmed_keys: set[str],
    detail_prefix: str,
    finding_code: str,
    count_as_failed: bool,
) -> Optional[_UnconfirmedDeactivation]:
    """Update an in-memory startup report for candidates not confirmed disabled."""
    unconfirmed_keys = set(disable_reasons) - confirmed_keys
    if not unconfirmed_keys:
        return None

    report_warnings = report.get("warnings")
    if not isinstance(report_warnings, list):
        report_warnings = []
        report["warnings"] = report_warnings

    details_by_key: Dict[str, str] = {}
    for agent in report.get("agents", []):
        agent_key = str(agent.get("agent_key") or "")
        if not agent.get("disabled") or agent_key not in unconfirmed_keys:
            continue
        reason = disable_reasons[agent_key]
        detail = f"{detail_prefix}: {reason or 'missing runtime tool dependencies'}"
        details_by_key[agent_key] = detail
        agent["disabled"] = False
        agent["disable_reason"] = None

        agent_warnings = agent.get("warnings")
        if not isinstance(agent_warnings, list):
            agent_warnings = []
            agent["warnings"] = agent_warnings
        old_agent_warning = f"Disabled: {reason}" if reason else None
        if old_agent_warning and old_agent_warning in agent_warnings:
            agent_warnings[agent_warnings.index(old_agent_warning)] = detail
        else:
            agent_warnings.append(detail)

        old_report_warning = f"{agent_key}: Disabled: {reason}" if reason else None
        new_report_warning = f"{agent_key}: {detail}"
        if old_report_warning and old_report_warning in report_warnings:
            report_warnings[report_warnings.index(old_report_warning)] = new_report_warning
        else:
            report_warnings.append(new_report_warning)

    summary = report.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        report["summary"] = summary
    summary["disabled_agent_count"] = sum(
        1 for agent in report.get("agents", []) if agent.get("disabled")
    )
    if count_as_failed:
        summary["deactivation_failed_agent_count"] = len(details_by_key)
    if report.get("status") == "healthy" and details_by_key:
        report["status"] = "degraded"

    return _UnconfirmedDeactivation(
        finding_code=finding_code,
        details_by_key=details_by_key,
    )


def _apply_unconfirmed_deactivations_to_findings(
    report: Dict[str, Any],
    findings: Tuple[AgentRuntimeValidationFinding, ...],
    unconfirmed: _UnconfirmedDeactivation,
) -> Tuple[AgentRuntimeValidationFinding, ...]:
    """Replace optimistic disabled findings for agents not confirmed disabled."""
    updated: List[AgentRuntimeValidationFinding] = []
    replaced_keys: set[str] = set()
    for finding in findings:
        if (
            finding.code == "agent_disabled_missing_tools"
            and finding.agent_key in unconfirmed.details_by_key
        ):
            replaced_keys.add(finding.agent_key)
            updated.append(
                AgentRuntimeValidationFinding(
                    code=unconfirmed.finding_code,
                    severity="warning",
                    message=unconfirmed.details_by_key[finding.agent_key],
                    agent_key=finding.agent_key,
                    visibility=finding.visibility,
                )
            )
        else:
            updated.append(finding)

    visibility_by_key = {
        str(agent.get("agent_key") or ""): (
            str(agent.get("visibility") or "").strip() or None
        )
        for agent in report.get("agents", [])
        if str(agent.get("agent_key") or "").strip()
    }
    for agent_key, detail in unconfirmed.details_by_key.items():
        if agent_key in replaced_keys:
            continue
        updated.append(
            AgentRuntimeValidationFinding(
                code=unconfirmed.finding_code,
                severity="warning",
                message=detail,
                agent_key=agent_key,
                visibility=visibility_by_key.get(agent_key),
            )
        )
    return tuple(updated)


def _disable_agents_with_missing_tools(
    report: Dict[str, Any],
    *,
    target_logger: Optional[logging.Logger] = None,
) -> Optional[_UnconfirmedDeactivation]:
    """Best-effort deactivate agents that reference unavailable tools."""
    disable_reasons = {
        str(agent.get("agent_key") or ""): str(agent.get("disable_reason") or "").strip()
        for agent in report.get("agents", [])
        if agent.get("disabled") and str(agent.get("agent_key") or "").strip()
    }
    if not disable_reasons:
        return None

    log = target_logger or logger
    db = None
    deactivation_failed = False
    pending_deactivations: List[Tuple[str, str]] = []
    try:
        db = SessionLocal()
        rows = (
            db.query(DBAgent)
            .filter(DBAgent.agent_key.in_(sorted(disable_reasons)))
            .all()
        )
        for row in rows:
            row.is_active = False
            row.supervisor_enabled = False
            agent_key = str(row.agent_key)
            reason = disable_reasons.get(agent_key) or "missing runtime tool dependencies"
            pending_deactivations.append((agent_key, reason))
        db.commit()
    except Exception as exc:
        deactivation_failed = True
        if db is not None:
            try:
                db.rollback()
            except Exception as rollback_exc:
                log.warning(
                    "Failed to roll back agent deactivation transaction (exception_type=%s)",
                    type(rollback_exc).__name__,
                    extra={"sentry_skip_event": True},
                )
        exception_type = type(exc).__name__
        message = "Failed to deactivate agent rows with missing runtime tool dependencies"
        log.error(
            "%s (exception_type=%s)",
            message,
            exception_type,
            extra={"sentry_skip_event": True},
        )
        try:
            report_runtime_exception(
                sanitized_runtime_error(message),
                component="agent_studio",
                operation="startup_agent_deactivation_failed",
                context={
                    "type": exception_type,
                    "candidate_count": len(disable_reasons),
                },
                fingerprint=[
                    "agent_studio",
                    "startup_agent_deactivation_failed",
                    exception_type,
                ],
                include_request=False,
            )
        except Exception as report_exc:
            log.warning(
                "Failed to report startup agent deactivation failure (exception_type=%s)",
                type(report_exc).__name__,
                extra={"sentry_skip_event": True},
            )
        return _reconcile_unconfirmed_deactivations(
            report,
            disable_reasons=disable_reasons,
            confirmed_keys=set(),
            detail_prefix=f"Startup could not confirm deactivation ({exception_type})",
            finding_code="agent_deactivation_failed",
            count_as_failed=True,
        )
    finally:
        if db is not None:
            try:
                db.close()
            except Exception as close_exc:
                close_exception_type = type(close_exc).__name__
                close_message = "Failed to close agent deactivation database session"
                log.warning(
                    "%s (exception_type=%s)",
                    close_message,
                    close_exception_type,
                    extra={"sentry_skip_event": True},
                )
                if not deactivation_failed:
                    try:
                        report_runtime_exception(
                            sanitized_runtime_error(close_message),
                            component="agent_studio",
                            operation="startup_agent_deactivation_close_failed",
                            level="warning",
                            context={"type": close_exception_type},
                            fingerprint=[
                                "agent_studio",
                                "startup_agent_deactivation_close_failed",
                                close_exception_type,
                            ],
                            include_request=False,
                        )
                    except Exception as report_exc:
                        log.warning(
                            "Failed to report startup agent deactivation session close failure (exception_type=%s)",
                            type(report_exc).__name__,
                            extra={"sentry_skip_event": True},
                        )

    for agent_key, reason in pending_deactivations:
        log.warning(
            "Agent '%s' disabled: %s",
            _escape_log_value(agent_key),
            _escape_log_value(reason),
        )
    confirmed_keys = {agent_key for agent_key, _reason in pending_deactivations}
    return _reconcile_unconfirmed_deactivations(
        report,
        disable_reasons=disable_reasons,
        confirmed_keys=confirmed_keys,
        detail_prefix="Startup could not confirm deactivation (row not found)",
        finding_code="agent_deactivation_unconfirmed",
        count_as_failed=False,
    )


def _should_warn_for_user_agent_contract_violation(
    *,
    strict: bool,
    visibility: str,
) -> bool:
    """Whether user-owned agent contract drift should be advisory at startup."""
    return not strict and visibility in {"private", "project"}


def build_agent_runtime_report_with_findings(
    *,
    strict_mode: Optional[bool] = None,
) -> Tuple[Dict[str, Any], Tuple[AgentRuntimeValidationFinding, ...]]:
    """Build runtime diagnostics report alongside typed structural findings."""
    strict = (
        get_agent_runtime_validation_strict_mode()
        if strict_mode is None
        else bool(strict_mode)
    )
    errors: List[str] = []
    warnings: List[str] = []
    findings: List[AgentRuntimeValidationFinding] = []
    agent_payload: List[Dict[str, Any]] = []

    def _record_report_finding(
        severity: ValidationSeverity,
        code: str,
        message: str,
    ) -> None:
        findings.append(
            AgentRuntimeValidationFinding(
                code=code,
                severity=severity,
                message=message,
            )
        )
        if severity == "error":
            errors.append(message)
        else:
            warnings.append(message)

    try:
        load_models()
        models_by_id = index_models(list_models())  # replaced ids resolve to their entry (ALL-1708)
    except Exception as exc:
        _record_report_finding("error", "models_load_failed", f"Failed to load models.yaml: {exc}")
        return (
            {
                "status": "unhealthy",
                "strict_mode": strict,
                "validated_at": _now_iso(),
                "errors": errors,
                "warnings": warnings,
                "agents": [],
                "summary": {
                    "agent_count": 0,
                    "unhealthy_agent_count": 0,
                    "degraded_agent_count": 0,
                    "missing_tool_backfill_candidates": 0,
                    "critical_missing_tool_backfill_candidates": 0,
                    "missing_system_agent_count": 0,
                },
            },
            tuple(findings),
        )

    try:
        policy = _load_runtime_policy()
    except Exception as exc:
        _record_report_finding(
            "error",
            "runtime_policy_load_failed",
            f"Failed to load runtime tool policy: {exc}",
        )
        return (
            {
                "status": "unhealthy",
                "strict_mode": strict,
                "validated_at": _now_iso(),
                "errors": errors,
                "warnings": warnings,
                "agents": [],
                "summary": {
                    "agent_count": 0,
                    "unhealthy_agent_count": 0,
                    "degraded_agent_count": 0,
                    "missing_tool_backfill_candidates": 0,
                    "critical_missing_tool_backfill_candidates": 0,
                    "missing_system_agent_count": 0,
                },
            },
            tuple(findings),
        )

    tool_bindings = dict(policy["tool_bindings"])
    canonicalize_tool_id = policy["canonicalize_tool_id"]
    document_tool_ids = set(policy["document_tool_ids"])
    package_required_tool_ids = set(policy["package_required_tool_ids"])
    critical_tool_ids = document_tool_ids | package_required_tool_ids

    agents = _fetch_active_agents()
    head_output_contracts = _fetch_head_output_contracts(agents)
    system_rows_by_key: Dict[str, Dict[str, Any]] = {}

    # First pass: gather canonicalized system template tool profiles.
    for row in agents:
        raw_tool_ids, tool_shape_error = _normalize_tool_ids(getattr(row, "tool_ids", []))
        canonical_tool_ids: List[str] = []
        if tool_shape_error is None:
            for tool_id in raw_tool_ids:
                canonical_id = str(canonicalize_tool_id(tool_id)).strip()
                if canonical_id and canonical_id not in canonical_tool_ids:
                    canonical_tool_ids.append(canonical_id)

        if getattr(row, "visibility", None) == "system":
            system_rows_by_key[str(row.agent_key)] = {
                "tool_ids": canonical_tool_ids,
                "has_critical_tools": bool(set(canonical_tool_ids) & critical_tool_ids),
            }

    missing_system_agent_count = 0
    expected_system_agent_keys, expected_system_agent_error = _load_expected_system_agent_keys()
    if expected_system_agent_error:
        _record_report_finding(
            "warning",
            "expected_system_agents_load_failed",
            expected_system_agent_error,
        )
    else:
        actual_system_agent_keys = set(system_rows_by_key.keys())
        missing_system_agents = sorted(expected_system_agent_keys - actual_system_agent_keys)
        if missing_system_agents:
            missing_system_agent_count = len(missing_system_agents)
            if _allow_unseeded_package_runtime(
                actual_system_agent_keys=actual_system_agent_keys,
                agent_count=len(agents),
            ):
                _record_report_finding(
                    "warning",
                    "unseeded_system_agents_bootstrap",
                    "No active system agents are seeded yet; allowing package runtime "
                    "bootstrap with expected agent(s): "
                    + ", ".join(missing_system_agents),
                )
            else:
                _record_report_finding(
                    "error",
                    "missing_system_agents",
                    "Missing active system agents in unified agents table: "
                    + ", ".join(missing_system_agents),
                )

    unhealthy_agent_count = 0
    degraded_agent_count = 0
    disabled_agent_count = 0
    missing_tool_candidates = 0
    critical_missing_tool_candidates = 0

    for row in agents:
        agent_key = str(getattr(row, "agent_key", "") or "")
        visibility = str(getattr(row, "visibility", "") or "").strip()
        row_errors: List[str] = []
        row_warnings: List[str] = []
        disable_reason: Optional[str] = None

        def _record_agent_finding(
            severity: ValidationSeverity,
            code: str,
            detail: str,
        ) -> None:
            findings.append(
                AgentRuntimeValidationFinding(
                    code=code,
                    severity=severity,
                    message=detail,
                    agent_key=agent_key,
                    visibility=visibility or None,
                )
            )
            if severity == "error":
                row_errors.append(detail)
                errors.append(f"{agent_key}: {detail}")
            else:
                row_warnings.append(detail)
                warnings.append(f"{agent_key}: {detail}")

        raw_tool_ids, tool_shape_error = _normalize_tool_ids(getattr(row, "tool_ids", []))
        canonical_tool_ids: List[str] = []

        if tool_shape_error:
            _record_agent_finding("error", "invalid_tool_ids_shape", tool_shape_error)
        else:
            unknown_tool_ids: List[str] = []
            for tool_id in raw_tool_ids:
                canonical_id = str(canonicalize_tool_id(tool_id)).strip()
                if canonical_id and canonical_id not in canonical_tool_ids:
                    canonical_tool_ids.append(canonical_id)
                if canonical_id and canonical_id not in tool_bindings:
                    unknown_tool_ids.append(tool_id)
            if unknown_tool_ids:
                _record_agent_finding(
                    "warning",
                    "unknown_tool_ids",
                    "Unknown tool_ids: " + ", ".join(sorted(set(unknown_tool_ids))),
                )
                disable_reason = (
                    "references tools from uninstalled package(s). Install the "
                    "required package and restart to enable."
                )
                _record_agent_finding(
                    "warning",
                    "agent_disabled_missing_tools",
                    "Disabled: " + disable_reason,
                )

        model_id = str(getattr(row, "model_id", "") or "").strip()
        reasoning = getattr(row, "model_reasoning", None)
        if isinstance(reasoning, str) and reasoning.strip():
            from src.lib.openai_agents.config import normalize_reasoning_effort

            if normalize_reasoning_effort(reasoning) is None:
                _record_agent_finding(
                    "warning",
                    "invalid_model_reasoning",
                    f"Invalid model_reasoning '{reasoning}'",
                )

        user_id = getattr(row, "user_id", None)
        project_id = getattr(row, "project_id", None)

        output_schema_key = str(getattr(row, "output_schema_key", "") or "").strip()
        for compat_code, compat_detail in agent_runtime_compatibility_errors(
            model_id=model_id,
            model_reasoning=reasoning,
            output_schema_key=output_schema_key,
            models_by_id=models_by_id,
        ).items():
            _record_agent_finding("error", compat_code, compat_detail)

        for violation in validate_agent_finalize_tool_invariant(
            agent_key=agent_key,
            category=str(getattr(row, "category", "") or ""),
            output_schema_key=output_schema_key,
            tool_ids=canonical_tool_ids,
        ):
            finalize_severity: ValidationSeverity = (
                "warning"
                if _should_warn_for_user_agent_contract_violation(
                    strict=strict,
                    visibility=visibility,
                )
                else "error"
            )
            _record_agent_finding(finalize_severity, violation.reason, violation.detail)
        # Group-scoped tools count too: an extraction agent may not gain a lookup for any group.
        group_rule_tool_ids = [
            str(rule.get("tool_id") or "")
            for rule in ((getattr(row, "group_tool_policy", None) or {}).get("rules") or [])
            if isinstance(rule, dict)
        ]
        # Classified from the head revision's saved output, as the runtime classifies it.
        head_output_state, head_output_schema_key = head_output_contracts.get(
            getattr(row, "execution_revision_id", None), (None, None)
        )
        identity_lookups = identity_lookup_tools_on_extraction_agent(
            [*canonical_tool_ids, *group_rule_tool_ids],
            output_state=head_output_state,
            output_schema_key=head_output_schema_key,
        )
        if identity_lookups:
            detail = extraction_identity_lookup_message(
                f"Agent '{agent_key}'", identity_lookups
            )
            lookup_severity: ValidationSeverity = (
                "warning"
                if _should_warn_for_user_agent_contract_violation(
                    strict=strict,
                    visibility=visibility,
                )
                else "error"
            )
            _record_agent_finding(
                lookup_severity,
                "extraction_identity_lookup_forbidden",
                detail,
            )

        validator_forbidden = forbidden_tools_on_validator(
            [*canonical_tool_ids, *group_rule_tool_ids],
            output_schema_key=getattr(row, "output_schema_key", None) if visibility == "system" else head_output_schema_key,
        )
        if validator_forbidden:
            detail = validator_tool_message(
                f"Agent '{agent_key}'", validator_forbidden,
            )
            validator_severity: ValidationSeverity = (
                "warning"
                if _should_warn_for_user_agent_contract_violation(
                    strict=strict,
                    visibility=visibility,
                )
                else "error"
            )
            _record_agent_finding(
                validator_severity,
                "validator_forbidden_tool",
                detail,
            )

        if visibility == "project" and project_id is None:
            _record_agent_finding(
                "error",
                "project_visibility_missing_project_id",
                "project visibility requires project_id",
            )
        if visibility in {"private", "project"} and user_id is None:
            _record_agent_finding(
                "error",
                "user_visibility_missing_user_id",
                f"{visibility} visibility requires user_id",
            )
        if visibility == "system" and user_id is not None:
            _record_agent_finding(
                "warning",
                "system_visibility_unexpected_user_id",
                "system visibility should typically have null user_id",
            )

        template_source = str(getattr(row, "template_source", "") or "").strip()
        missing_tool_candidate = False
        critical_missing_tool_candidate = False
        suggested_tool_ids: List[str] = []

        if template_source and visibility in {"private", "project"}:
            parent_profile = system_rows_by_key.get(template_source)
            if parent_profile is None:
                _record_agent_finding(
                    "warning",
                    "missing_template_source",
                    f"template_source '{template_source}' does not match an active system template",
                )
            else:
                parent_tool_ids = list(parent_profile.get("tool_ids", []))
                suggested_tool_ids = parent_tool_ids
                parent_has_critical_tools = bool(parent_profile.get("has_critical_tools"))
                if not canonical_tool_ids and parent_tool_ids:
                    missing_tool_candidate = True
                    missing_tool_candidates += 1
                    if parent_has_critical_tools:
                        critical_missing_tool_candidate = True
                        critical_missing_tool_candidates += 1
                        message = (
                            f"Likely missing critical tools from template '{template_source}'. "
                            f"Suggested restore: {', '.join(parent_tool_ids)}"
                        )
                        _record_agent_finding(
                            "error" if strict else "warning",
                            "missing_critical_template_tools",
                            message,
                        )
                    else:
                        _record_agent_finding(
                            "warning",
                            "missing_template_tools",
                            f"Likely missing tools from template '{template_source}'. "
                            f"Suggested restore: {', '.join(parent_tool_ids)}",
                        )

        if row_errors:
            unhealthy_agent_count += 1
        elif row_warnings:
            degraded_agent_count += 1
        if disable_reason:
            disabled_agent_count += 1

        agent_payload.append(
            {
                "agent_key": agent_key,
                "name": str(getattr(row, "name", "") or ""),
                "visibility": visibility,
                "template_source": template_source or None,
                "model_id": model_id,
                "tool_ids": canonical_tool_ids,
                "errors": row_errors,
                "warnings": row_warnings,
                "disabled": bool(disable_reason),
                "disable_reason": disable_reason,
                "missing_tool_backfill_candidate": missing_tool_candidate,
                "critical_missing_tool_backfill_candidate": critical_missing_tool_candidate,
                "suggested_tool_ids": suggested_tool_ids,
            }
        )

    status = "healthy"
    if errors:
        status = "unhealthy"
    elif warnings:
        status = "degraded"

    return (
        {
            "status": status,
            "strict_mode": strict,
            "validated_at": _now_iso(),
            "errors": errors,
            "warnings": warnings,
            "agents": agent_payload,
            "summary": {
                "agent_count": len(agent_payload),
                "unhealthy_agent_count": unhealthy_agent_count,
                "degraded_agent_count": degraded_agent_count,
                "disabled_agent_count": disabled_agent_count,
                "deactivation_failed_agent_count": 0,
                "missing_tool_backfill_candidates": missing_tool_candidates,
                "critical_missing_tool_backfill_candidates": critical_missing_tool_candidates,
                "missing_system_agent_count": missing_system_agent_count,
            },
        },
        tuple(findings),
    )


def build_agent_runtime_report(
    *,
    strict_mode: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build diagnostics report for runtime agent configuration safety."""
    report, _ = build_agent_runtime_report_with_findings(strict_mode=strict_mode)
    return report


def log_agent_runtime_validation_findings(
    findings: Sequence[AgentRuntimeValidationFinding],
    *,
    target_logger: Optional[logging.Logger] = None,
) -> int:
    """Log each typed runtime validation warning and error on its own WARNING line.

    Logs only structural metadata (severity, agent_key, class, visibility) and
    never prompt text, curator names, agent display names, or environment values.
    """
    log = target_logger or logger
    logged = 0
    for finding in findings:
        if not isinstance(finding, AgentRuntimeValidationFinding):
            raise TypeError(
                "Expected AgentRuntimeValidationFinding, "
                f"got {type(finding).__name__}"
            )
        agent_key, code, visibility = _format_finding_scope(finding)
        extra: Dict[str, Any] = {
            "agent_key": agent_key,
            "validation_severity": finding.severity,
            "warning_class": code,
            "visibility": visibility,
        }
        if finding.code == "agent_deactivation_failed":
            extra["sentry_skip_event"] = True
        log.warning(
            "Agent runtime validation %s (agent_key=%s class=%s visibility=%s)",
            finding.severity,
            agent_key,
            code,
            visibility,
            extra=extra,
        )
        logged += 1
    return logged


def _format_sanitized_failure_message(
    findings: Sequence[AgentRuntimeValidationFinding],
) -> str:
    """Build a startup failure message containing only structural finding metadata."""
    error_summaries: List[str] = []
    for finding in findings:
        if finding.severity != "error":
            continue
        agent_key, code, visibility = _format_finding_scope(finding)
        error_summaries.append(
            f"agent_key={agent_key} class={code} visibility={visibility}"
        )
    if not error_summaries:
        raise ValueError("Cannot format runtime validation failure without error findings")
    return "Agent runtime validation failed: " + "; ".join(error_summaries)


def validate_and_cache_agent_runtime_contracts(
    *,
    strict_mode: Optional[bool] = None,
    log: Optional[logging.Logger] = None,
    sanitize_error_message: bool = False,
) -> Dict[str, Any]:
    """Validate agent runtime contracts, log findings, and cache startup report."""
    global _startup_report

    try:
        report, findings = build_agent_runtime_report_with_findings(
            strict_mode=strict_mode,
        )
    except Exception as exc:
        if sanitize_error_message:
            finding = AgentRuntimeValidationFinding(
                code="runtime_validation_failed",
                severity="error",
                message=f"Agent runtime validation raised {type(exc).__name__}",
            )
            log_agent_runtime_validation_findings((finding,), target_logger=log)
            raise RuntimeError(
                _format_sanitized_failure_message((finding,))
            ) from None
        raise
    is_valid = len(report.get("errors", [])) == 0
    unconfirmed_deactivations = _disable_agents_with_missing_tools(
        report,
        target_logger=log,
    )
    if unconfirmed_deactivations is not None:
        findings = _apply_unconfirmed_deactivations_to_findings(
            report,
            findings,
            unconfirmed_deactivations,
        )
    _startup_report = deepcopy(report)
    log_agent_runtime_validation_findings(findings, target_logger=log)
    if not is_valid:
        if sanitize_error_message:
            raise RuntimeError(_format_sanitized_failure_message(findings))
        joined = "; ".join(report.get("errors", []))
        raise RuntimeError(f"Agent runtime validation failed: {joined}")
    return report


def get_startup_agent_validation_report() -> Optional[Dict[str, Any]]:
    """Return cached startup agent validation report, if available."""
    if _startup_report is None:
        return None
    return deepcopy(_startup_report)


def reset_startup_agent_validation_report() -> None:
    """Clear cached startup agent validation report (tests)."""
    global _startup_report
    _startup_report = None
