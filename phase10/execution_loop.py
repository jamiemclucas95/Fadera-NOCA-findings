"""Bounded Plan-Execute-Observe-Replan controller for Fadera Studio.

Implements Fadera's Action-First, independently verified, bounded execution loop
with 10-class failure classification, FIFO-256 operation deduplication, strict
zero-replay on uncertain writes, safe bounded replanning, and unified undo
payload recording.

Hard safety guarantees:
- Strict zero-replay on ``UNKNOWN_WRITE_OUTCOME``: timeouts, connection resets,
  and ambiguous/unconfirmed write outcomes NEVER blindly retry the write.
  Instead, the controller runs a bounded read-only inspection (``readback_first``)
  and halts dependent writes.
- Independent readback verification: every mutating operation MUST be confirmed
  by an independent readback check (``verified_by_readback=True``). Executor or
  model prose claiming success NEVER counts as ``ok=True`` for a write.
- Hard execution bounds: total steps never exceed ``max_steps`` (default 12)
  and replans never exceed ``max_replans`` (default 2).
- Action-First rescue: when a primary planner returns prose advice (``steps=[]``)
  for an execution request, the controller queries the semantic composer and/or
  capability registry to build and validate an executable plan before downgrading
  to advice.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
import time
from typing import Any, Callable
import uuid

try:  # Optional integration with Fadera's stdlib-only fallback_strategy module.
    from fallback_strategy import (
        _UNCERTAIN_WRITE_REASONS as _FS_UNCERTAIN_REASONS,
        _UNCERTAIN_WRITE_TOKENS as _FS_UNCERTAIN_TOKENS,
        choose_alternative as _choose_alternative,
    )
except Exception:  # pragma: no cover - standalone fallback
    _FS_UNCERTAIN_REASONS = frozenset({
        "uncertain_write",
        "write_uncertain",
        "write_timeout",
        "timeout_after_write",
        "partial_write",
        "readback_mismatch",
        "ambiguous_outcome",
        "transport_lost_after_send",
        "connection_drop_mid_write",
        "unknown_write_state",
        "ambiguous_write",
        "unconfirmed",
        "outcome_unknown",
        "timeout",
        "write_timed_out",
        "bridge_disconnected",
        "readback_timeout",
        "readback_failed",
        "stale_post_frame",
        "identity_drifted",
        "http_504",
    })
    _FS_UNCERTAIN_TOKENS = (
        "uncertain",
        "partial_write",
        "timeout_after_write",
        "readback_mismatch",
        "mid_write",
        "ambiguous_outcome",
        "lost_after_send",
        "ambiguous_write",
        "unconfirmed",
        "outcome_unknown",
        "write_timed_out",
        "bridge_disconnected",
        "readback_timeout",
        "readback_failed",
        "stale_post_frame",
        "identity_drifted",
        "http_504",
    )
    _choose_alternative = None


class FailureClass(str, Enum):
    """10-class execution failure taxonomy for Fadera Studio."""

    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    INCORRECT_ROUTING = "incorrect_routing"
    MISSING_CONTEXT = "missing_context"
    INVALID_ARGUMENTS = "invalid_arguments"
    STALE_PROJECT_STATE = "stale_project_state"
    MISSING_ASSET = "missing_asset"
    VERSION_INCOMPATIBILITY = "version_incompatibility"
    CONNECTION_FAILURE = "connection_failure"
    PARTIAL_EXECUTION = "partial_execution"
    UNKNOWN_WRITE_OUTCOME = "unknown_write_outcome"


VALID_RECEIPT_STATUSES = frozenset({
    "verified",
    "failed",
    "unknown_outcome",
    "skipped",
    "rolled_back",
})


@dataclass
class PlanStep:
    """Single bounded step inside an ExecutionPlan."""

    capability_id: str
    arguments: dict[str, Any] = field(default_factory=dict)
    mutates: bool | None = None
    operation_id: str = ""
    step_id: str = ""
    depends_on: list[str] = field(default_factory=list)
    target_ids: list[str] = field(default_factory=list)
    readback_capability: str | None = None
    readback_arguments: dict[str, Any] = field(default_factory=dict)
    expected_state: dict[str, Any] = field(default_factory=dict)
    undo_capability: str | None = None
    undo_arguments: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        if not self.operation_id:
            self.operation_id = f"op-{uuid.uuid4().hex[:12]}"
        if not self.step_id:
            self.step_id = self.operation_id


@dataclass
class ExecutionPlan:
    """Structured execution plan produced by a primary planner or composer."""

    plan_id: str = ""
    steps: list[PlanStep] = field(default_factory=list)
    intent: str = ""
    reply_template: str = ""
    is_execution_request: bool = True
    source: str = "primary"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.plan_id:
            self.plan_id = f"plan-{uuid.uuid4().hex[:12]}"


@dataclass
class OperationReceipt:
    """Auditable execution receipt for a single planned operation."""

    operation_id: str
    capability_id: str
    arguments: dict[str, Any]
    mutates: bool
    status: str  # verified | failed | unknown_outcome | skipped | rolled_back
    failure_class: FailureClass | None = None
    before_state: dict[str, Any] = field(default_factory=dict)
    after_state: dict[str, Any] = field(default_factory=dict)
    verified_by_readback: bool = False
    target_ids: list[str] = field(default_factory=list)
    undo_payload: dict[str, Any] | None = None
    latency_ms: float = 0.0
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_RECEIPT_STATUSES:
            raise ValueError(
                f"Invalid OperationReceipt status {self.status!r}; "
                f"expected one of {sorted(VALID_RECEIPT_STATUSES)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "capability_id": self.capability_id,
            "arguments": dict(self.arguments),
            "mutates": self.mutates,
            "status": self.status,
            "failure_class": self.failure_class.value if self.failure_class else None,
            "before_state": dict(self.before_state),
            "after_state": dict(self.after_state),
            "verified_by_readback": self.verified_by_readback,
            "target_ids": list(self.target_ids),
            "undo_payload": dict(self.undo_payload) if self.undo_payload else None,
            "latency_ms": round(self.latency_ms, 3),
            "detail": self.detail,
        }


@dataclass
class ExecutionResult:
    """Final bounded outcome of a plan-execute-observe-replan turn."""

    ok: bool
    reply: str
    plan_id: str
    receipts: list[OperationReceipt] = field(default_factory=list)
    replans_used: int = 0
    verified_writes: int = 0
    failure_class: FailureClass | None = None
    recovery_taken: list[str] = field(default_factory=list)
    downgraded_to_advice: bool = False

    @property
    def undo_stack(self) -> list[dict[str, Any]]:
        """Verified write undo payloads in reverse execution order."""
        return [
            dict(r.undo_payload)
            for r in reversed(self.receipts)
            if r.mutates and r.status == "verified" and r.undo_payload
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reply": self.reply,
            "plan_id": self.plan_id,
            "receipts": [r.to_dict() for r in self.receipts],
            "replans_used": self.replans_used,
            "verified_writes": self.verified_writes,
            "failure_class": self.failure_class.value if self.failure_class else None,
            "recovery_taken": list(self.recovery_taken),
            "downgraded_to_advice": self.downgraded_to_advice,
        }


# ---------------------------------------------------------------------------
# 10-class deterministic failure classification
# ---------------------------------------------------------------------------

_PRE_SEND_CONNECTION_TOKENS = (
    "connection_refused",
    "connection refused",
    "not_connected",
    "not connected",
    "bridge_offline",
    "bridge offline",
    "daw_not_running",
    "daw not running",
    "host_unreachable",
    "host unreachable",
    "connection_failure",
    "cannot connect",
    "failed to connect",
)

_UNKNOWN_WRITE_EXTRA_TOKENS = (
    "unknown_write_outcome",
    "connection reset",
    "connection_reset",
    "broken pipe",
    "broken_pipe",
    "connection aborted",
    "timed out",
    "timeout",
    "eof",
    "ambiguous",
)

_PARTIAL_EXECUTION_TOKENS = (
    "partial_execution",
    "partial execution",
    "partial_batch",
    "incomplete_batch",
    "partially_applied",
)

_STALE_STATE_TOKENS = (
    "stale_project_state",
    "stale_state",
    "stale state",
    "stale_target",
    "stale_snapshot",
    "target_not_found",
    "track_moved",
    "clip_deleted",
    "object_disappeared",
    "state_version_mismatch",
    "index_out_of_range",
    "index out of range",
    "outdated_state",
    "target_changed",
)

_MISSING_CONTEXT_TOKENS = (
    "missing_context",
    "missing context",
    "unknown_target",
    "ambiguous_target",
    "need_track_list",
    "need_clip_notes",
    "missing_state",
    "unresolved_reference",
    "context_required",
    "missing_track_id",
    "missing_clip_id",
    "no_active_track",
    "no_selected_clip",
)

_MISSING_ASSET_TOKENS = (
    "missing_asset",
    "missing asset",
    "plugin_missing",
    "plugin_unavailable",
    "not_installed",
    "not installed",
    "sample_not_found",
    "preset_not_found",
    "missing_plugin",
    "missing_sample",
    "device_unavailable",
    "asset_not_found",
    "synth_not_found",
)

_VERSION_INCOMPAT_TOKENS = (
    "version_incompatibility",
    "version incompatibility",
    "edition_gated",
    "license_required",
    "suite_only",
    "not_in_edition",
    "unsupported_by_edition",
    "version_mismatch",
    "demo_plugin",
    "daw_version_unsupported",
    "requires_ableton",
    "requires_fl",
)

_INVALID_ARGS_TOKENS = (
    "invalid_arguments",
    "invalid arguments",
    "invalid_arg",
    "validation_error",
    "schema_error",
    "missing_required_argument",
    "missing required",
    "out_of_range",
    "out of range",
    "bad_arguments",
    "invalid_parameter",
    "invalid value",
)

_INCORRECT_ROUTING_TOKENS = (
    "incorrect_routing",
    "incorrect routing",
    "wrong_host",
    "cross_host",
    "host_mismatch",
    "wrong_tool",
    "wrong_route",
    "misrouted",
    "route_mismatch",
    "wrong_daw",
)

_UNSUPPORTED_CAP_TOKENS = (
    "unsupported_capability",
    "unsupported capability",
    "unknown_tool",
    "tool_unavailable",
    "capability_missing",
    "not_supported",
    "not supported",
    "no_api_control",
    "unimplemented",
    "unsupported_action",
)


def _norm_token(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().replace("-", "_").split())


def classify_failure(
    error: Any = None,
    *,
    mutates: bool = False,
    reason: str = "",
    detail: str = "",
) -> FailureClass:
    """Deterministically map an exception, error dict, or reason string into
    one of the 10 explicit ``FailureClass`` values.

    Safety rule: on ``mutates=True``, any mid-flight transport ambiguity
    (``TimeoutError``, ``ConnectionResetError``, ``BrokenPipeError``,
    ``ConnectionAbortedError``, ``EOFError``, or uncertain-write tokens) MUST
    classify as ``FailureClass.UNKNOWN_WRITE_OUTCOME``.
    """
    # 1. Explicit FailureClass instance or exact string in dict/reason.
    if isinstance(error, FailureClass):
        return error

    raw_code = ""
    raw_msg = ""
    if isinstance(error, dict):
        fc = error.get("failure_class")
        if isinstance(fc, FailureClass):
            return fc
        if isinstance(fc, str) and fc.strip():
            try:
                return FailureClass(fc.strip().casefold())
            except ValueError:
                raw_code = fc
        raw_code = str(error.get("error_code") or error.get("code") or error.get("reason") or raw_code)
        raw_msg = str(error.get("error") or error.get("detail") or error.get("message") or "")
    elif isinstance(error, BaseException):
        raw_msg = str(error)

    combined = " ".join(
        part for part in (_norm_token(reason), _norm_token(raw_code), _norm_token(raw_msg), _norm_token(detail))
        if part
    )

    # Exact enum match in reason/code first.
    for candidate in (_norm_token(reason), _norm_token(raw_code)):
        if candidate:
            try:
                return FailureClass(candidate)
            except ValueError:
                pass

    # 2. Exception-type safety checks (before loose string heuristics).
    if isinstance(error, ConnectionRefusedError):
        return FailureClass.CONNECTION_FAILURE

    if isinstance(error, (TimeoutError, ConnectionResetError, BrokenPipeError, ConnectionAbortedError, EOFError)):
        return FailureClass.UNKNOWN_WRITE_OUTCOME if mutates else FailureClass.CONNECTION_FAILURE

    if isinstance(error, ConnectionError):
        # Generic ConnectionError during a write is ambiguous unless explicitly pre-send refused.
        if mutates and not any(tok in combined for tok in _PRE_SEND_CONNECTION_TOKENS):
            return FailureClass.UNKNOWN_WRITE_OUTCOME
        return FailureClass.CONNECTION_FAILURE

    if isinstance(error, NotImplementedError):
        return FailureClass.UNSUPPORTED_CAPABILITY

    # 3. Uncertain write outcome (highest safety priority for mutating ops).
    if any(tok in combined for tok in _PRE_SEND_CONNECTION_TOKENS):
        return FailureClass.CONNECTION_FAILURE

    if mutates:
        if any(tok == combined or tok in combined for tok in _FS_UNCERTAIN_REASONS):
            return FailureClass.UNKNOWN_WRITE_OUTCOME
        if any(tok in combined for tok in _FS_UNCERTAIN_TOKENS):
            return FailureClass.UNKNOWN_WRITE_OUTCOME
        if any(tok in combined for tok in _UNKNOWN_WRITE_EXTRA_TOKENS):
            return FailureClass.UNKNOWN_WRITE_OUTCOME
    elif "unknown_write_outcome" in combined:
        return FailureClass.UNKNOWN_WRITE_OUTCOME

    # 4. Remaining deterministic classes.
    if any(tok in combined for tok in _PARTIAL_EXECUTION_TOKENS):
        return FailureClass.PARTIAL_EXECUTION

    if any(tok in combined for tok in _STALE_STATE_TOKENS):
        return FailureClass.STALE_PROJECT_STATE

    if any(tok in combined for tok in _MISSING_CONTEXT_TOKENS):
        return FailureClass.MISSING_CONTEXT

    if any(tok in combined for tok in _MISSING_ASSET_TOKENS):
        return FailureClass.MISSING_ASSET

    if any(tok in combined for tok in _VERSION_INCOMPAT_TOKENS):
        return FailureClass.VERSION_INCOMPATIBILITY

    if any(tok in combined for tok in _INCORRECT_ROUTING_TOKENS):
        return FailureClass.INCORRECT_ROUTING

    if any(tok in combined for tok in _INVALID_ARGS_TOKENS):
        return FailureClass.INVALID_ARGUMENTS

    if any(tok in combined for tok in _UNSUPPORTED_CAP_TOKENS):
        return FailureClass.UNSUPPORTED_CAPABILITY

    if isinstance(error, (ValueError, TypeError, KeyError)):
        return FailureClass.INVALID_ARGUMENTS

    if "timeout" in combined or "connection" in combined or "disconnect" in combined or "socket" in combined:
        return FailureClass.UNKNOWN_WRITE_OUTCOME if mutates else FailureClass.CONNECTION_FAILURE

    return FailureClass.UNSUPPORTED_CAPABILITY


# ---------------------------------------------------------------------------
# Helpers for coercing plans, steps, and readback checks
# ---------------------------------------------------------------------------

def _coerce_step(raw: PlanStep | dict[str, Any]) -> PlanStep:
    if isinstance(raw, PlanStep):
        return raw
    if not isinstance(raw, dict):
        raise TypeError(f"Expected PlanStep or dict, got {type(raw).__name__}")
    return PlanStep(
        capability_id=str(raw.get("capability_id") or raw.get("tool") or raw.get("action") or "").strip(),
        arguments=dict(raw.get("arguments") or raw.get("args") or {}),
        mutates=raw.get("mutates"),
        operation_id=str(raw.get("operation_id") or ""),
        step_id=str(raw.get("step_id") or ""),
        depends_on=list(raw.get("depends_on") or []),
        target_ids=list(raw.get("target_ids") or []),
        readback_capability=raw.get("readback_capability"),
        readback_arguments=dict(raw.get("readback_arguments") or {}),
        expected_state=dict(raw.get("expected_state") or {}),
        undo_capability=raw.get("undo_capability"),
        undo_arguments=dict(raw.get("undo_arguments") or {}),
        description=str(raw.get("description") or ""),
    )


def _coerce_plan(raw: ExecutionPlan | dict[str, Any] | None, *, intent: str = "") -> ExecutionPlan:
    if raw is None:
        return ExecutionPlan(steps=[], intent=intent)
    if isinstance(raw, ExecutionPlan):
        return raw
    if isinstance(raw, dict):
        steps = [_coerce_step(s) for s in (raw.get("steps") or [])]
        return ExecutionPlan(
            plan_id=str(raw.get("plan_id") or ""),
            steps=steps,
            intent=str(raw.get("intent") or intent),
            reply_template=str(raw.get("reply_template") or raw.get("reply") or ""),
            is_execution_request=bool(raw.get("is_execution_request", True)),
            source=str(raw.get("source") or "primary"),
            metadata=dict(raw.get("metadata") or {}),
        )
    raise TypeError(f"Expected ExecutionPlan, dict, or None, got {type(raw).__name__}")


def _state_matches_expected(after_state: dict[str, Any], expected: dict[str, Any]) -> bool:
    if not expected:
        return True
    for key, expected_val in expected.items():
        if key not in after_state:
            return False
        actual_val = after_state[key]
        if isinstance(expected_val, dict) and isinstance(actual_val, dict):
            if not _state_matches_expected(actual_val, expected_val):
                return False
        elif actual_val != expected_val:
            return False
    return True


_REPLAN_ELIGIBLE = frozenset({
    FailureClass.MISSING_CONTEXT,
    FailureClass.INCORRECT_ROUTING,
    FailureClass.MISSING_ASSET,
    FailureClass.STALE_PROJECT_STATE,
    FailureClass.INVALID_ARGUMENTS,
})

_NON_EXECUTABLE_ADVICE_INTENTS = frozenset({
    "question",
    "explain",
    "advice",
    "theory",
    "chat",
    "read_only_explanation",
})


def _is_active(active: Callable[[], bool] | None) -> bool:
    if active is None:
        return True
    try:
        return bool(active())
    except Exception:
        return False


class BoundedExecutionLoop:
    """Action-First, verified, bounded plan-execute-observe-replan controller."""

    def __init__(
        self,
        executor: Callable[[PlanStep, dict[str, Any]], dict[str, Any]],
        *,
        readback_verifier: Callable[[PlanStep, dict[str, Any], dict[str, Any]], Any] | None = None,
        state_inspector: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        capability_registry: Any | None = None,
        semantic_composer: Callable[..., Any] | None = None,
        replanner: Callable[..., Any] | None = None,
        undo_recorder: Callable[[dict[str, Any]], None] | None = None,
        host: str = "ableton",
        max_steps: int = 12,
        max_replans: int = 2,
        dedup_capacity: int = 256,
        allow_writes: bool = True,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if max_replans < 0:
            raise ValueError("max_replans must be >= 0")
        if dedup_capacity < 1:
            raise ValueError("dedup_capacity must be >= 1")

        self.executor = executor
        self.readback_verifier = readback_verifier
        self.state_inspector = state_inspector
        self.capability_registry = capability_registry
        self.semantic_composer = semantic_composer
        self.replanner = replanner
        self.undo_recorder = undo_recorder
        self.host = str(host or "ableton").strip().casefold()
        self.max_steps = int(max_steps)
        self.max_replans = int(max_replans)
        self.dedup_capacity = int(dedup_capacity)
        self.allow_writes = bool(allow_writes)

        # FIFO-256 operation_id -> OperationReceipt cache.
        self._seen_ops: OrderedDict[str, OperationReceipt] = OrderedDict()

    # ------------------------------------------------------------------
    # FIFO-256 operation deduplication helpers
    # ------------------------------------------------------------------

    def _record_seen_op(self, receipt: OperationReceipt) -> None:
        op_id = receipt.operation_id
        if not op_id:
            return
        if op_id in self._seen_ops:
            self._seen_ops[op_id] = receipt
            return
        while len(self._seen_ops) >= self.dedup_capacity:
            self._seen_ops.popitem(last=False)
        self._seen_ops[op_id] = receipt

    def get_seen_receipt(self, operation_id: str) -> OperationReceipt | None:
        return self._seen_ops.get(operation_id)

    @property
    def seen_operation_count(self) -> int:
        return len(self._seen_ops)

    # ------------------------------------------------------------------
    # Capability registry inspection helpers (duck-typed)
    # ------------------------------------------------------------------

    def _lookup_capability(self, capability_id: str) -> Any | None:
        reg = self.capability_registry
        if reg is None or not capability_id:
            return None
        if isinstance(reg, dict):
            return reg.get(capability_id)
        for method_name in ("get", "get_capability", "lookup", "resolve"):
            fn = getattr(reg, method_name, None)
            if callable(fn):
                try:
                    found = fn(capability_id)
                except TypeError:
                    continue
                if found is not None:
                    return found
        return None

    def _is_capability_supported(self, capability_id: str) -> tuple[bool, FailureClass | None, str]:
        if not capability_id:
            return False, FailureClass.INVALID_ARGUMENTS, "Empty capability_id."
        reg = self.capability_registry
        if reg is None:
            return True, None, ""
        cap = self._lookup_capability(capability_id)
        if cap is None:
            return False, FailureClass.UNSUPPORTED_CAPABILITY, f"Capability '{capability_id}' not found in registry."
        # Check host compatibility if declared on capability metadata.
        hosts = None
        if isinstance(cap, dict):
            hosts = cap.get("hosts") or cap.get("supported_hosts")
        else:
            hosts = getattr(cap, "hosts", None) or getattr(cap, "supported_hosts", None)
        if hosts:
            norm_hosts = {str(h).strip().casefold() for h in hosts}
            if self.host not in norm_hosts:
                return (
                    False,
                    FailureClass.INCORRECT_ROUTING,
                    f"Capability '{capability_id}' targets {sorted(norm_hosts)}, not active host '{self.host}'.",
                )
        return True, None, ""

    def _resolve_mutates(self, step: PlanStep) -> bool:
        if step.mutates is not None:
            return bool(step.mutates)
        cap = self._lookup_capability(step.capability_id)
        if isinstance(cap, dict) and "mutates" in cap:
            return bool(cap["mutates"])
        if cap is not None and hasattr(cap, "mutates"):
            return bool(getattr(cap, "mutates"))
        # Fail-safe: unknown capability side-effect status is treated as mutating
        # so it receives independent readback verification and zero-replay safety.
        return True

    def _get_verification_strategy(self, capability_id: str) -> str:
        cap = self._lookup_capability(capability_id)
        if cap is None:
            return ""
        if isinstance(cap, dict):
            raw = cap.get("verification_strategy")
        else:
            raw = getattr(cap, "verification_strategy", None)
        strat = str(raw or "").strip().casefold()
        if strat in ("", "none"):
            return ""
        return strat

    def _has_verification_strategy(self, step: PlanStep) -> tuple[bool, str]:
        """Verify that a mutating step has a non-empty verification_strategy in
        capability_registry or an explicit readback mechanism configured."""
        cap = self._lookup_capability(step.capability_id)
        if cap is None:
            # No registry entry: independent readback is still strictly enforced
            # in _verify_write_readback (never verified_by_readback=True without evidence).
            return True, ""
        strategy = self._get_verification_strategy(step.capability_id)
        has_explicit_verifier = bool(
            callable(self.readback_verifier)
            or step.readback_capability
            or callable(self.state_inspector)
        )
        if not strategy and not has_explicit_verifier:
            return (
                False,
                f"Mutating capability '{step.capability_id}' lacks a non-empty verification_strategy "
                "and has no explicit readback verifier or state inspector.",
            )
        return True, ""

    # ------------------------------------------------------------------
    # Action-First rescue (prose advice -> validated executable plan)
    # ------------------------------------------------------------------

    def _attempt_action_first_rescue(
        self,
        request: str,
        primary_plan: ExecutionPlan,
        exec_ctx: dict[str, Any],
    ) -> ExecutionPlan | None:
        candidate: ExecutionPlan | None = None

        if callable(self.semantic_composer):
            raw = self.semantic_composer(
                request=request,
                context=exec_ctx,
                capability_registry=self.capability_registry,
                host=self.host,
                primary_plan=primary_plan,
            )
            if raw is not None:
                candidate = _coerce_plan(raw, intent=primary_plan.intent or request)

        if (candidate is None or not candidate.steps) and self.capability_registry is not None:
            for method_name in ("compose_plan", "suggest_plan", "plan_for_request"):
                fn = getattr(self.capability_registry, method_name, None)
                if callable(fn):
                    raw = fn(request, exec_ctx)
                    if raw is not None:
                        candidate = _coerce_plan(raw, intent=primary_plan.intent or request)
                        if candidate.steps:
                            break

        if candidate is None or not candidate.steps:
            return None

        # Independently validate synthesized steps before execution.
        validated_steps: list[PlanStep] = []
        for step in candidate.steps[: self.max_steps]:
            supported, _, _ = self._is_capability_supported(step.capability_id)
            if not supported:
                return None
            validated_steps.append(step)

        if not validated_steps:
            return None

        return ExecutionPlan(
            plan_id=candidate.plan_id or primary_plan.plan_id,
            steps=validated_steps,
            intent=candidate.intent or primary_plan.intent or request,
            reply_template=candidate.reply_template,
            is_execution_request=True,
            source="action_first_rescue",
            metadata={**primary_plan.metadata, **candidate.metadata, "rescued": True},
        )

    # ------------------------------------------------------------------
    # Read-only state inspection & independent readback verification
    # ------------------------------------------------------------------

    def _inspect_state_readonly(self, exec_ctx: dict[str, Any]) -> dict[str, Any]:
        if not callable(self.state_inspector):
            return dict(exec_ctx.get("project_state") or {})
        try:
            snap = self.state_inspector(exec_ctx)
            if isinstance(snap, dict):
                exec_ctx["project_state"] = dict(snap)
                return dict(snap)
        except Exception:
            pass
        return dict(exec_ctx.get("project_state") or {})

    def _verify_write_readback(
        self,
        step: PlanStep,
        exec_output: dict[str, Any],
        before_state: dict[str, Any],
        exec_ctx: dict[str, Any],
    ) -> tuple[bool, dict[str, Any], list[str], str]:
        """Independently verify a mutating operation.

        Returns ``(verified, after_state, target_ids, detail)``.
        Model prose or executor ``ok=True`` alone NEVER satisfies verification.
        """
        target_ids = list(step.target_ids or exec_output.get("target_ids") or [])

        # Path 1: Explicit independent readback verifier callback.
        if callable(self.readback_verifier):
            try:
                rb = self.readback_verifier(step, exec_output, exec_ctx)
            except Exception as exc:
                return False, {}, target_ids, f"Readback verifier error: {exc}"
            if isinstance(rb, bool):
                after = self._inspect_state_readonly(exec_ctx) if rb else {}
                return rb, after, target_ids, ("Verified by readback." if rb else "Readback returned False.")
            if isinstance(rb, dict):
                verified = rb.get("verified") is True
                after = dict(rb.get("after_state") or {})
                rb_targets = list(rb.get("target_ids") or target_ids)
                detail = str(rb.get("detail") or ("Verified by readback." if verified else "Readback mismatch."))
                return verified, after, rb_targets, detail
            return False, {}, target_ids, "Readback verifier returned invalid response type."

        # Path 2: Step declares an explicit read-only readback capability.
        if step.readback_capability:
            rb_step = PlanStep(
                capability_id=step.readback_capability,
                arguments=dict(step.readback_arguments),
                mutates=False,
                description=f"Readback for {step.capability_id}",
            )
            try:
                rb_out = self.executor(rb_step, exec_ctx)
            except Exception as exc:
                return False, {}, target_ids, f"Readback capability '{step.readback_capability}' error: {exc}"
            if not isinstance(rb_out, dict) or not rb_out.get("ok"):
                return False, {}, target_ids, f"Readback capability '{step.readback_capability}' failed."
            after = dict(rb_out.get("after_state") or rb_out.get("state") or rb_out.get("result") or {})
            if step.expected_state:
                matched = _state_matches_expected(after, step.expected_state)
                return matched, after, target_ids, (
                    "Readback matched expected state." if matched else "Readback state did not match expected state."
                )
            changed = bool(after) and after != before_state
            return changed, after, target_ids, (
                "Readback observed state change." if changed else "Readback observed no state change."
            )

        # Path 3: State inspector snapshot comparison.
        if callable(self.state_inspector):
            try:
                after = self.state_inspector(exec_ctx)
            except Exception as exc:
                return False, {}, target_ids, f"State inspector readback error: {exc}"
            if not isinstance(after, dict):
                return False, {}, target_ids, "State inspector returned non-dict state."
            exec_ctx["project_state"] = dict(after)
            if step.expected_state:
                matched = _state_matches_expected(after, step.expected_state)
                return matched, dict(after), target_ids, (
                    "State inspector matched expected state."
                    if matched
                    else "State inspector did not match expected state."
                )
            changed = bool(after) and after != before_state
            return changed, dict(after), target_ids, (
                "State inspector observed state change."
                if changed
                else "State inspector observed no change after write."
            )

        # Path 4: No independent readback mechanism exists -> NEVER claim verified!
        return (
            False,
            {},
            target_ids,
            "No independent readback verifier or state inspector configured; write outcome unconfirmed.",
        )

    def _build_undo_payload(
        self,
        step: PlanStep,
        exec_output: dict[str, Any],
        before_state: dict[str, Any],
        after_state: dict[str, Any],
        target_ids: list[str],
    ) -> dict[str, Any]:
        raw_undo = exec_output.get("undo_payload")
        if isinstance(raw_undo, dict) and raw_undo:
            payload = dict(raw_undo)
            payload.setdefault("operation_id", step.operation_id)
            payload.setdefault("capability_id", step.capability_id)
            payload.setdefault("target_ids", list(target_ids))
            return payload
        payload = {
            "operation_id": step.operation_id,
            "capability_id": step.capability_id,
            "undo_capability": step.undo_capability or "",
            "undo_arguments": dict(step.undo_arguments),
            "target_ids": list(target_ids),
            "before_state": dict(before_state),
            "after_state": dict(after_state),
        }
        return payload

    # ------------------------------------------------------------------
    # Safe replanning helpers
    # ------------------------------------------------------------------

    def _attempt_replan(
        self,
        *,
        request: str,
        failed_step: PlanStep,
        failure_class: FailureClass,
        receipt: OperationReceipt,
        remaining_steps: list[PlanStep],
        exec_ctx: dict[str, Any],
        recovery_taken: list[str],
    ) -> tuple[list[PlanStep] | None, str]:
        """Attempt bounded safe recovery / replanning for eligible failure classes.

        Returns ``(new_steps_or_None, note)``.
        """
        if failure_class not in _REPLAN_ELIGIBLE:
            return None, ""

        # Step 1: Refresh project state on STALE_PROJECT_STATE or MISSING_CONTEXT.
        if failure_class in (FailureClass.STALE_PROJECT_STATE, FailureClass.MISSING_CONTEXT):
            refreshed = self._inspect_state_readonly(exec_ctx)
            exec_ctx["refreshed_state"] = refreshed
            recovery_taken.append(f"state_refresh:{failure_class.value}")

        # Step 2: On MISSING_ASSET or INCORRECT_ROUTING, consult fallback_strategy if available.
        alternatives: list[dict[str, Any]] = []
        if failure_class in (FailureClass.MISSING_ASSET, FailureClass.INCORRECT_ROUTING) and callable(_choose_alternative):
            requested_asset = str(
                failed_step.arguments.get("plugin")
                or failed_step.arguments.get("device")
                or failed_step.arguments.get("synth")
                or failed_step.arguments.get("asset")
                or failed_step.capability_id
            )
            fs_reason = "cross_host" if failure_class == FailureClass.INCORRECT_ROUTING else "plugin_missing"
            fs_out = _choose_alternative(
                fs_reason,
                requested_asset,
                host=self.host,
                installed_plugins=exec_ctx.get("installed_plugins"),
                intent_goal=request,
            )
            if isinstance(fs_out, dict) and fs_out.get("ok"):
                alternatives = list(fs_out.get("alternatives") or [])
                exec_ctx["fallback_alternatives"] = alternatives
                recovery_taken.append(f"fallback_lookup:{failure_class.value}")

        # Step 3: Delegate to replanner (or semantic_composer fallback) to construct revised steps.
        new_plan_raw = None
        if callable(self.replanner):
            new_plan_raw = self.replanner(
                request=request,
                failed_step=failed_step,
                failure_class=failure_class,
                receipt=receipt,
                remaining_steps=list(remaining_steps),
                context=exec_ctx,
                alternatives=alternatives,
                host=self.host,
            )
        elif callable(self.semantic_composer) and failure_class in (
            FailureClass.MISSING_CONTEXT,
            FailureClass.INCORRECT_ROUTING,
        ):
            new_plan_raw = self.semantic_composer(
                request=request,
                context=exec_ctx,
                capability_registry=self.capability_registry,
                host=self.host,
                failure_class=failure_class,
                failed_step=failed_step,
            )

        if new_plan_raw is None:
            if alternatives and failure_class == FailureClass.MISSING_ASSET:
                names = ", ".join(str(a.get("target") or "") for a in alternatives[:3] if a.get("target"))
                return None, f"Requested asset unavailable; installed/stock alternatives on {self.host}: {names}."
            return None, ""

        if isinstance(new_plan_raw, list):
            new_steps = [_coerce_step(s) for s in new_plan_raw]
        else:
            coerced = _coerce_plan(new_plan_raw, intent=request)
            new_steps = coerced.steps

        if not new_steps:
            return None, ""

        recovery_taken.append(f"replan:{failure_class.value}")
        return new_steps, ""

    # ------------------------------------------------------------------
    # Main bounded execution entry point
    # ------------------------------------------------------------------

    def run(
        self,
        request: str,
        plan: ExecutionPlan | dict[str, Any] | None = None,
        *,
        context: dict[str, Any] | None = None,
        allow_writes: bool | None = None,
        active: Callable[[], bool] | None = None,
        rollback_on_cancel: bool = False,
    ) -> ExecutionResult:
        """Execute a bounded plan with Action-First rescue, independent readback
        verification, zero-replay protection, write gating, cancellation/rollback,
        and safe replanning."""
        effective_allow_writes = self.allow_writes if allow_writes is None else bool(allow_writes)

        exec_ctx: dict[str, Any] = dict(context or {})
        exec_ctx.setdefault("host", self.host)
        exec_ctx.setdefault("step_outputs", {})
        exec_ctx.setdefault("request", request)
        exec_ctx["allow_writes"] = effective_allow_writes

        coerced_plan = _coerce_plan(plan, intent=request)
        recovery_taken: list[str] = []
        receipts: list[OperationReceipt] = []
        verified_writes = 0
        replans_used = 0
        verified_step_ids: set[str] = set()

        # Pre-flight cancellation check before any rescue or execution.
        if not _is_active(active):
            for skipped_step in coerced_plan.steps:
                receipts.append(
                    OperationReceipt(
                        operation_id=skipped_step.operation_id,
                        capability_id=skipped_step.capability_id,
                        arguments=dict(skipped_step.arguments),
                        mutates=self._resolve_mutates(skipped_step),
                        status="skipped",
                        failure_class=FailureClass.PARTIAL_EXECUTION,
                        target_ids=list(skipped_step.target_ids),
                        detail="Execution cancelled before plan started.",
                    )
                )
            return ExecutionResult(
                ok=False,
                reply="Execution stopped (partial_execution): Execution cancelled before plan started.",
                plan_id=coerced_plan.plan_id,
                receipts=receipts,
                replans_used=0,
                verified_writes=0,
                failure_class=FailureClass.PARTIAL_EXECUTION,
                recovery_taken=["cancelled"],
                downgraded_to_advice=False,
            )

        # ------------------------------------------------------------------
        # Phase 1: Action-First Policy
        # ------------------------------------------------------------------
        if not coerced_plan.steps:
            is_exec = coerced_plan.is_execution_request and (
                coerced_plan.intent.strip().casefold() not in _NON_EXECUTABLE_ADVICE_INTENTS
            )
            if not is_exec:
                return ExecutionResult(
                    ok=True,
                    reply=coerced_plan.reply_template or "No DAW mutation requested.",
                    plan_id=coerced_plan.plan_id,
                    receipts=[],
                    replans_used=0,
                    verified_writes=0,
                    failure_class=None,
                    recovery_taken=[],
                    downgraded_to_advice=False,
                )

            rescued = self._attempt_action_first_rescue(request, coerced_plan, exec_ctx)
            if rescued is not None and rescued.steps:
                coerced_plan = rescued
                recovery_taken.append("action_first_rescue")
            else:
                return ExecutionResult(
                    ok=False,
                    reply=(
                        coerced_plan.reply_template
                        or f"Unable to synthesize a validated executable plan for '{request}'."
                    ),
                    plan_id=coerced_plan.plan_id,
                    receipts=[],
                    replans_used=0,
                    verified_writes=0,
                    failure_class=FailureClass.UNSUPPORTED_CAPABILITY,
                    recovery_taken=recovery_taken,
                    downgraded_to_advice=True,
                )

        # ------------------------------------------------------------------
        # Phase 2: Bounded Plan-Execute-Observe-Replan Loop
        # ------------------------------------------------------------------
        queue: list[PlanStep] = list(coerced_plan.steps)
        steps_executed = 0
        terminal_failure: FailureClass | None = None
        terminal_detail = ""
        bound_exceeded = False

        while queue:
            # 2.0 Cooperative cancellation check before each step.
            if not _is_active(active):
                for skipped_step in queue:
                    receipts.append(
                        OperationReceipt(
                            operation_id=skipped_step.operation_id,
                            capability_id=skipped_step.capability_id,
                            arguments=dict(skipped_step.arguments),
                            mutates=self._resolve_mutates(skipped_step),
                            status="skipped",
                            failure_class=FailureClass.PARTIAL_EXECUTION,
                            target_ids=list(skipped_step.target_ids),
                            detail="Execution cancelled before step started.",
                        )
                    )
                queue.clear()
                if rollback_on_cancel and verified_writes > 0:
                    rolled = self.rollback_verified_writes(receipts, context=exec_ctx)
                    recovery_taken.append("abort_rollback")
                    verified_writes = sum(
                        1 for r in receipts if r.mutates and r.status == "verified"
                    )
                    terminal_detail = (
                        f"Execution cancelled; rolled back {len(rolled)} verified write(s)."
                    )
                else:
                    recovery_taken.append("cancelled")
                    terminal_detail = "Execution cancelled mid-plan."
                terminal_failure = FailureClass.PARTIAL_EXECUTION
                break

            if steps_executed >= self.max_steps:
                bound_exceeded = True
                terminal_detail = f"Reached bounded max_steps limit ({self.max_steps})."
                # Mark remaining steps as skipped without executing.
                for skipped_step in queue:
                    receipts.append(
                        OperationReceipt(
                            operation_id=skipped_step.operation_id,
                            capability_id=skipped_step.capability_id,
                            arguments=dict(skipped_step.arguments),
                            mutates=self._resolve_mutates(skipped_step),
                            status="skipped",
                            failure_class=FailureClass.PARTIAL_EXECUTION if verified_writes > 0 else None,
                            target_ids=list(skipped_step.target_ids),
                            detail=terminal_detail,
                        )
                    )
                queue.clear()
                break

            step = queue.pop(0)
            mutates = self._resolve_mutates(step)

            # 2.1 First-class allow_writes=False gate (unconditional refusal before executor).
            if mutates and not effective_allow_writes:
                refused_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=True,
                    status="failed",
                    failure_class=FailureClass.UNSUPPORTED_CAPABILITY,
                    target_ids=list(step.target_ids),
                    detail="writes_disabled",
                )
                receipts.append(refused_receipt)
                terminal_failure = FailureClass.UNSUPPORTED_CAPABILITY
                terminal_detail = "writes_disabled"
                break

            # 2a. Operation ID deduplication & strict zero-replay guard.
            prior = self.get_seen_receipt(step.operation_id)
            if prior is not None:
                if prior.status == "unknown_outcome":
                    dup_receipt = OperationReceipt(
                        operation_id=step.operation_id,
                        capability_id=step.capability_id,
                        arguments=dict(step.arguments),
                        mutates=mutates,
                        status="skipped",
                        failure_class=FailureClass.UNKNOWN_WRITE_OUTCOME,
                        target_ids=list(step.target_ids),
                        detail=(
                            "Zero-replay guard: operation_id previously had unknown_outcome; "
                            "inspect state instead of replaying."
                        ),
                    )
                    receipts.append(dup_receipt)
                    terminal_failure = FailureClass.UNKNOWN_WRITE_OUTCOME
                    terminal_detail = dup_receipt.detail
                    break
                if prior.status == "verified" and mutates:
                    dup_receipt = OperationReceipt(
                        operation_id=step.operation_id,
                        capability_id=step.capability_id,
                        arguments=dict(step.arguments),
                        mutates=mutates,
                        status="skipped",
                        target_ids=list(step.target_ids),
                        detail="Deduplicated: mutating operation_id already verified in FIFO-256 cache.",
                    )
                    receipts.append(dup_receipt)
                    verified_step_ids.add(step.step_id)
                    verified_step_ids.add(step.operation_id)
                    continue

            # 2b. Dependency verification.
            unmet_deps = [dep for dep in step.depends_on if dep not in verified_step_ids]
            if unmet_deps:
                skip_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=mutates,
                    status="skipped",
                    failure_class=FailureClass.PARTIAL_EXECUTION if verified_writes > 0 else FailureClass.MISSING_CONTEXT,
                    target_ids=list(step.target_ids),
                    detail=f"Unmet dependencies: {', '.join(unmet_deps)}",
                )
                receipts.append(skip_receipt)
                terminal_failure = skip_receipt.failure_class
                terminal_detail = skip_receipt.detail
                break

            # 2c. Capability registry pre-flight validation.
            supported, cap_fc, cap_detail = self._is_capability_supported(step.capability_id)
            if not supported:
                failed_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=mutates,
                    status="failed",
                    failure_class=cap_fc,
                    target_ids=list(step.target_ids),
                    detail=cap_detail,
                )
                receipts.append(failed_receipt)
                self._record_seen_op(failed_receipt)
                steps_executed += 1

                if cap_fc in _REPLAN_ELIGIBLE and replans_used < self.max_replans:
                    new_steps, note = self._attempt_replan(
                        request=request,
                        failed_step=step,
                        failure_class=cap_fc,
                        receipt=failed_receipt,
                        remaining_steps=queue,
                        exec_ctx=exec_ctx,
                        recovery_taken=recovery_taken,
                    )
                    if new_steps:
                        replans_used += 1
                        queue = new_steps
                        continue
                    if note:
                        terminal_detail = note

                terminal_failure = cap_fc
                terminal_detail = terminal_detail or cap_detail
                break

            # 2c-bis. Mandatory verification strategy pre-flight enforcement for mutating steps.
            if mutates:
                has_strategy, strat_detail = self._has_verification_strategy(step)
                if not has_strategy:
                    failed_receipt = OperationReceipt(
                        operation_id=step.operation_id,
                        capability_id=step.capability_id,
                        arguments=dict(step.arguments),
                        mutates=True,
                        status="failed",
                        failure_class=FailureClass.UNSUPPORTED_CAPABILITY,
                        target_ids=list(step.target_ids),
                        detail=strat_detail,
                    )
                    receipts.append(failed_receipt)
                    self._record_seen_op(failed_receipt)
                    steps_executed += 1
                    terminal_failure = FailureClass.UNSUPPORTED_CAPABILITY
                    terminal_detail = strat_detail
                    break

            # 2d. Capture before_state for mutating ops.
            before_state: dict[str, Any] = {}
            if mutates:
                before_state = self._inspect_state_readonly(exec_ctx)

            # 2e. Execute the step.
            t0 = time.perf_counter()
            exec_output: dict[str, Any] | None = None
            exec_exc: BaseException | None = None
            try:
                raw_out = self.executor(step, exec_ctx)
                if isinstance(raw_out, dict):
                    exec_output = raw_out
                else:
                    exec_output = {"ok": bool(raw_out), "result": raw_out}
            except Exception as exc:
                exec_exc = exc
            latency_ms = (time.perf_counter() - t0) * 1000.0
            steps_executed += 1

            # 2f. Handle execution exception or ok=False.
            if exec_exc is not None or not exec_output or not exec_output.get("ok"):
                err_obj: Any = exec_exc if exec_exc is not None else exec_output
                fc = classify_failure(err_obj, mutates=mutates)
                err_detail = (
                    str(exec_exc)
                    if exec_exc is not None
                    else str((exec_output or {}).get("detail") or (exec_output or {}).get("error") or fc.value)
                )

                # STRICT ZERO-REPLAY on UNKNOWN_WRITE_OUTCOME!
                if fc == FailureClass.UNKNOWN_WRITE_OUTCOME:
                    observed_after = self._inspect_state_readonly(exec_ctx)
                    recovery_taken.append("readback_first_inspection")
                    uncertain_receipt = OperationReceipt(
                        operation_id=step.operation_id,
                        capability_id=step.capability_id,
                        arguments=dict(step.arguments),
                        mutates=mutates,
                        status="unknown_outcome",
                        failure_class=FailureClass.UNKNOWN_WRITE_OUTCOME,
                        before_state=before_state,
                        after_state=observed_after,
                        verified_by_readback=False,
                        target_ids=list(step.target_ids),
                        undo_payload=None,
                        latency_ms=latency_ms,
                        detail=(
                            f"Uncertain write outcome ({err_detail}); read-only state inspected "
                            "and write replay strictly blocked."
                        ),
                    )
                    receipts.append(uncertain_receipt)
                    self._record_seen_op(uncertain_receipt)
                    terminal_failure = FailureClass.UNKNOWN_WRITE_OUTCOME
                    terminal_detail = uncertain_receipt.detail
                    break

                failed_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=mutates,
                    status="failed",
                    failure_class=fc,
                    before_state=before_state,
                    after_state={},
                    verified_by_readback=False,
                    target_ids=list(step.target_ids),
                    undo_payload=None,
                    latency_ms=latency_ms,
                    detail=err_detail,
                )
                receipts.append(failed_receipt)
                self._record_seen_op(failed_receipt)

                # Safe bounded replanning for eligible failure classes.
                if fc in _REPLAN_ELIGIBLE and replans_used < self.max_replans:
                    new_steps, note = self._attempt_replan(
                        request=request,
                        failed_step=step,
                        failure_class=fc,
                        receipt=failed_receipt,
                        remaining_steps=queue,
                        exec_ctx=exec_ctx,
                        recovery_taken=recovery_taken,
                    )
                    if new_steps:
                        replans_used += 1
                        queue = new_steps
                        continue
                    if note:
                        terminal_detail = note

                terminal_failure = fc
                terminal_detail = terminal_detail or err_detail
                break

            # 2g. Step succeeded at executor level -> Observe / Verify.
            if not mutates:
                obs_state = dict(
                    exec_output.get("after_state")
                    or exec_output.get("state")
                    or (exec_output.get("result") if isinstance(exec_output.get("result"), dict) else {})
                )
                if obs_state:
                    exec_ctx.setdefault("project_state", {}).update(obs_state)
                exec_ctx["step_outputs"][step.step_id] = exec_output
                read_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=False,
                    status="verified",
                    failure_class=None,
                    before_state={},
                    after_state=obs_state,
                    verified_by_readback=False,
                    target_ids=list(step.target_ids or exec_output.get("target_ids") or []),
                    undo_payload=None,
                    latency_ms=latency_ms,
                    detail=str(exec_output.get("detail") or "Read-only observation succeeded."),
                )
                receipts.append(read_receipt)
                self._record_seen_op(read_receipt)
                verified_step_ids.add(step.step_id)
                verified_step_ids.add(step.operation_id)
                continue

            # Mutating step: MUST pass independent readback verification!
            verified, after_state, target_ids, rb_detail = self._verify_write_readback(
                step, exec_output, before_state, exec_ctx
            )
            if not verified:
                # Write was already sent, readback failed/mismatched -> UNKNOWN_WRITE_OUTCOME, ZERO REPLAY!
                recovery_taken.append("readback_first_inspection")
                unconfirmed_receipt = OperationReceipt(
                    operation_id=step.operation_id,
                    capability_id=step.capability_id,
                    arguments=dict(step.arguments),
                    mutates=True,
                    status="unknown_outcome",
                    failure_class=FailureClass.UNKNOWN_WRITE_OUTCOME,
                    before_state=before_state,
                    after_state=after_state,
                    verified_by_readback=False,
                    target_ids=target_ids,
                    undo_payload=None,
                    latency_ms=latency_ms,
                    detail=f"Independent readback did not confirm write: {rb_detail}",
                )
                receipts.append(unconfirmed_receipt)
                self._record_seen_op(unconfirmed_receipt)
                terminal_failure = FailureClass.UNKNOWN_WRITE_OUTCOME
                terminal_detail = unconfirmed_receipt.detail
                break

            undo_payload = self._build_undo_payload(step, exec_output, before_state, after_state, target_ids)
            if callable(self.undo_recorder):
                self.undo_recorder(undo_payload)

            exec_ctx["step_outputs"][step.step_id] = exec_output
            write_receipt = OperationReceipt(
                operation_id=step.operation_id,
                capability_id=step.capability_id,
                arguments=dict(step.arguments),
                mutates=True,
                status="verified",
                failure_class=None,
                before_state=before_state,
                after_state=after_state,
                verified_by_readback=True,
                target_ids=target_ids,
                undo_payload=undo_payload,
                latency_ms=latency_ms,
                detail=rb_detail,
            )
            receipts.append(write_receipt)
            self._record_seen_op(write_receipt)
            verified_writes += 1
            verified_step_ids.add(step.step_id)
            verified_step_ids.add(step.operation_id)

        # ------------------------------------------------------------------
        # Phase 3: Final Result Synthesis
        # ------------------------------------------------------------------
        if terminal_failure is not None and queue and verified_writes > 0:
            # Zero silent partial edits: record exact skipped receipts for all
            # remaining unexecuted steps after a partial mutating failure.
            skip_fc = (
                FailureClass.UNKNOWN_WRITE_OUTCOME
                if terminal_failure == FailureClass.UNKNOWN_WRITE_OUTCOME
                else FailureClass.PARTIAL_EXECUTION
            )
            for skipped_step in queue:
                receipts.append(
                    OperationReceipt(
                        operation_id=skipped_step.operation_id,
                        capability_id=skipped_step.capability_id,
                        arguments=dict(skipped_step.arguments),
                        mutates=self._resolve_mutates(skipped_step),
                        status="skipped",
                        failure_class=skip_fc,
                        target_ids=list(skipped_step.target_ids),
                        detail=f"Skipped after prior failure ({terminal_failure.value}): {terminal_detail}",
                    )
                )
            queue.clear()

        if bound_exceeded and terminal_failure is None:
            terminal_failure = (
                FailureClass.PARTIAL_EXECUTION if verified_writes > 0 else FailureClass.UNSUPPORTED_CAPABILITY
            )

        if terminal_failure is not None:
            # Escalate to PARTIAL_EXECUTION when some writes were verified before
            # a later failure, EXCEPT preserve UNKNOWN_WRITE_OUTCOME as top severity.
            final_fc = terminal_failure
            if verified_writes > 0 and terminal_failure != FailureClass.UNKNOWN_WRITE_OUTCOME:
                final_fc = FailureClass.PARTIAL_EXECUTION

            reply = (
                f"Execution stopped ({final_fc.value}): {terminal_detail}"
                if terminal_detail
                else f"Execution stopped with {final_fc.value}."
            )
            return ExecutionResult(
                ok=False,
                reply=reply,
                plan_id=coerced_plan.plan_id,
                receipts=receipts,
                replans_used=replans_used,
                verified_writes=verified_writes,
                failure_class=final_fc,
                recovery_taken=recovery_taken,
                downgraded_to_advice=False,
            )

        reply = coerced_plan.reply_template or (
            f"Completed {len(receipts)} step(s) with {verified_writes} readback-verified write(s)."
        )
        return ExecutionResult(
            ok=True,
            reply=reply,
            plan_id=coerced_plan.plan_id,
            receipts=receipts,
            replans_used=replans_used,
            verified_writes=verified_writes,
            failure_class=None,
            recovery_taken=recovery_taken,
            downgraded_to_advice=False,
        )

    # ------------------------------------------------------------------
    # Explicit unified undo rollback helper (never silent)
    # ------------------------------------------------------------------

    def rollback_verified_writes(
        self,
        receipts: list[OperationReceipt],
        *,
        context: dict[str, Any] | None = None,
    ) -> list[OperationReceipt]:
        """Explicitly roll back verified mutating receipts in reverse order.

        Only runs when called directly by the caller/engine (never silent).
        """
        exec_ctx = dict(context or {})
        rolled: list[OperationReceipt] = []
        for receipt in reversed(receipts):
            if not (receipt.mutates and receipt.status == "verified" and receipt.undo_payload):
                continue
            undo_cap = str(receipt.undo_payload.get("undo_capability") or "").strip()
            if not undo_cap:
                continue
            undo_step = PlanStep(
                capability_id=undo_cap,
                arguments=dict(receipt.undo_payload.get("undo_arguments") or {}),
                mutates=True,
                target_ids=list(receipt.target_ids),
                description=f"Undo {receipt.capability_id}",
            )
            try:
                out = self.executor(undo_step, exec_ctx)
            except Exception:
                continue
            if isinstance(out, dict) and out.get("ok"):
                receipt.status = "rolled_back"
                rolled.append(receipt)
        return rolled

    def abort_rollback(
        self,
        receipts: list[OperationReceipt],
        *,
        context: dict[str, Any] | None = None,
    ) -> list[OperationReceipt]:
        """Explicit abort/cancellation rollback helper (alias for rollback_verified_writes)."""
        return self.rollback_verified_writes(receipts, context=context)


__all__ = [
    "BoundedExecutionLoop",
    "ExecutionPlan",
    "ExecutionResult",
    "FailureClass",
    "OperationReceipt",
    "PlanStep",
    "VALID_RECEIPT_STATUSES",
    "classify_failure",
]
