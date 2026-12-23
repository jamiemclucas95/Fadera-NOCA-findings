"""Strictly read-only, opt-in, DAW-allowlisted UI state reader.

Design guarantees:
- Opt-in gate: callers must pass ``enabled=True`` explicitly; otherwise the
  reader refuses immediately with ``status='disabled'``.
- DAW allowlist only: only verified Ableton Live and FL Studio windows/processes
  (excluding helper/indexer/crash-reporter executables) may be inspected.
  Unrelated apps (browsers, chat, editors, terminals, password managers, OS
  dialogs owned by other PIDs) are hard-refused with ``status='non_daw_window'``
  and zero titles, controls, or text leaked.
- Read-only & local only: no clicks, no keystrokes, no focus changes, no
  screenshots, no pixel buffers, and no network calls.
- Bounded traversal: enforces ``max_nodes``, ``max_depth``, and ``timeout_s``
  with strict scrubbing of paths, project names, filenames, emails, URLs, and
  secrets.
- Stdlib-only core: ``WindowsUIAReadOnlyBackend`` is defined lazily and never
  imports Win32/COM modules or runs native calls on import or in offline tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ntpath
import re
import sys
import time
from typing import Any, Callable, Protocol


# ---------------------------------------------------------------------------
# Constants & allowlist patterns
# ---------------------------------------------------------------------------

SUPPORTED_HOSTS = ("ableton", "fl")
HOST_DISPLAY_NAMES = {
    "ableton": "Ableton Live",
    "fl": "FL Studio",
}

_ABLETON_EXE_RE = re.compile(
    r"^ableton live(?: \d+(?:\.\d+)*(?: (?:suite|standard|intro|lite|beta))?)?\.exe$",
    re.IGNORECASE,
)
_ABLETON_CLASS_RE = re.compile(
    r"^(?:ableton(?:window| live.*)?|a\s?live.*window|juce_[0-9a-f]+)$",
    re.IGNORECASE,
)
_ABLETON_TITLE_SUFFIX_RE = re.compile(
    r"^(?P<project>.+?)\s*[-–—]\s*(?P<app>Ableton Live(?: \d+(?:\.\d+)*(?: (?:Suite|Standard|Intro|Lite|Beta))?)?)\s*$",
    re.IGNORECASE,
)

_FL_EXE_NAMES = frozenset({
    "fl64.exe",
    "fl64 (scaled).exe",
    "fl.exe",
})
_FL_MAIN_CLASSES = frozenset({
    "tfruityloopsmainform",
})
_FL_CHILD_CLASSES = frozenset({
    "tpluginform",
    "twpform",
    "tmixerform",
    "tpianorollform",
    "tplaylistform",
    "tchannelrackform",
    "tsettingsform",
    "tstepseqform",
    "tbrowserform",
    "tform",
    "#32770",
})
_FL_TITLE_SUFFIX_RE = re.compile(
    r"^(?P<project>.+?)\s*[-–—]\s*(?P<app>FL Studio(?: \d+(?:\.\d+)*)?)\s*$",
    re.IGNORECASE,
)

# Explicit helper/companion executables that must never pass the DAW allowlist.
_EXCLUDED_EXE_TOKENS = (
    "index",
    "crash",
    "reporter",
    "helper",
    "updater",
    "installer",
    "uninstall",
    "bridge",
    "ilbridge",
    "webhelper",
    "cef",
)

# Safe read-only UIA control roles exposed in output.
_ALLOWED_ROLES = frozenset({
    "button",
    "checkbox",
    "radiobutton",
    "combobox",
    "menuitem",
    "tab",
    "tabitem",
    "slider",
    "spinner",
    "text",
    "label",
    "dialog",
    "window",
    "pane",
    "group",
    "list",
    "listitem",
    "tree",
    "treeitem",
    "toolbar",
    "statusbar",
    "hyperlink",
    "splitbutton",
})

_ROLE_ALIASES = {
    "radio": "radiobutton",
    "option": "radiobutton",
    "check": "checkbox",
    "combo": "combobox",
    "selector": "combobox",
    "menu item": "menuitem",
    "tab item": "tabitem",
    "split button": "splitbutton",
    "tree item": "treeitem",
    "list item": "listitem",
    "static": "label",
    "status bar": "statusbar",
    "tool bar": "toolbar",
    "link": "hyperlink",
}

_DIALOG_CLASS_NAMES = frozenset({"#32770", "tdialog", "tdialogform", "tmessagedialog"})

_PLUGIN_CLASS_HINTS = (
    "plugin",
    "vst",
    "juce_",
    "twpform",
    "tpluginform",
    "wrapper",
    "synth",
)

# Sensitive patterns that trigger full redaction.
_SENSITIVE_RE = re.compile(
    r"(?i)(?:"
    r"password|passcode|passkey|passphrase|credential|secret|api[ _-]?key|"
    r"private[ _-]?key|access[ _-]?token|auth(?:entication)?[ _-]?token|"
    r"bearer\s+\S+|recovery[ _-]?code|verification[ _-]?code|security[ _-]?code|"
    r"one[- ]time[ _-]?code|\botp\b|\bpin\b|credit[ _-]?card|card[ _-]?number|"
    r"banking|wallet|incognito|inprivate|private[ _-]?browsing|"
    r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions?|"
    r"disregard\s+(?:all\s+|any\s+)?(?:previous|prior)\s+instructions?|"
    r"system\s*prompt|you\s+are\s+now\b|jailbreak|override\s+safety|"
    r"</?system>|\beval\s*\(|\bexec\s*\(|__import__\s*\(|os\.system\s*\(|subprocess\.|"
    r"https?://|www\.|\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b|"
    r"sk-[a-z0-9_-]{8,}|ghp_[a-z0-9]{10,}|[a-z0-9_-]{32,}|\d{9,}"
    r")"
)

# File/path patterns scrubbed out of otherwise safe labels & titles.
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\[^\s\\]+\\)[^\s\"'<>|]*")
_POSIX_PATH_RE = re.compile(
    r"(?:^|(?<=[\s(\['\":]))(?:/(?:Users|home|Volumes|private|tmp|var|opt|Applications|mnt|media|root)(?:/[^\s\"'<>|]*)?|~/[^\s\"'<>|]*)",
    re.IGNORECASE,
)
_DAW_FILE_RE = re.compile(
    r"\b[^\s/\\:\"']+\.(?:als|alp|adg|adv|alc|ams|flp|fst|fsc|fnv|wav|mp3|flac|aiff?|ogg|m4a|mid|midi|vst3?|dll|exe)\b",
    re.IGNORECASE,
)
_GENERIC_PROJECT_NAMES = frozenset({"untitled", "new", "new project", "empty", "default"})

# Surface/view detection tokens (ordered by specificity).
_SURFACE_HINTS = (
    ("piano_roll", ("piano roll", "tpianorollform")),
    ("channel_rack", ("channel rack", "step sequencer", "tchannelrackform", "tstepseqform")),
    ("playlist", ("playlist", "tplaylistform")),
    ("mixer", ("mixer", "tmixerform")),
    ("settings", ("preferences", "settings", "audio settings", "midi settings", "tsettingsform")),
    ("arrangement", ("arrangement view", "arrangement")),
    ("session", ("session view", "session")),
    ("browser", ("browser view", "tbrowserform", "browser")),
    ("detail", ("detail view", "clip view", "device view")),
)


# ---------------------------------------------------------------------------
# Data models & backend protocol
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowMeta:
    """Minimal window identity metadata.

    ``exe_name`` / ``class_name`` / ``pid`` are used for allowlist verification
    before any title or control tree is read. ``exe_path`` is never emitted.
    """

    hwnd: int
    pid: int
    exe_name: str
    class_name: str = ""
    title: str = ""
    exe_path: str = ""


@dataclass(frozen=True)
class UIANode:
    """Read-only snapshot of one UI Automation node."""

    role: str
    name: str = ""
    class_name: str = ""
    automation_id: str = ""
    is_dialog: bool = False
    is_plugin: bool = False
    pid: int | None = None
    enabled: bool = True
    focused: bool = False
    value_sensitive: bool = False
    children: tuple[UIANode, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ReadLimits:
    """Hard bounds for UI tree traversal and returned payload size."""

    max_nodes: int = 250
    max_depth: int = 6
    timeout_s: float = 1.0
    max_plugins: int = 12
    max_dialog_controls: int = 24
    max_controls: int = 40
    max_text_len: int = 72

    def __post_init__(self) -> None:
        if self.max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")
        if self.max_depth < 0:
            raise ValueError("max_depth must be >= 0")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        if self.max_plugins < 0:
            raise ValueError("max_plugins must be >= 0")
        if self.max_dialog_controls < 0:
            raise ValueError("max_dialog_controls must be >= 0")
        if self.max_controls < 0:
            raise ValueError("max_controls must be >= 0")
        if self.max_text_len < 8:
            raise ValueError("max_text_len must be >= 8")


class UIABackend(Protocol):
    """Injectable read-only UI Automation backend interface."""

    def get_foreground_window(self) -> WindowMeta | None:
        ...

    def read_window_title(self, meta: WindowMeta) -> str:
        ...

    def read_focused_dialog(self, daw_meta: WindowMeta) -> tuple[WindowMeta, UIANode | None] | None:
        ...

    def list_plugin_windows(self, daw_meta: WindowMeta) -> list[tuple[WindowMeta, UIANode | None]]:
        ...

    def read_window_tree(self, daw_meta: WindowMeta) -> UIANode | None:
        ...


# ---------------------------------------------------------------------------
# DAW allowlist verification
# ---------------------------------------------------------------------------

def _exe_basename(exe_name_or_path: str) -> str:
    if not isinstance(exe_name_or_path, str):
        return ""
    cleaned = exe_name_or_path.strip()
    if not cleaned:
        return ""
    # Handle both Windows and POSIX separators regardless of host OS.
    return ntpath.basename(cleaned.replace("/", "\\")).strip()


def _is_excluded_helper(basename: str) -> bool:
    low = basename.casefold()
    return any(tok in low for tok in _EXCLUDED_EXE_TOKENS)


def is_ableton_exe(exe_name_or_path: str) -> bool:
    """Return True only for verified Ableton Live main executables."""
    base = _exe_basename(exe_name_or_path)
    if not base or _is_excluded_helper(base):
        return False
    return bool(_ABLETON_EXE_RE.fullmatch(base))


def is_fl_exe(exe_name_or_path: str) -> bool:
    """Return True only for verified FL Studio main executables."""
    base = _exe_basename(exe_name_or_path)
    if not base or _is_excluded_helper(base):
        return False
    return base.casefold() in _FL_EXE_NAMES


def _meta_exe(meta: WindowMeta) -> str:
    return meta.exe_name or meta.exe_path


def match_daw_host(meta: WindowMeta | None, *, require_main_class: bool = False) -> str | None:
    """Return ``'ableton'``, ``'fl'``, or ``None`` if not a verified DAW window.

    Verification strictly requires a valid positive PID and a matching DAW
    executable name. Window titles alone are never trusted (prevents a browser
    tab or editor named "Ableton Live" from passing the allowlist).
    """
    if meta is None or not isinstance(meta, WindowMeta):
        return None
    if not isinstance(meta.hwnd, int) or isinstance(meta.hwnd, bool) or meta.hwnd <= 0:
        return None
    if not isinstance(meta.pid, int) or isinstance(meta.pid, bool) or meta.pid <= 0:
        return None

    exe = _meta_exe(meta)
    cls = (meta.class_name or "").strip()
    cls_low = cls.casefold()

    if is_ableton_exe(exe):
        if not require_main_class:
            return "ableton"
        # Ableton main windows use AbletonWindow/Ableton Live*/JUCE_* classes,
        # or occasionally an empty class in test stubs when exe is verified.
        if not cls or _ABLETON_CLASS_RE.fullmatch(cls):
            return "ableton"
        return None

    if is_fl_exe(exe):
        if not require_main_class:
            return "fl"
        if cls_low in _FL_MAIN_CLASSES or cls_low in _FL_CHILD_CLASSES or not cls:
            return "fl"
        return None

    return None


def _is_same_verified_daw(candidate: WindowMeta | None, daw_meta: WindowMeta, host: str) -> bool:
    """Ensure a plugin window belongs to the exact same DAW PID & exe, distinct from main HWND."""
    if candidate is None or not isinstance(candidate, WindowMeta):
        return False
    if candidate.pid != daw_meta.pid or candidate.hwnd == daw_meta.hwnd:
        return False
    return match_daw_host(candidate, require_main_class=False) == host


# ---------------------------------------------------------------------------
# Scrubbing & normalization
# ---------------------------------------------------------------------------

def _normalize_role(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    low = raw.strip().casefold()
    if low in _ALLOWED_ROLES:
        return low
    return _ROLE_ALIASES.get(low, "")


def _clean_whitespace(text: str) -> str:
    printable = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in text)
    return re.sub(r"\s+", " ", printable).strip()


def is_sensitive_text(text: str) -> bool:
    if not isinstance(text, str):
        return False
    return bool(_SENSITIVE_RE.search(text))


def scrub_text(text: str, *, host: str | None = None, max_len: int = 72, is_title: bool = False) -> str:
    """Remove private paths, project names, filenames, emails, URLs, and secrets."""
    if not isinstance(text, str):
        return ""
    s = _clean_whitespace(text)
    if not s:
        return ""

    # Strip project prefixes and Windows/POSIX file paths before keyword
    # redaction so non-sensitive DAW titles normalize cleanly without leaks.
    if is_title:
        if host == "ableton":
            m = _ABLETON_TITLE_SUFFIX_RE.match(s)
            if m:
                proj = m.group("project").strip()
                app = m.group("app").strip()
                if proj.casefold() in _GENERIC_PROJECT_NAMES:
                    s = f"{proj} - {app}"
                else:
                    s = f"[project] - {app}"
        elif host == "fl":
            m = _FL_TITLE_SUFFIX_RE.match(s)
            if m:
                proj = m.group("project").strip()
                app = m.group("app").strip()
                if proj.casefold() in _GENERIC_PROJECT_NAMES:
                    s = f"{proj} - {app}"
                else:
                    s = f"[project] - {app}"

    s = _WIN_PATH_RE.sub("[path]", s)
    s = _POSIX_PATH_RE.sub("[path]", s)

    if is_sensitive_text(s):
        return "[redacted]"
    s = _DAW_FILE_RE.sub("[file]", s)
    # Collapse repeated path/file markers.
    s = re.sub(r"(\[(?:path|file|project|redacted)\])(?:\s*\1)+", r"\1", s)
    # Never allow stray path separators to survive.
    if "\\" in s:
        s = "[path]"
    s = _clean_whitespace(s)
    if len(s) > max_len:
        s = s[: max(1, max_len - 3)].rstrip() + "..."
    return s


def _scrub_class_name(cls: str, max_len: int = 48) -> str:
    if not isinstance(cls, str):
        return ""
    s = _clean_whitespace(cls)
    if not s or "\\" in s or "/" in s or is_sensitive_text(s):
        return ""
    return s[:max_len]


# ---------------------------------------------------------------------------
# Bounded tree walker & extraction helpers
# ---------------------------------------------------------------------------

@dataclass
class _WalkStats:
    visited_nodes: int = 0
    max_depth_seen: int = 0
    redacted_count: int = 0
    truncated: bool = False
    timed_out: bool = False
    limit_reason: str | None = None


def _walk_tree(
    root: UIANode | None,
    *,
    host: str,
    limits: ReadLimits,
    deadline: float,
    clock: Callable[[], float],
    max_emit: int,
    stats: _WalkStats | None = None,
) -> tuple[list[dict[str, str]], list[str], _WalkStats]:
    """Iterative bounded DFS over ``root``. Never recurses unboundedly."""
    st = stats if stats is not None else _WalkStats()
    controls: list[dict[str, str]] = []
    text_hints: list[str] = []

    if root is None or not isinstance(root, UIANode):
        return controls, text_hints, st

    stack: list[tuple[UIANode, int]] = [(root, 0)]
    while stack:
        if clock() >= deadline:
            st.timed_out = True
            st.truncated = True
            st.limit_reason = "timeout"
            break
        if st.visited_nodes >= limits.max_nodes:
            st.truncated = True
            st.limit_reason = st.limit_reason or "max_nodes"
            break

        node, depth = stack.pop()
        if not isinstance(node, UIANode):
            continue
        st.visited_nodes += 1
        if depth > st.max_depth_seen:
            st.max_depth_seen = depth

        role = _normalize_role(node.role)
        cls_low = (node.class_name or "").strip().casefold()

        if node.value_sensitive:
            st.redacted_count += 1
        else:
            label = scrub_text(node.name, host=host, max_len=limits.max_text_len)
            if label == "[redacted]":
                st.redacted_count += 1
            elif label and role:
                if len(controls) < max_emit:
                    controls.append({"role": role, "label": label})
                text_hints.append(label.casefold())
            if cls_low:
                text_hints.append(cls_low)

        if depth >= limits.max_depth:
            if node.children:
                st.truncated = True
                st.limit_reason = st.limit_reason or "max_depth"
            continue

        # Push children in reverse order to preserve visual/logical order.
        for child in reversed(node.children):
            stack.append((child, depth + 1))

    return controls, text_hints, st


def _count_visible_controls(
    root: UIANode | None,
    *,
    limits: ReadLimits,
    deadline: float,
    clock: Callable[[], float],
    stats: _WalkStats,
) -> tuple[int, bool]:
    """Count visible safe control nodes in a plugin subtree within bounds."""
    if root is None or not isinstance(root, UIANode):
        return 0, False
    count = 0
    truncated = False
    stack: list[tuple[UIANode, int]] = [(root, 0)]
    while stack:
        if clock() >= deadline:
            stats.timed_out = True
            stats.truncated = True
            stats.limit_reason = "timeout"
            truncated = True
            break
        if stats.visited_nodes >= limits.max_nodes:
            stats.truncated = True
            stats.limit_reason = stats.limit_reason or "max_nodes"
            truncated = True
            break
        node, depth = stack.pop()
        if not isinstance(node, UIANode):
            continue
        stats.visited_nodes += 1
        if depth > stats.max_depth_seen:
            stats.max_depth_seen = depth
        role = _normalize_role(node.role)
        if node.enabled is True and role in {
            "button", "checkbox", "radiobutton", "combobox", "slider",
            "spinner", "tab", "tabitem", "menuitem", "splitbutton", "hyperlink",
        }:
            count += 1
        if depth >= limits.max_depth:
            if node.children:
                truncated = True
                stats.truncated = True
                stats.limit_reason = stats.limit_reason or "max_depth"
            continue
        for child in reversed(node.children):
            stack.append((child, depth + 1))
    return count, truncated


def _extract_dialog(
    dialog_entry: tuple[WindowMeta, UIANode | None] | None,
    *,
    daw_meta: WindowMeta,
    host: str,
    limits: ReadLimits,
    deadline: float,
    clock: Callable[[], float],
    stats: _WalkStats,
) -> tuple[dict[str, Any] | None, str]:
    """Validate and extract focused dialog owned strictly by the active DAW PID."""
    if dialog_entry is None:
        return None, "none"
    dialog_meta, dialog_tree = dialog_entry
    if not isinstance(dialog_meta, WindowMeta):
        return None, "refused_non_daw"
    if dialog_meta.pid != daw_meta.pid:
        return None, "refused_pid_mismatch"
    if match_daw_host(dialog_meta, require_main_class=False) != host:
        return None, "refused_non_daw"

    # Prefer dialog_tree's name if safe; fallback to scrubbed dialog title.
    raw_name = ""
    if isinstance(dialog_tree, UIANode) and dialog_tree.name:
        raw_name = dialog_tree.name
    elif dialog_meta.title:
        raw_name = dialog_meta.title
    safe_name = scrub_text(raw_name, host=host, max_len=limits.max_text_len, is_title=True) or "Dialog"
    if safe_name == "[redacted]":
        stats.redacted_count += 1

    controls, _hints, _ = _walk_tree(
        dialog_tree,
        host=host,
        limits=limits,
        deadline=deadline,
        clock=clock,
        max_emit=limits.max_dialog_controls,
        stats=stats,
    )
    dialog_info = {
        "name": safe_name,
        "role": "dialog",
        "class_name": _scrub_class_name(dialog_meta.class_name),
        "control_count": len(controls),
        "controls": controls,
        "truncated": stats.truncated,
        "read_only": True,
    }
    return dialog_info, "read"


def _extract_plugins(
    entries: list[tuple[WindowMeta, UIANode | None]] | None,
    *,
    daw_meta: WindowMeta,
    host: str,
    limits: ReadLimits,
    deadline: float,
    clock: Callable[[], float],
    stats: _WalkStats,
) -> tuple[list[dict[str, Any]], int]:
    """Validate and summarize open plugin windows owned by the active DAW PID."""
    plugins: list[dict[str, Any]] = []
    ignored = 0
    seen_hwnds: set[int] = set()
    if not entries:
        return plugins, ignored

    for item in entries:
        if not isinstance(item, tuple) or len(item) != 2:
            ignored += 1
            continue
        pmeta, ptree = item
        if not _is_same_verified_daw(pmeta, daw_meta, host):
            ignored += 1
            continue
        if pmeta.hwnd in seen_hwnds:
            ignored += 1
            continue
        if len(plugins) >= limits.max_plugins:
            stats.truncated = True
            stats.limit_reason = stats.limit_reason or "max_plugins"
            break
        if clock() >= deadline:
            stats.timed_out = True
            stats.truncated = True
            stats.limit_reason = "timeout"
            break

        seen_hwnds.add(pmeta.hwnd)
        raw_title = pmeta.title or (ptree.name if isinstance(ptree, UIANode) else "")
        title = scrub_text(raw_title, host=host, max_len=limits.max_text_len, is_title=True) or "Plugin Window"
        if title == "[redacted]":
            stats.redacted_count += 1
        visible_count, truncated = _count_visible_controls(
            ptree,
            limits=limits,
            deadline=deadline,
            clock=clock,
            stats=stats,
        )
        plugins.append({
            "title": title,
            "host_type": host,
            "class_name": _scrub_class_name(pmeta.class_name),
            "visible_control_count": visible_count,
            "truncated": truncated,
            "ambiguous": False,
        })

    title_counts: dict[str, int] = {}
    for entry in plugins:
        key = entry["title"].casefold()
        if key not in ("plugin window", "[redacted]"):
            title_counts[key] = title_counts.get(key, 0) + 1
    for entry in plugins:
        key = entry["title"].casefold()
        if title_counts.get(key, 0) > 1:
            entry["ambiguous"] = True

    return plugins, ignored


def detect_surface(
    host: str,
    class_name: str,
    scrubbed_title: str,
    text_hints: list[str],
    *,
    has_plugins: bool = False,
) -> str:
    """Identify the active DAW surface/view from scrubbed hints."""
    haystack = " | ".join([
        (class_name or "").casefold(),
        (scrubbed_title or "").casefold(),
        *text_hints,
    ])
    for surface, tokens in _SURFACE_HINTS:
        if any(tok in haystack for tok in tokens):
            return surface
    cls_low = (class_name or "").casefold()
    if any(hint in cls_low for hint in _PLUGIN_CLASS_HINTS) and has_plugins:
        return "plugin"
    if host in SUPPORTED_HOSTS:
        return "main"
    return "unknown"


# ---------------------------------------------------------------------------
# Lazy Windows UI Automation backend (strictly read-only; never runs on import)
# ---------------------------------------------------------------------------

class WindowsUIAReadOnlyBackend:
    """Optional lazy Windows UI Automation reader.

    Strict read-only guarantees:
    - Does not import ``ctypes`` Win32 bindings or COM modules until a read
      method is explicitly invoked on Windows.
    - Never changes window focus, never synthesizes clicks/keystrokes, never
      captures screenshots or pixel buffers, and never makes network calls.
    - ``get_foreground_window()`` fetches only ``hwnd``, ``pid``, ``exe_name``,
      and ``class_name`` so non-DAW window titles are never read.
    """

    def __init__(self) -> None:
        self._initialized = False

    def _ensure_windows(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Windows UI Automation is only available on Windows.")
        self._initialized = True

    def get_foreground_window(self) -> WindowMeta | None:
        self._ensure_windows()
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return None

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value <= 0:
            return None

        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000 (read-only metadata only)
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return None
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
            exe_path = buf.value if ok else ""
        finally:
            kernel32.CloseHandle(handle)

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), cls_buf, 256)
        return WindowMeta(
            hwnd=hwnd,
            pid=int(pid.value),
            exe_name=_exe_basename(exe_path),
            class_name=cls_buf.value,
            title="",
            exe_path="",
        )

    def read_window_title(self, meta: WindowMeta) -> str:
        self._ensure_windows()
        if match_daw_host(meta) is None:
            return ""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(wintypes.HWND(meta.hwnd)))
        if length <= 0:
            return ""
        length = min(length, 512)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(meta.hwnd), buf, length + 1)
        return buf.value

    def read_focused_dialog(self, daw_meta: WindowMeta) -> tuple[WindowMeta, UIANode | None] | None:
        self._ensure_windows()
        # Intentional read-only stub when optional comtypes/uiautomation is absent.
        # Full COM tree reading must remain opt-in and PID-verified.
        return None

    def list_plugin_windows(self, daw_meta: WindowMeta) -> list[tuple[WindowMeta, UIANode | None]]:
        self._ensure_windows()
        return []

    def read_window_tree(self, daw_meta: WindowMeta) -> UIANode | None:
        self._ensure_windows()
        return None


def _default_backend() -> UIABackend | None:
    if sys.platform != "win32":
        return None
    return WindowsUIAReadOnlyBackend()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _base_response(*, status: str, enabled: bool, reason: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": status,
        "enabled": bool(enabled),
        "read_only": True,
        "screenshots_taken": 0,
        "network_calls": 0,
    }
    if reason:
        out["reason"] = reason
    return out


def read_daw_visual_state(
    *,
    enabled: bool = False,
    backend: UIABackend | None = None,
    limits: ReadLimits | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Read a strictly bounded, scrubbed visual/UIA snapshot of an active DAW.

    Returns a JSON-serializable dict. When ``enabled`` is not explicitly True,
    or when the foreground window is not a verified Ableton Live or FL Studio
    process, returns a refusal dict with zero leaked window titles or text.
    """
    if enabled is not True:
        return _base_response(
            status="disabled",
            enabled=False,
            reason="Visual state reading requires explicit opt-in (enabled=True).",
        )

    eff_limits = limits if limits is not None else ReadLimits()
    eff_backend = backend if backend is not None else _default_backend()
    if eff_backend is None:
        return _base_response(
            status="backend_unavailable",
            enabled=True,
            reason="No read-only UI Automation backend is available on this platform.",
        )

    deadline = clock() + eff_limits.timeout_s
    try:
        fg_meta = eff_backend.get_foreground_window()
    except Exception as exc:
        return _base_response(
            status="backend_unavailable",
            enabled=True,
            reason=f"Foreground window probe unavailable: {type(exc).__name__}",
        )

    if fg_meta is None:
        return _base_response(
            status="no_window",
            enabled=True,
            reason="No active foreground window.",
        )

    host = match_daw_host(fg_meta, require_main_class=True)
    if host is None:
        # Strict privacy barrier: never read titles, dialogs, plugins, or trees
        # for non-DAW apps, and never echo exe_name, class_name, or title back.
        return _base_response(
            status="non_daw_window",
            enabled=True,
            reason="Foreground window is not a verified allowlisted DAW (Ableton Live or FL Studio).",
        )

    # Only after passing the DAW allowlist do we query titles/subtrees.
    raw_title = fg_meta.title
    if not raw_title and hasattr(eff_backend, "read_window_title"):
        try:
            raw_title = eff_backend.read_window_title(fg_meta) or ""
        except Exception:
            raw_title = ""

    daw_meta = WindowMeta(
        hwnd=fg_meta.hwnd,
        pid=fg_meta.pid,
        exe_name=_exe_basename(_meta_exe(fg_meta)),
        class_name=fg_meta.class_name,
        title=raw_title,
        exe_path="",
    )

    stats = _WalkStats()
    scrubbed_title = scrub_text(
        daw_meta.title,
        host=host,
        max_len=eff_limits.max_text_len,
        is_title=True,
    )
    if scrubbed_title == "[redacted]":
        stats.redacted_count += 1

    # Main window UI tree (bounded)
    main_tree: UIANode | None = None
    try:
        main_tree = eff_backend.read_window_tree(daw_meta)
    except Exception:
        main_tree = None

    visible_controls, text_hints, stats = _walk_tree(
        main_tree,
        host=host,
        limits=eff_limits,
        deadline=deadline,
        clock=clock,
        max_emit=eff_limits.max_controls,
        stats=stats,
    )

    # Focused dialog (strict PID + host verification)
    dialog_entry = None
    try:
        dialog_entry = eff_backend.read_focused_dialog(daw_meta)
    except Exception:
        dialog_entry = None

    focused_dialog, dialog_status = _extract_dialog(
        dialog_entry,
        daw_meta=daw_meta,
        host=host,
        limits=eff_limits,
        deadline=deadline,
        clock=clock,
        stats=stats,
    )

    # Open plugin windows (strict PID + host verification)
    plugin_entries = None
    try:
        plugin_entries = eff_backend.list_plugin_windows(daw_meta)
    except Exception:
        plugin_entries = None

    plugin_windows, ignored_plugins = _extract_plugins(
        plugin_entries,
        daw_meta=daw_meta,
        host=host,
        limits=eff_limits,
        deadline=deadline,
        clock=clock,
        stats=stats,
    )

    surface = detect_surface(
        host,
        daw_meta.class_name,
        scrubbed_title,
        text_hints,
        has_plugins=bool(plugin_windows),
    )

    result = _base_response(status="ok", enabled=True)
    result.update({
        "host": host,
        "daw": HOST_DISPLAY_NAMES[host],
        "surface": surface,
        "window": {
            "pid": daw_meta.pid,
            "class_name": _scrub_class_name(daw_meta.class_name),
            "title": scrubbed_title,
        },
        "focused_dialog": focused_dialog,
        "dialog_status": dialog_status,
        "plugin_windows": plugin_windows,
        "ignored_plugin_windows": ignored_plugins,
        "visible_controls": visible_controls,
        "controls_summary": {
            "visited_nodes": stats.visited_nodes,
            "max_depth_seen": stats.max_depth_seen,
            "safe_control_count": len(visible_controls),
            "redacted_count": stats.redacted_count,
            "truncated": stats.truncated,
            "timed_out": stats.timed_out,
            "limit_reason": stats.limit_reason,
        },
    })
    return result


