"""Declarative redaction rules, loaded from ``redaction_rules.toml``.

The TOML file is the single source of truth: a new field rule or a new text
pattern is one entry there, not a code change.  ``load_rules()`` validates the
file so a typo fails at import time instead of silently leaking a field.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

try:  # Python 3.11+ ships tomllib; fail with a readable message elsewhere
    import tomllib
except ModuleNotFoundError as exc:  # pragma: no cover - depends on interpreter
    raise RuntimeError("Python 3.11+ is required (tomllib is in the standard library)") from exc

DEFAULT_RULES_PATH = Path(__file__).with_name("redaction_rules.toml")

_KIND_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SEPARATORS = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_DIGITS = re.compile(r"[0-9]+")


class RuleConfigError(ValueError):
    """The rules file is missing, malformed or internally inconsistent."""


def normalize_key(key: str) -> str:
    """Map ``contact_phone`` / ``contactPhone2`` / ``CONTACT PHONE`` to one form."""
    return _DIGITS.sub("", _SEPARATORS.sub("", key.lower()))


@dataclass(frozen=True)
class TextPattern:
    """One body-layer rule.

    ``group`` names a regex group whose span (not the whole match) is replaced,
    so a label such as ``微信:`` survives while the id itself is masked.
    """

    kind: str
    regex: re.Pattern[str]
    group: str | None = None


@dataclass(frozen=True)
class RuleSet:
    version: int
    ttl_seconds: int
    placeholder_format: str
    redacted_flag: str
    scan_unknown_fields: bool
    org_allowed_task_types: frozenset[str]
    field_kinds: dict[str, str]
    field_suffixes: tuple[tuple[str, str], ...]
    free_text_fields: frozenset[str]
    exempt_fields: frozenset[str]
    patterns: tuple[TextPattern, ...]
    placeholder_kinds: frozenset[str]

    def placeholder(self, kind: str, n: int) -> str:
        return self.placeholder_format.format(kind=kind, n=n)

    def kind_for_field(self, key: str) -> str | None:
        """Return the placeholder kind for a payload field name, if any."""
        norm = normalize_key(key)
        direct = self.field_kinds.get(norm)
        if direct is not None:
            return direct
        for suffix, kind in self.field_suffixes:  # longest suffix first
            if norm.endswith(suffix):
                return kind
        return None

    def is_free_text(self, key: str) -> bool:
        return normalize_key(key) in self.free_text_fields

    def is_exempt(self, key: str) -> bool:
        return normalize_key(key) in self.exempt_fields


def _require(data: dict[str, Any], key: str, kind: type) -> Any:
    if key not in data:
        raise RuleConfigError(f"missing required key: {key}")
    value = data[key]
    if not isinstance(value, kind):
        raise RuleConfigError(f"{key} must be {kind.__name__}, got {type(value).__name__}")
    return value


def _load_patterns(raw: dict[str, Any], order: list[str]) -> tuple[TextPattern, ...]:
    if not isinstance(raw, dict):
        raise RuleConfigError("[patterns] must be a table")
    names = [n for n in order if n in raw]
    # A pattern added without touching pattern_order still applies, at the end.
    names += [n for n in raw if n not in names]
    patterns: list[TextPattern] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise RuleConfigError(f"pattern {name} listed twice in pattern_order")
        seen.add(name)
        cfg = raw.get(name)
        if not isinstance(cfg, dict):
            raise RuleConfigError(f"[patterns.{name}] must be a table with a regex key")
        kind = str(cfg.get("kind", name)).upper()
        if not _KIND_RE.match(kind):
            raise RuleConfigError(f"placeholder kind {kind!r} must look like [A-Z][A-Z0-9_]*")
        regex_text = cfg.get("regex")
        if not isinstance(regex_text, str) or not regex_text:
            raise RuleConfigError(f"[patterns.{name}].regex is required")
        try:
            compiled = re.compile(regex_text)
        except re.error as exc:
            raise RuleConfigError(f"[patterns.{name}].regex does not compile: {exc}") from exc
        group = cfg.get("group")
        if group is not None and not isinstance(group, str):
            raise RuleConfigError(f"[patterns.{name}].group must be a string")
        if isinstance(group, str) and group not in compiled.groupindex:
            raise RuleConfigError(f"[patterns.{name}].group {group!r} is not a group of its regex")
        patterns.append(TextPattern(kind=kind, regex=compiled, group=group))
    if not patterns:
        raise RuleConfigError("at least one [patterns.<KIND>] table is required")
    return tuple(patterns)


def _load_field_kinds(raw: dict[str, Any], patterns: tuple[TextPattern, ...]) -> tuple[dict[str, str], frozenset[str]]:
    if not isinstance(raw, dict):
        raise RuleConfigError("[field_kinds] must be a table")
    kinds: dict[str, str] = {}
    for key, kind in raw.items():
        if not isinstance(kind, str):
            raise RuleConfigError(f"field_kinds.{key} must be a string")
        placeholder_kind = kind.upper()
        if not _KIND_RE.match(placeholder_kind):
            raise RuleConfigError(f"field_kinds.{key}: kind {kind!r} must look like [A-Z][A-Z0-9_]*")
        norm = normalize_key(str(key))
        if not norm:
            raise RuleConfigError(f"field_kinds has an empty key: {key!r}")
        kinds[norm] = placeholder_kind
    all_kinds = set(kinds.values()) | {p.kind for p in patterns} | {"ORG"}
    return kinds, frozenset(all_kinds)


def _load_suffixes(raw: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict):
        raise RuleConfigError("[field_suffixes] must be a table")
    pairs: list[tuple[str, str]] = []
    for suffix, kind in raw.items():
        if not isinstance(kind, str):
            raise RuleConfigError(f"field_suffixes.{suffix} must be a string")
        norm = normalize_key(str(suffix))
        if not norm:
            raise RuleConfigError(f"field_suffixes has an empty suffix: {suffix!r}")
        if not _KIND_RE.match(kind.upper()):
            raise RuleConfigError(f"field_suffixes.{suffix}: kind {kind!r} is not a valid placeholder kind")
        pairs.append((norm, kind.upper()))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return tuple(pairs)


def load_rules(path: str | Path | None = None) -> RuleSet:
    """Load and validate a rules file.  Default: the packaged TOML."""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    try:
        text = rules_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuleConfigError(f"rules file not found: {rules_path.name}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RuleConfigError(f"{rules_path.name} is not valid TOML: {exc}") from exc

    order_raw = data.get("pattern_order", [])
    if not isinstance(order_raw, list) or not all(isinstance(n, str) for n in order_raw):
        raise RuleConfigError("pattern_order must be an array of strings")
    patterns = _load_patterns(data.get("patterns", {}), [str(n) for n in order_raw])
    field_kinds, all_kinds = _load_field_kinds(data.get("field_kinds", {}), patterns)
    suffixes = _load_suffixes(data.get("field_suffixes", {}))
    free_text = data.get("free_text_fields", {})
    if not isinstance(free_text, dict):
        raise RuleConfigError("[free_text_fields] must be a table")
    fields = free_text.get("fields", [])
    if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
        raise RuleConfigError("free_text_fields.fields must be an array of strings")
    exempt_cfg = data.get("exempt_fields", {})
    if not isinstance(exempt_cfg, dict):
        raise RuleConfigError("[exempt_fields] must be a table")
    exempt = exempt_cfg.get("fields", [])
    if not isinstance(exempt, list) or not all(isinstance(f, str) for f in exempt):
        raise RuleConfigError("exempt_fields.fields must be an array of strings")

    ttl = _require(data, "mapping_ttl_seconds", int)
    if ttl <= 0:
        raise RuleConfigError("mapping_ttl_seconds must be positive")
    placeholder_format = _require(data, "placeholder_format", str)
    if "{kind}" not in placeholder_format or "{n}" not in placeholder_format:
        raise RuleConfigError("placeholder_format must contain {kind} and {n}")

    org = data.get("org", {})
    if not isinstance(org, dict):
        raise RuleConfigError("[org] must be a table")
    allowed = org.get("allowed_task_types", [])
    if not isinstance(allowed, list) or not all(isinstance(t, str) for t in allowed):
        raise RuleConfigError("org.allowed_task_types must be an array of strings")

    return RuleSet(
        version=_require(data, "version", int),
        ttl_seconds=ttl,
        placeholder_format=placeholder_format,
        redacted_flag=_require(data, "redacted_flag", str),
        scan_unknown_fields=bool(data.get("scan_unknown_fields", True)),
        org_allowed_task_types=frozenset(allowed),
        field_kinds=field_kinds,
        field_suffixes=suffixes,
        free_text_fields=frozenset(normalize_key(f) for f in fields),
        exempt_fields=frozenset(normalize_key(f) for f in exempt),
        patterns=patterns,
        placeholder_kinds=all_kinds,
    )


@lru_cache(maxsize=1)
def default_rules() -> RuleSet:
    """The packaged rule set (validated once per process)."""
    return load_rules()
