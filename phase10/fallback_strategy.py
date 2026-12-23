"""Deterministic, safety-bounded alternative execution strategies for Fadera Studio.

Stdlib-only helper module (optionally delegates intent/substitute lookup to
``plugin_intelligence`` when present on ``sys.path``).

Hard safety guarantees:
- NEVER proposes silent write replay on uncertain/partial/timeout-after-write outcomes.
- NEVER proposes blind pixel clicks (``allow_blind_click`` is always ``False``).
- NEVER proposes UIA visual slider control unless BOTH ``uia_enabled=True`` AND
  ``uia_verified=True`` are explicitly asserted by the caller.
- NEVER leaks host-native devices across DAW hosts (Ableton <-> FL Studio).
- NEVER infers ``control_verified=True`` from documentation metadata.
- Deterministic, side-effect free, zero network/UI/filesystem I/O.
"""
from __future__ import annotations

import re
from typing import Any

_SUPPORTED_HOSTS = ("ableton", "fl")

_WIN_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
_USER_PATH_RE = re.compile(r"(?i)(?:[A-Za-z]:[\\/]Users[\\/]|/Users/|/home/)[^\s,;'\"]+")

_UNCERTAIN_WRITE_REASONS = frozenset({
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
_UNCERTAIN_WRITE_TOKENS = (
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
_NO_API_REASONS = frozenset({
    "no_api_control",
    "api_unavailable",
    "missing_api_control",
    "parameter_unexposed",
    "unexposed_parameter",
    "ui_only",
    "uia_fallback",
    "no_control_api",
})
_UNAVAILABLE_REASONS = frozenset({
    "plugin_unavailable",
    "plugin_missing",
    "not_installed",
    "unavailable",
    "missing",
    "load_failed",
    "device_unavailable",
    "tool_unavailable",
    "capability_missing",
    "not_supported",
})
_EDITION_GATED_REASONS = frozenset({
    "edition_gated",
    "license_required",
    "demo_plugin",
    "suite_only",
    "not_in_edition",
    "feature_unavailable",
    "unsupported_by_edition",
})
_CROSS_HOST_REASONS = frozenset({
    "cross_host",
    "wrong_host",
    "host_mismatch",
})

_ABLETON_ONLY_STOCK = frozenset({
    "eq eight", "channel eq", "glue compressor", "drum buss", "auto filter",
    "auto pan", "wavetable", "operator", "simpler", "sampler", "drift", "roar",
    "hybrid reverb", "multiband dynamics", "utility", "spectral time",
    "beat repeat", "chorus ensemble", "ds kick", "pedal", "redux",
    "vinyl distortion", "spectrum", "tuner", "echo", "compressor", "gate",
    "limiter", "saturator", "overdrive", "reverb", "delay", "filter delay",
})
_FL_ONLY_STOCK = frozenset({
    "fruity parametric eq 2", "fruity limiter", "maximus", "gross beat",
    "soundgoodizer", "sytrus", "harmor", "flex", "patcher", "pitcher",
    "newtone", "fruity reeverb 2", "fruity delay 3", "fruity delay bank",
    "fruity compressor", "wave candy", "destructor", "fruity love philter",
    "fruity waveshaper", "fruity fast dist", "fruity blood overdrive",
    "fruity balance", "fruity peak controller", "fruity filter",
    "fruity convolver", "stereo shaper", "stereo enhancer",
    "transient processor", "sawer", "transistor bass", "bassdrum",
    "fruity kick", "directwave", "effector",
})

# Compact stdlib-only substitute fallback table used only if plugin_intelligence
# is not importable in the caller's environment.
_BUILTIN_SUBSTITUTES: dict[str, dict[str, Any]] = {
    "soothe2": {
        "third_party": ("Pro-Q 4", "Pro-MB", "Pro-DS"),
        "ableton": ("EQ Eight", "Multiband Dynamics"),
        "fl": ("Fruity Parametric EQ 2", "Maximus"),
        "note": "Use dynamic/spectral EQ or narrow cuts for intermittent resonances.",
    },
    "omnisphere": {
        "third_party": ("Serum 2", "Twin 3", "Splice INSTRUMENT"),
        "ableton": ("Sampler", "Simpler"),
        "fl": ("FLEX", "DirectWave"),
        "note": "Layer sampled or wavetable sources on the active host.",
    },
    "waves cla 76": {
        "third_party": ("Pro-C 2", "Pro-C 3"),
        "ableton": ("Compressor", "Glue Compressor"),
        "fl": ("Fruity Compressor", "Maximus"),
        "note": "Use fast attack/release compression for FET-style peak control.",
    },
    "cla 76": {
        "third_party": ("Pro-C 2", "Pro-C 3"),
        "ableton": ("Compressor", "Glue Compressor"),
        "fl": ("Fruity Compressor", "Maximus"),
        "note": "Use fast attack/release compression for FET-style peak control.",
    },
    "decapitator": {
        "third_party": ("Saturn 2", "Saturn", "Serum 2 FX"),
        "ableton": ("Saturator", "Roar", "Overdrive"),
        "fl": ("Destructor", "Fruity Waveshaper", "Fruity Fast Dist"),
        "note": "Add loudness-matched harmonics while keeping sub clean.",
    },
    "lfotool": {
        "third_party": ("Kickstart 2", "ShaperBox 3"),
        "ableton": ("Auto Pan", "Compressor"),
        "fl": ("Gross Beat", "Fruity Balance"),
        "note": "Use curve ducking aligned to the groove.",
    },
    "echoboy": {
        "third_party": ("Timeless 3", "Serum 2 FX"),
        "ableton": ("Echo", "Delay"),
        "fl": ("Fruity Delay 3", "Fruity Delay Bank"),
        "note": "Use filtered tempo-synced repeats.",
    },
    "valhallaroom": {
        "third_party": ("Pro-R 2", "ValhallaVintageVerb"),
        "ableton": ("Hybrid Reverb", "Reverb"),
        "fl": ("Fruity Reeverb 2", "Fruity Convolver"),
        "note": "Shape room/plate decay and damping.",
    },
    "auto tune": {
        "third_party": (),
        "ableton": (),
        "fl": ("Pitcher", "Newtone"),
        "note": "No built-in Ableton pitch-correction plugin in default bundle; FL has Pitcher/Newtone.",
    },
    "fabfilter pro q 3": {
        "third_party": ("Pro-Q 4",),
        "ableton": ("EQ Eight", "Channel EQ"),
        "fl": ("Fruity Parametric EQ 2",),
        "note": "Use Pro-Q 4 or host-native parametric EQ.",
    },
    "pro q 3": {
        "third_party": ("Pro-Q 4",),
        "ableton": ("EQ Eight", "Channel EQ"),
        "fl": ("Fruity Parametric EQ 2",),
        "note": "Use Pro-Q 4 or host-native parametric EQ.",
    },
    "pro q 4": {
        "third_party": ("Pro-MB", "Pro-DS"),
        "ableton": ("EQ Eight", "Channel EQ"),
        "fl": ("Fruity Parametric EQ 2",),
        "note": "Use host-native parametric EQ or installed dynamic EQ substitute.",
    },
    "eq eight": {
        "third_party": ("Pro-Q 4",),
        "ableton": ("Channel EQ", "Auto Filter"),
        "fl": (),
        "note": "Use Channel EQ or an installed 3rd-party parametric EQ on Ableton.",
    },
    "wavetable": {
        "third_party": ("Serum 2", "Twin 3"),
        "ableton": ("Drift", "Analog"),
        "fl": (),
        "note": "Use Drift/Analog or an installed synth plugin on Ableton.",
    },
    "fruity parametric eq 2": {
        "third_party": ("Pro-Q 4",),
        "ableton": (),
        "fl": ("Maximus", "Fruity Filter"),
        "note": "Use installed EQ plugin or FL stock tonal shaping.",
    },
    "gross beat": {
        "third_party": ("ShaperBox 3", "Kickstart 2"),
        "ableton": (),
        "fl": ("Fruity Balance", "Fruity Love Philter"),
        "note": "Use ShaperBox 3/Kickstart 2 or FL volume automation.",
    },
    "pitcher": {
        "third_party": (),
        "ableton": (),
        "fl": ("Newtone",),
        "note": "Use Newtone for offline pitch correction in FL Studio.",
    },
    "newtone": {
        "third_party": (),
        "ableton": (),
        "fl": ("Pitcher",),
        "note": "Use Pitcher for live pitch correction in FL Studio.",
    },
}

# Cross-host stock device equivalent hints (NEVER suggests the other host's device).
_CROSS_HOST_EQUIVALENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "fruity parametric eq 2": ("fl", ("EQ Eight", "Channel EQ")),
    "fruity limiter": ("fl", ("Limiter", "Glue Compressor")),
    "maximus": ("fl", ("Multiband Dynamics",)),
    "gross beat": ("fl", ("Auto Pan", "Beat Repeat")),
    "fruity reeverb 2": ("fl", ("Hybrid Reverb", "Reverb")),
    "fruity delay 3": ("fl", ("Echo", "Delay")),
    "fruity compressor": ("fl", ("Compressor", "Glue Compressor")),
    "sytrus": ("fl", ("Wavetable", "Operator")),
    "harmor": ("fl", ("Wavetable", "Operator")),
    "flex": ("fl", ("Sampler", "Simpler")),
    "destructor": ("fl", ("Roar", "Saturator")),
    "fruity waveshaper": ("fl", ("Saturator", "Overdrive")),
    "fruity love philter": ("fl", ("Auto Filter",)),
    "transient processor": ("fl", ("Drum Buss", "Compressor")),
    "stereo shaper": ("fl", ("Utility",)),
    "eq eight": ("ableton", ("Fruity Parametric EQ 2",)),
    "channel eq": ("ableton", ("Fruity Parametric EQ 2",)),
    "glue compressor": ("ableton", ("Maximus", "Fruity Compressor")),
    "drum buss": ("ableton", ("Maximus", "Transient Processor")),
    "auto filter": ("ableton", ("Fruity Filter", "Fruity Love Philter")),
    "auto pan": ("ableton", ("Gross Beat", "Fruity Balance")),
    "wavetable": ("ableton", ("Sytrus", "Harmor", "FLEX")),
    "operator": ("ableton", ("Sytrus",)),
    "simpler": ("ableton", ("FLEX", "DirectWave")),
    "sampler": ("ableton", ("DirectWave", "FLEX")),
    "roar": ("ableton", ("Destructor", "Fruity Waveshaper")),
    "hybrid reverb": ("ableton", ("Fruity Reeverb 2", "Fruity Convolver")),
    "multiband dynamics": ("ableton", ("Maximus",)),
    "utility": ("ableton", ("Stereo Shaper", "Fruity Balance")),
    "beat repeat": ("ableton", ("Gross Beat",)),
    "echo": ("ableton", ("Fruity Delay 3", "Fruity Delay Bank")),
    "spectral time": ("ableton", ("Destructor", "Effector")),
}


def _sanitize_text(value: Any, *, max_len: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split())
    if not cleaned:
        return ""
    if _USER_PATH_RE.search(cleaned) or _WIN_DRIVE_RE.search(cleaned):
        return ""
    if cleaned.startswith("/") and "/" in cleaned[1:]:
        return ""
    return cleaned[:max_len]


def _norm_key(text: Any) -> str:
    s = str(text or "").casefold()
    for dash in ("\u2010", "\u2011", "\u2013", "\u2014", "_", "-"):
        s = s.replace(dash, " ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _normalize_installed(installed_plugins: Any) -> list[dict[str, Any]]:
    if not installed_plugins:
        return []
    out: list[dict[str, Any]] = []
    for item in installed_plugins:
        if isinstance(item, str):
            name = _sanitize_text(item)
            if name:
                out.append({"name": name, "control_verified": False})
        elif isinstance(item, dict):
            name = _sanitize_text(item.get("name") or "")
            if name:
                rec = dict(item)
                rec["name"] = name
                rec["control_verified"] = item.get("control_verified") is True
                out.append(rec)
    return out


def _is_other_host_stock(norm_name: str, host: str) -> bool:
    if not norm_name:
        return False
    base = norm_name.split("(")[0].strip()
    if host == "ableton":
        return base in _FL_ONLY_STOCK
    if host == "fl":
        return base in _ABLETON_ONLY_STOCK
    return False


def _filter_host_safe_stock(items: list[str], host: str, requested_key: str) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for raw in items:
        label = _sanitize_text(raw, max_len=120)
        if not label:
            continue
        k = _norm_key(label)
        base = _norm_key(label.split("(")[0])
        if not k or k in seen:
            continue
        if requested_key and (k == requested_key or base == requested_key):
            continue
        if _is_other_host_stock(base, host):
            continue
        # Never leak text naming the other host's stock suite inside a fallback note.
        if host == "ableton" and re.search(r"\b(?:fl studio|on fl|fruity|pitcher|newtone)\b", label, re.I):
            continue
        if host == "fl" and re.search(r"\b(?:ableton|live browser|external meter recommended)\b", label, re.I):
            continue
        seen.add(k)
        clean.append(label)
    return clean


def _is_uncertain_write(norm_reason: str) -> bool:
    if norm_reason in _UNCERTAIN_WRITE_REASONS:
        return True
    slug = norm_reason.replace(" ", "_")
    return any(tok in slug for tok in _UNCERTAIN_WRITE_TOKENS)


def _lookup_plugin_intelligence(
    requested: str,
    installed: list[dict[str, Any]],
    host: str,
    goal: str | None,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Return (installed_3p_substitutes, host_stock_names, guidance)."""
    query = _sanitize_text(goal or requested, max_len=240) or requested
    req_key = _norm_key(requested)

    try:
        import plugin_intelligence as pi  # type: ignore

        result = pi.translate_intent(query, installed, host=host)
        third_party: list[dict[str, Any]] = []
        for cand in result.get("installed_candidates") or ():
            cname = _sanitize_text(cand.get("name") or "")
            ck = _norm_key(cname)
            if not cname or not ck or ck == req_key or _is_other_host_stock(ck, host):
                continue
            third_party.append({
                "name": cname,
                "vendor": _sanitize_text(cand.get("vendor") or ""),
                "format": _sanitize_text(cand.get("format") or "", max_len=16),
                "docs_available": bool(cand.get("docs_available", False)),
                "control_verified": cand.get("control_verified") is True,
            })
        stock_raw = list(result.get("stock_substitutes") or ())
        stock = _filter_host_safe_stock(stock_raw, host, req_key)
        guidance = _sanitize_text(result.get("guidance") or "", max_len=240)
        intent_id = str(result.get("intent_id") or "").strip().casefold()
        unmatched = (
            intent_id == "general_unmatched"
            or guidance.casefold().startswith("no specific intent keyword matched")
        )
        if not unmatched and (third_party or stock):
            return third_party, stock, guidance
    except ImportError:
        pass

    # Standalone stdlib fallback when plugin_intelligence is not on sys.path.
    entry = _BUILTIN_SUBSTITUTES.get(req_key)
    if entry is None:
        return [], [], ""
    installed_by_key = {_norm_key(item["name"]): item for item in installed}
    third_party = []
    for target_name in entry.get("third_party", ()):
        tk = _norm_key(target_name)
        if not tk or tk == req_key:
            continue
        match = installed_by_key.get(tk)
        if match is not None:
            third_party.append({
                "name": match["name"],
                "vendor": _sanitize_text(match.get("vendor") or ""),
                "format": _sanitize_text(match.get("format") or "", max_len=16),
                "docs_available": bool(match.get("docs_available", False)),
                "control_verified": match.get("control_verified") is True,
            })
    stock = _filter_host_safe_stock(list(entry.get(host, ())), host, req_key)
    return third_party, stock, _sanitize_text(entry.get("note", ""), max_len=240)


def _base_response(
    *,
    ok: bool,
    strategy: str,
    action: str,
    host: str,
    failure_reason: str,
    requested: str,
    reason: str,
    alternatives: list[dict[str, Any]] | None = None,
    never_replay: bool = False,
    allow_uia: bool = False,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "strategy": strategy,
        "action": action,
        "never_replay": never_replay,
        "allow_retry": False,
        "allow_uia": allow_uia,
        "allow_blind_click": False,
        "cross_host_allowed": False,
        "host": host,
        "failure_reason": failure_reason,
        "requested": requested,
        "alternatives": list(alternatives or ()),
        "reason": reason,
    }


def choose_alternative(
    failure_reason: str,
    requested_plugin_or_tool: str,
    *,
    host: str = "ableton",
    installed_plugins: list[dict[str, Any]] | tuple[dict[str, Any], ...] | list[str] | None = None,
    uia_enabled: bool = False,
    uia_verified: bool = False,
    intent_goal: str | None = None,
) -> dict[str, Any]:
    """Deterministically propose a safe alternative execution strategy.

    Never proposes silent write replay on uncertain writes, never proposes
    blind pixel clicks, never uses UIA unless explicitly enabled AND verified,
    and never leaks host-specific devices across DAWs (``ableton`` <-> ``fl``).
    """
    norm_host = str(host or "").strip().casefold()
    norm_reason = re.sub(r"[\s\-]+", "_", str(failure_reason or "").strip().casefold())
    clean_requested = _sanitize_text(str(requested_plugin_or_tool or ""), max_len=120)
    req_key = _norm_key(clean_requested)

    # 1. Hard gate: unsupported host.
    if norm_host not in _SUPPORTED_HOSTS:
        return _base_response(
            ok=False,
            strategy="refuse_unsupported_host",
            action="refuse",
            host=norm_host,
            failure_reason=norm_reason,
            requested=clean_requested,
            reason="Unsupported DAW host; only 'ableton' and 'fl' are allowed.",
        )

    # 2. Hard gate: uncertain/partial write outcomes must NEVER replay silently.
    if _is_uncertain_write(norm_reason):
        return _base_response(
            ok=False,
            strategy="never_replay",
            action="refuse_and_verify_readback",
            host=norm_host,
            failure_reason=norm_reason,
            requested=clean_requested,
            never_replay=True,
            allow_uia=False,
            reason=(
                "Write outcome is uncertain; silent replay is strictly blocked. "
                "Perform a read-only state check before issuing a new command."
            ),
        )

    installed = _normalize_installed(installed_plugins)
    other_host_req = _is_other_host_stock(req_key, norm_host)
    cross_host_req = other_host_req or norm_reason in _CROSS_HOST_REASONS

    # 3. Cross-host request: never leak the foreign host's stock tool.
    if cross_host_req:
        equiv = _CROSS_HOST_EQUIVALENTS.get(req_key)
        stock_equiv: list[str] = []
        if equiv is not None and equiv[0] != norm_host:
            stock_equiv = _filter_host_safe_stock(list(equiv[1]), norm_host, req_key)
        third_party, pi_stock, guidance = _lookup_plugin_intelligence(
            clean_requested, installed, norm_host, intent_goal
        )
        merged_stock = _filter_host_safe_stock(stock_equiv + pi_stock, norm_host, req_key)
        alternatives: list[dict[str, Any]] = []
        for cand in third_party:
            alternatives.append({
                "kind": "plugin_intelligence_substitute",
                "target": cand["name"],
                "host": norm_host,
                "docs_available": cand["docs_available"],
                "control_verified": cand["control_verified"],
                "requires_readback": True,
                "allow_blind_click": False,
            })
        for stock_name in merged_stock:
            alternatives.append({
                "kind": "stock_fallback",
                "target": stock_name,
                "host": norm_host,
                "docs_available": True,
                "control_verified": False,
                "requires_readback": True,
                "allow_blind_click": False,
            })
        if alternatives:
            primary = alternatives[0]["kind"]
            return _base_response(
                ok=True,
                strategy=primary,
                action="propose_same_host_equivalent",
                host=norm_host,
                failure_reason=norm_reason,
                requested=clean_requested,
                alternatives=alternatives,
                reason=(
                    guidance
                    or f"'{clean_requested}' belongs to another DAW host; proposing same-host {norm_host} alternatives only."
                ),
            )
        return _base_response(
            ok=False,
            strategy="refuse_cross_host_leak",
            action="refuse",
            host=norm_host,
            failure_reason=norm_reason,
            requested=clean_requested,
            reason=f"Cross-host request refused for '{clean_requested}' on host '{norm_host}'.",
        )

    # Gather same-host plugin_intelligence substitutes and stock fallbacks.
    third_party, stock_fallbacks, guidance = _lookup_plugin_intelligence(
        clean_requested, installed, norm_host, intent_goal
    )
    # Apply edition-gated safety: never echo back the gated tool itself.
    if norm_reason in _EDITION_GATED_REASONS and req_key:
        third_party = [c for c in third_party if _norm_key(c["name"]) != req_key]
        stock_fallbacks = _filter_host_safe_stock(stock_fallbacks, norm_host, req_key)

    alternatives = []
    # 4. Missing API control: verified UIA slider allowed ONLY when explicitly enabled AND verified.
    uia_allowed = bool(uia_enabled is True and uia_verified is True)
    if norm_reason in _NO_API_REASONS:
        if uia_allowed:
            alternatives.append({
                "kind": "uia_accessible_control",
                "target": clean_requested,
                "host": norm_host,
                "control_verified": True,
                "requires_readback": True,
                "allow_blind_click": False,
            })
        for cand in third_party:
            alternatives.append({
                "kind": "plugin_intelligence_substitute",
                "target": cand["name"],
                "host": norm_host,
                "docs_available": cand["docs_available"],
                "control_verified": cand["control_verified"],
                "requires_readback": True,
                "allow_blind_click": False,
            })
        for stock_name in stock_fallbacks:
            alternatives.append({
                "kind": "stock_fallback",
                "target": stock_name,
                "host": norm_host,
                "docs_available": True,
                "control_verified": False,
                "requires_readback": True,
                "allow_blind_click": False,
            })
        if alternatives:
            return _base_response(
                ok=True,
                strategy=alternatives[0]["kind"],
                action="propose_alternative",
                host=norm_host,
                failure_reason=norm_reason,
                requested=clean_requested,
                allow_uia=uia_allowed,
                alternatives=alternatives,
                reason=(
                    "Using verified accessible UIA control (no blind pixel clicks)."
                    if alternatives[0]["kind"] == "uia_accessible_control"
                    else (
                        guidance
                        or "API control unavailable and UIA is not enabled+verified; proposing same-host substitute."
                    )
                ),
            )
        return _base_response(
            ok=False,
            strategy="manual_user_guidance",
            action="ask_user_manual",
            host=norm_host,
            failure_reason=norm_reason,
            requested=clean_requested,
            allow_uia=False,
            reason=(
                "No API control available, UIA is not both enabled and verified, and no same-host "
                "substitute matched. Blind pixel clicks are strictly disabled."
            ),
        )

    # 5. Unavailable / missing / edition-gated / unknown tool failure reasons.
    for cand in third_party:
        alternatives.append({
            "kind": "plugin_intelligence_substitute",
            "target": cand["name"],
            "host": norm_host,
            "docs_available": cand["docs_available"],
            "control_verified": cand["control_verified"],
            "requires_readback": True,
            "allow_blind_click": False,
        })
    for stock_name in stock_fallbacks:
        alternatives.append({
            "kind": "stock_fallback",
            "target": stock_name,
            "host": norm_host,
            "docs_available": True,
            "control_verified": False,
            "requires_readback": True,
            "allow_blind_click": False,
        })
    if alternatives:
        primary = alternatives[0]["kind"]
        reason_text = guidance or (
            f"Proposed {primary.replace('_', ' ')} on {norm_host} because '{clean_requested}' is unavailable."
        )
        return _base_response(
            ok=True,
            strategy=primary,
            action="propose_alternative",
            host=norm_host,
            failure_reason=norm_reason,
            requested=clean_requested,
            alternatives=alternatives,
            reason=reason_text,
        )

    return _base_response(
        ok=False,
        strategy="manual_user_guidance",
        action="ask_user_manual",
        host=norm_host,
        failure_reason=norm_reason,
        requested=clean_requested,
        reason=(
            f"No verified substitute or {norm_host} stock fallback found for '{clean_requested}'."
        ),
    )


# ---------------------------------------------------------------------------
# 10-Class Recovery Bridge aligned with execution_loop.FailureClass
# ---------------------------------------------------------------------------

FAILURE_CLASSES: tuple[str, ...] = (
    "unsupported_capability",
    "incorrect_routing",
    "missing_context",
    "invalid_arguments",
    "stale_project_state",
    "missing_asset",
    "version_incompatibility",
    "connection_failure",
    "partial_execution",
    "unknown_write_outcome",
)

_FAILURE_CLASS_SET = frozenset(FAILURE_CLASSES)

# Explicit write-ambiguity tokens that MUST map to unknown_write_outcome
# even if a caller forgets to pass mutates=True.
_EXPLICIT_WRITE_AMBIGUITY_TOKENS = frozenset({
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
    "outcome_unknown",
    "write_timed_out",
    "readback_timeout",
    "readback_failed",
    "stale_post_frame",
    "identity_drifted",
    "http_504",
    "unknown_write_outcome",
})

_FALLBACK_CLASS_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("connection_failure", (
        "connection_refused", "connection refused", "not_connected", "not connected",
        "bridge_offline", "bridge offline", "daw_not_running", "host_unreachable",
        "connection_failure", "cannot connect", "failed to connect",
    )),
    ("partial_execution", (
        "partial_execution", "partial execution", "partial_batch", "incomplete_batch",
        "partially_applied",
    )),
    ("stale_project_state", (
        "stale_project_state", "stale_state", "stale state", "stale_target",
        "stale_snapshot", "target_not_found", "track_moved", "clip_deleted",
        "object_disappeared", "state_version_mismatch", "index_out_of_range",
        "outdated_state", "target_changed",
    )),
    ("missing_context", (
        "missing_context", "missing context", "unknown_target", "ambiguous_target",
        "need_track_list", "need_clip_notes", "missing_state", "unresolved_reference",
        "context_required", "missing_track_id", "missing_clip_id", "no_active_track",
        "no_selected_clip",
    )),
    ("missing_asset", (
        "missing_asset", "missing asset", "plugin_missing", "plugin_unavailable",
        "not_installed", "not installed", "sample_not_found", "preset_not_found",
        "missing_plugin", "missing_sample", "device_unavailable", "asset_not_found",
        "synth_not_found",
    )),
    ("version_incompatibility", (
        "version_incompatibility", "version incompatibility", "edition_gated",
        "license_required", "suite_only", "not_in_edition", "unsupported_by_edition",
        "version_mismatch", "demo_plugin", "daw_version_unsupported",
    )),
    ("incorrect_routing", (
        "incorrect_routing", "incorrect routing", "wrong_host", "cross_host",
        "host_mismatch", "wrong_tool", "wrong_route", "misrouted", "route_mismatch",
        "wrong_daw",
    )),
    ("invalid_arguments", (
        "invalid_arguments", "invalid arguments", "invalid_arg", "validation_error",
        "schema_error", "missing_required_argument", "missing required",
        "out_of_range", "out of range", "bad_arguments", "invalid_parameter",
        "invalid value",
    )),
    ("unsupported_capability", (
        "unsupported_capability", "unsupported capability", "unknown_tool",
        "tool_unavailable", "capability_missing", "not_supported", "not supported",
        "no_api_control", "unimplemented", "unsupported_action",
    )),
)


def _extract_failure_hint(failure: Any) -> str:
    if failure is None:
        return ""
    if isinstance(failure, str):
        return failure
    if isinstance(failure, dict):
        parts = [
            str(failure.get("failure_class") or ""),
            str(failure.get("error_code") or failure.get("code") or failure.get("reason") or ""),
            str(failure.get("error") or failure.get("detail") or failure.get("message") or ""),
        ]
        return " ".join(p for p in parts if p)
    if isinstance(failure, BaseException):
        return str(failure)
    val = getattr(failure, "value", None)
    if isinstance(val, str):
        return val
    return str(failure)


def _has_explicit_write_ambiguity(text: str) -> bool:
    slug = re.sub(r"[\s\-]+", "_", str(text or "").strip().casefold())
    if not slug:
        return False
    return any(tok in slug for tok in _EXPLICIT_WRITE_AMBIGUITY_TOKENS)


def _classify_failure_standalone(failure: Any, *, mutates: bool) -> str:
    val = getattr(failure, "value", None)
    if isinstance(val, str) and val.strip().casefold() in _FAILURE_CLASS_SET:
        return val.strip().casefold()
    hint = _extract_failure_hint(failure)
    norm = re.sub(r"[\s\-]+", "_", hint.strip().casefold())
    if norm in _FAILURE_CLASS_SET:
        return norm
    if isinstance(failure, ConnectionRefusedError):
        return "connection_failure"
    if isinstance(failure, (TimeoutError, ConnectionResetError, BrokenPipeError, ConnectionAbortedError, EOFError)):
        return "unknown_write_outcome" if mutates else "connection_failure"
    if isinstance(failure, ConnectionError):
        return "unknown_write_outcome" if mutates else "connection_failure"
    if isinstance(failure, NotImplementedError):
        return "unsupported_capability"
    if _has_explicit_write_ambiguity(hint):
        return "unknown_write_outcome"
    if mutates and _is_uncertain_write(norm):
        return "unknown_write_outcome"
    lowered = hint.strip().casefold().replace("-", "_")
    for cls_name, tokens in _FALLBACK_CLASS_TOKENS:
        if any(tok in lowered for tok in tokens):
            return cls_name
    if isinstance(failure, (ValueError, TypeError, KeyError)):
        return "invalid_arguments"
    if any(tok in lowered for tok in ("timeout", "connection", "disconnect", "socket")):
        return "unknown_write_outcome" if mutates else "connection_failure"
    return "unsupported_capability"


def _classify_to_10_class(failure: Any, *, mutates: bool) -> str:
    hint = _extract_failure_hint(failure)
    explicit_ambiguous = _has_explicit_write_ambiguity(hint)
    effective_mutates = bool(mutates or explicit_ambiguous)

    try:
        from execution_loop import FailureClass, classify_failure  # type: ignore

        if isinstance(failure, FailureClass):
            return failure.value
        if isinstance(failure, str):
            fc = classify_failure(None, mutates=effective_mutates, reason=failure)
        else:
            fc = classify_failure(failure, mutates=effective_mutates)
        return fc.value
    except Exception:
        return _classify_failure_standalone(failure, mutates=effective_mutates)


def _recovery_response(
    *,
    ok: bool,
    failure_class: str,
    strategy: str,
    action: str,
    host: str,
    requested: str,
    reason: str,
    recovery_steps: list[str],
    never_replay: bool = False,
    allow_retry: bool = False,
    max_retries: int = 0,
    allow_replan: bool = False,
    max_replans: int = 0,
    requires_readback: bool = False,
    allow_uia: bool = False,
    alternatives: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "failure_class": failure_class,
        "strategy": strategy,
        "action": action,
        "recovery_steps": list(recovery_steps),
        "never_replay": bool(never_replay),
        "allow_retry": bool(allow_retry) and not bool(never_replay),
        "max_retries": 0 if never_replay or not allow_retry else max(0, min(1, int(max_retries))),
        "allow_replan": bool(allow_replan) and not bool(never_replay),
        "max_replans": 0 if never_replay or not allow_replan else max(0, min(2, int(max_replans))),
        "requires_readback": bool(requires_readback),
        "allow_uia": bool(allow_uia),
        "allow_blind_click": False,
        "cross_host_allowed": False,
        "host": host,
        "requested": requested,
        "alternatives": list(alternatives or ()),
        "reason": reason,
    }


def classify_and_plan_recovery(
    failure: Any,
    *,
    mutates: bool = False,
    host: str = "ableton",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify a failure into the 10-class ``execution_loop.FailureClass``
    taxonomy and return a deterministic, safety-bounded recovery plan.

    Hard safety guarantees:
    - ``UNKNOWN_WRITE_OUTCOME`` ALWAYS enforces ``never_replay=True``,
      ``allow_retry=False``, ``allow_replan=False``, and ``requires_readback=True``.
    - ``PARTIAL_EXECUTION`` ALWAYS enforces ``never_replay=True`` so already
      verified writes are never replayed; recovery inspects state and offers
      explicit rollback.
    - ``allow_blind_click`` and ``cross_host_allowed`` are ALWAYS ``False``.
    - Retries (<= 1, read-only only) and replans (<= 2) are strictly bounded.
    """
    ctx = dict(context or {})
    norm_host = str(host or "").strip().casefold()
    effective_mutates = bool(
        mutates or (isinstance(failure, dict) and failure.get("mutates"))
    )
    failure_class = _classify_to_10_class(failure, mutates=effective_mutates)

    raw_requested = ""
    if isinstance(failure, dict):
        raw_requested = str(
            failure.get("requested")
            or failure.get("plugin")
            or failure.get("device")
            or failure.get("asset")
            or failure.get("capability_id")
            or failure.get("tool")
            or ""
        )
    if not raw_requested:
        raw_requested = str(
            ctx.get("requested")
            or ctx.get("plugin")
            or ctx.get("device")
            or ctx.get("asset")
            or ctx.get("capability_id")
            or ctx.get("tool")
            or ""
        )
    clean_requested = _sanitize_text(raw_requested, max_len=120)
    installed_plugins = ctx.get("installed_plugins")
    uia_enabled = ctx.get("uia_enabled") is True
    uia_verified = ctx.get("uia_verified") is True
    intent_goal = _sanitize_text(str(ctx.get("intent_goal") or ctx.get("request") or ""), max_len=240) or None
    bounded_replans = max(1, min(2, int(ctx.get("max_replans", 1)))) if isinstance(ctx.get("max_replans", 1), int) else 1

    # Hard gate 1: UNKNOWN_WRITE_OUTCOME ALWAYS blocks replay regardless of host/context.
    if failure_class == "unknown_write_outcome":
        return _recovery_response(
            ok=False,
            failure_class=failure_class,
            strategy="never_replay",
            action="refuse_and_verify_readback",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "halt_dependent_writes",
                "inspect_state_readonly",
                "report_uncertain_outcome",
            ],
            never_replay=True,
            allow_retry=False,
            max_retries=0,
            allow_replan=False,
            max_replans=0,
            requires_readback=True,
            allow_uia=False,
            reason=(
                "Write outcome is uncertain; silent replay is strictly blocked. "
                "Perform a read-only state inspection before issuing any new command."
            ),
        )

    # Hard gate 2: Unsupported DAW host.
    if norm_host not in _SUPPORTED_HOSTS:
        return _recovery_response(
            ok=False,
            failure_class=failure_class,
            strategy="refuse_unsupported_host",
            action="refuse",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=["refuse_unsupported_host"],
            never_replay=bool(effective_mutates),
            allow_retry=False,
            max_retries=0,
            allow_replan=False,
            max_replans=0,
            requires_readback=False,
            allow_uia=False,
            reason="Unsupported DAW host; only 'ableton' and 'fl' are allowed.",
        )

    # Class 2: PARTIAL_EXECUTION -> halt, inspect, never replay completed writes.
    if failure_class == "partial_execution":
        return _recovery_response(
            ok=False,
            failure_class=failure_class,
            strategy="halt_and_inspect_partial",
            action="inspect_and_offer_rollback",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "halt_remaining_steps",
                "inspect_state_readonly",
                "offer_explicit_undo_rollback",
            ],
            never_replay=True,
            allow_retry=False,
            max_retries=0,
            allow_replan=False,
            max_replans=0,
            requires_readback=True,
            allow_uia=False,
            reason=(
                "Plan partially executed; remaining steps halted. Inspect state and offer "
                "explicit undo rollback rather than replaying completed writes."
            ),
        )

    # Class 3: STALE_PROJECT_STATE -> read-only state refresh + bounded replan.
    if failure_class == "stale_project_state":
        return _recovery_response(
            ok=True,
            failure_class=failure_class,
            strategy="refresh_state_and_replan",
            action="inspect_state_and_replan",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "inspect_state_readonly",
                "re_resolve_targets",
                "bounded_replan",
            ],
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=True,
            max_replans=bounded_replans,
            requires_readback=True,
            allow_uia=False,
            reason=(
                "Project state is stale; refresh read-only DAW state, re-resolve target IDs, "
                "and replan within bounds."
            ),
        )

    # Class 4: MISSING_CONTEXT -> gather read-only context + bounded replan.
    if failure_class == "missing_context":
        return _recovery_response(
            ok=True,
            failure_class=failure_class,
            strategy="gather_context_and_replan",
            action="inspect_state_and_replan",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "inspect_state_readonly",
                "resolve_missing_context",
                "bounded_replan",
            ],
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=True,
            max_replans=bounded_replans,
            requires_readback=True,
            allow_uia=False,
            reason=(
                "Required project context is missing; inspect read-only DAW state "
                "and replan within bounds."
            ),
        )

    # Class 5: INVALID_ARGUMENTS -> validate/repair args against schema + bounded replan.
    if failure_class == "invalid_arguments":
        return _recovery_response(
            ok=True,
            failure_class=failure_class,
            strategy="repair_arguments_and_replan",
            action="validate_and_replan",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "validate_against_capability_schema",
                "repair_arguments",
                "bounded_replan",
            ],
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=True,
            max_replans=bounded_replans,
            requires_readback=bool(effective_mutates),
            allow_uia=False,
            reason=(
                "Arguments failed validation; repair arguments against the capability "
                "schema and replan within bounds."
            ),
        )

    # Class 6: INCORRECT_ROUTING -> reject cross-host route, lookup same-host equivalent + bounded replan.
    if failure_class == "incorrect_routing":
        alt_res = choose_alternative(
            "cross_host",
            clean_requested,
            host=norm_host,
            installed_plugins=installed_plugins,
            intent_goal=intent_goal,
        )
        alternatives = list(alt_res.get("alternatives") or ())
        has_alts = bool(alt_res.get("ok") and alternatives)
        return _recovery_response(
            ok=True,
            failure_class=failure_class,
            strategy=str(alt_res["strategy"]) if has_alts else "reroute_same_host",
            action="propose_same_host_equivalent" if has_alts else "reroute_and_replan",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "reject_cross_host_route",
                "lookup_same_host_equivalent",
                "bounded_replan",
            ],
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=True,
            max_replans=bounded_replans,
            requires_readback=bool(effective_mutates),
            allow_uia=False,
            alternatives=alternatives,
            reason=(
                str(alt_res.get("reason") or "")
                if has_alts
                else f"Misrouted request for host '{norm_host}'; reroute to a verified same-host capability."
            ),
        )

    # Class 7: MISSING_ASSET -> lookup same-host substitute/stock fallback + bounded replan.
    if failure_class == "missing_asset":
        alt_res = choose_alternative(
            "plugin_missing",
            clean_requested,
            host=norm_host,
            installed_plugins=installed_plugins,
            intent_goal=intent_goal,
        )
        alternatives = list(alt_res.get("alternatives") or ())
        has_alts = bool(alt_res.get("ok") and alternatives)
        return _recovery_response(
            ok=has_alts,
            failure_class=failure_class,
            strategy=str(alt_res["strategy"]) if has_alts else "manual_user_guidance",
            action="propose_alternative" if has_alts else "ask_user_manual",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=(
                ["lookup_same_host_substitute", "propose_alternative", "bounded_replan"]
                if has_alts
                else ["report_missing_asset", "ask_user_manual"]
            ),
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=has_alts,
            max_replans=bounded_replans if has_alts else 0,
            requires_readback=bool(effective_mutates),
            allow_uia=False,
            alternatives=alternatives,
            reason=str(alt_res.get("reason") or f"Requested asset '{clean_requested}' is unavailable."),
        )

    # Class 8: VERSION_INCOMPATIBILITY -> filter edition-gated tool, propose edition-safe alternative.
    if failure_class == "version_incompatibility":
        alt_res = choose_alternative(
            "edition_gated",
            clean_requested,
            host=norm_host,
            installed_plugins=installed_plugins,
            intent_goal=intent_goal,
        )
        alternatives = list(alt_res.get("alternatives") or ())
        has_alts = bool(alt_res.get("ok") and alternatives)
        return _recovery_response(
            ok=has_alts,
            failure_class=failure_class,
            strategy=str(alt_res["strategy"]) if has_alts else "manual_user_guidance",
            action="propose_edition_safe_alternative" if has_alts else "ask_user_manual",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=(
                ["filter_edition_gated_tool", "propose_edition_safe_alternative"]
                if has_alts
                else ["report_version_incompatibility", "ask_user_manual"]
            ),
            never_replay=False,
            allow_retry=False,
            max_retries=0,
            allow_replan=False,
            max_replans=0,
            requires_readback=bool(effective_mutates),
            allow_uia=False,
            alternatives=alternatives,
            reason=str(
                alt_res.get("reason")
                or f"'{clean_requested}' is not supported by the active {norm_host} version/edition."
            ),
        )

    # Class 9: CONNECTION_FAILURE -> pre-send bridge offline; bounded reconnect.
    if failure_class == "connection_failure":
        if effective_mutates:
            return _recovery_response(
                ok=True,
                failure_class=failure_class,
                strategy="reconnect_and_verify_health",
                action="reconnect_bridge_before_write",
                host=norm_host,
                requested=clean_requested,
                recovery_steps=[
                    "reconnect_daw_bridge",
                    "verify_bridge_health_readonly",
                    "confirm_before_new_write",
                ],
                never_replay=True,
                allow_retry=False,
                max_retries=0,
                allow_replan=False,
                max_replans=0,
                requires_readback=True,
                allow_uia=False,
                reason=(
                    "DAW bridge connection failed before write confirmation; reconnect and verify "
                    "bridge health read-only without silently replaying the mutation."
                ),
            )
        return _recovery_response(
            ok=True,
            failure_class=failure_class,
            strategy="reconnect_and_retry_readonly",
            action="reconnect_bridge",
            host=norm_host,
            requested=clean_requested,
            recovery_steps=[
                "reconnect_daw_bridge",
                "verify_bridge_health_readonly",
                "bounded_retry_readonly",
            ],
            never_replay=False,
            allow_retry=True,
            max_retries=1,
            allow_replan=False,
            max_replans=0,
            requires_readback=True,
            allow_uia=False,
            reason=(
                "Read-only DAW bridge connection failed; reconnect and retry once within bounds."
            ),
        )

    # Class 10: UNSUPPORTED_CAPABILITY -> check verified UIA / substitute or manual guidance.
    raw_hint = re.sub(r"[\s\-]+", "_", _extract_failure_hint(failure).strip().casefold())
    fs_reason = "no_api_control" if any(tok in raw_hint for tok in _NO_API_REASONS) else "not_supported"
    alt_res = choose_alternative(
        fs_reason,
        clean_requested,
        host=norm_host,
        installed_plugins=installed_plugins,
        uia_enabled=uia_enabled,
        uia_verified=uia_verified,
        intent_goal=intent_goal,
    )
    alternatives = list(alt_res.get("alternatives") or ())
    has_alts = bool(alt_res.get("ok") and alternatives)
    return _recovery_response(
        ok=has_alts,
        failure_class=failure_class,
        strategy=str(alt_res["strategy"]),
        action=str(alt_res["action"]),
        host=norm_host,
        requested=clean_requested,
        recovery_steps=(
            ["use_verified_alternative"]
            if has_alts
            else ["report_unsupported_capability", "ask_user_manual"]
        ),
        never_replay=False,
        allow_retry=False,
        max_retries=0,
        allow_replan=False,
        max_replans=0,
        requires_readback=bool(effective_mutates),
        allow_uia=bool(alt_res.get("allow_uia", False)),
        alternatives=alternatives,
        reason=str(
            alt_res.get("reason")
            or f"Capability '{clean_requested}' is unsupported on host '{norm_host}'."
        ),
    )


__all__ = ["FAILURE_CLASSES", "choose_alternative", "classify_and_plan_recovery"]
