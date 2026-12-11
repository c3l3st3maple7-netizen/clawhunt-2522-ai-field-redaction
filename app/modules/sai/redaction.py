"""Field-level redaction before a model call, and placeholder restore after it.

Two layers, both applied before the S5-GW gateway's own generic masking:

1. **Field layer** - contact name, mobile, landline, e-mail, WeChat id, national
   id, bank account, detailed address are replaced by placeholders
   (``[PERSON_1]``, ``[PHONE_1]``, ``[EMAIL_1]`` ...).  Company names are kept
   only for the task types listed in ``[org].allowed_task_types`` (public
   registry names), otherwise they become ``[ORG_n]``.
2. **Body layer** - free text (transcripts, notes) is scanned with the regex
   rules from ``redaction_rules.toml`` plus the per-org contact-name dictionary
   loaded from CRM (``app.crm``).

The same original value always maps to the same placeholder inside one
``task_id``; the mapping lives only in a server-side store (Redis in
production, 24 h TTL) and is never part of the request.  An output placeholder
that the task never issued yields ``error_code="UNKNOWN_PLACEHOLDER"``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.modules.sai.crm import ContactDirectory
from app.modules.sai.rules import RuleSet, TextPattern, default_rules
from app.modules.sai.store import MappingStore, get_default_store

logger = logging.getLogger("app.redaction")

_ADHOC_TASK = "adhoc-task"
_TOKEN_RE = re.compile(r"\[([A-Z][A-Z0-9_]*)_(\d+)\]")


class RestoredText(str):
    """Restored text; compares as a plain string and still carries the status.

    ``restore()`` returns this so ``restored == original_text`` works, while
    ``restored.error_code`` reports ``UNKNOWN_PLACEHOLDER`` when needed.
    """

    error_code: str | None
    unknown_placeholders: tuple[str, ...]

    def __new__(
        cls,
        text: str,
        error_code: str | None = None,
        unknown: Iterable[str] = (),
    ) -> RestoredText:
        obj = super().__new__(cls, text)
        obj.error_code = error_code
        obj.unknown_placeholders = tuple(unknown)
        return obj

    @property
    def output(self) -> str:
        """Alias for the text, kept for callers that expect a result object."""
        return str(self)


@dataclass
class _Context:
    task_id: str
    task_type: str
    org_allowed: bool
    org_terms: list[str]
    contact_names: list[str]


class Redactor:
    """Applies one rule set with one mapping store."""

    def __init__(
        self,
        store: MappingStore | None = None,
        *,
        rules: RuleSet | None = None,
        contact_names: Sequence[str] | None = None,
        directory: ContactDirectory | None = None,
        org_names: Sequence[str] | None = None,
    ) -> None:
        self.store = store if store is not None else get_default_store()
        self.rules = rules if rules is not None else default_rules()
        self.contact_names = [n for n in (contact_names or ()) if n]
        self.directory = directory
        self.org_names = [n for n in (org_names or ()) if n]

    # -- public API -------------------------------------------------------
    def redact(
        self,
        payload: Mapping[str, Any],
        task_type: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping (JSON object)")
        ctx = _Context(
            task_id=str(task_id or payload.get("task_id") or _ADHOC_TASK),
            task_type=str(task_type),
            org_allowed=str(task_type) in self.rules.org_allowed_task_types,
            org_terms=self._org_terms(payload),
            contact_names=self._contact_names(payload),
        )
        out = {str(key): self._walk_field(str(key), value, ctx) for key, value in payload.items()}
        if self.rules.redacted_flag:
            out[self.rules.redacted_flag] = True
        return out

    def restore(self, output: str, task_id: str) -> RestoredText:
        if not isinstance(output, str):
            raise TypeError("output must be a string")
        unknown: list[str] = []

        def replace(match: re.Match[str]) -> str:
            token = match.group(0)
            original = self.store.get_original(str(task_id), token)
            if original is None:
                unknown.append(token)
                return token
            return original

        restored = _TOKEN_RE.sub(replace, output)
        if unknown:
            logger.warning(
                "restore: %d unknown placeholder(s), first=%s task=%s",
                len(unknown),
                unknown[0],
                task_id,
            )
            return RestoredText(restored, "UNKNOWN_PLACEHOLDER", unknown)
        return RestoredText(restored)

    # -- context ----------------------------------------------------------
    def _contact_names(self, payload: Mapping[str, Any]) -> list[str]:
        names = list(self.contact_names)
        if self.directory is not None:
            org_id = payload.get("org_id")
            if org_id is not None:
                names.extend(self.directory.names_for_org(str(org_id)))
        # longest first so "欧阳娜娜" wins over "欧阳娜"
        return sorted(dict.fromkeys(n for n in names if n), key=len, reverse=True)

    def _org_terms(self, payload: Mapping[str, Any]) -> list[str]:
        terms: list[str] = list(self.org_names)

        def collect(node: Any) -> None:
            if isinstance(node, Mapping):
                for key, value in node.items():
                    if isinstance(value, str) and self.rules.kind_for_field(str(key)) == "ORG":
                        terms.append(value)
                    elif isinstance(value, (Mapping, list, tuple)):
                        collect(value)
            elif isinstance(node, (list, tuple)):
                for item in node:
                    collect(item)

        collect(payload)
        return sorted(dict.fromkeys(t for t in terms if t), key=len, reverse=True)

    # -- walking ----------------------------------------------------------
    def _walk(self, node: Mapping[str, Any], ctx: _Context) -> dict[str, Any]:
        return {str(key): self._walk_field(str(key), value, ctx) for key, value in node.items()}

    def _walk_field(self, key: str, value: Any, ctx: _Context) -> Any:
        if self.rules.is_exempt(key):
            # explicitly whitelisted business key (no personal data by design)
            return value
        kind = self.rules.kind_for_field(key)
        if kind == "ORG" and ctx.org_allowed:
            # public registry name: keep the value as-is for lead_enrich/lead_dedup
            return value
        scan = self.rules.is_free_text(key) or self.rules.scan_unknown_fields
        if isinstance(value, str):
            return self._leaf(value, kind, scan, ctx)
        if isinstance(value, (list, tuple)):
            return [self._item(item, kind, scan, ctx) for item in value]
        if isinstance(value, Mapping):
            return self._walk(value, ctx)
        if kind is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
            # a numeric mobile/id still must not reach the model
            return self._placeholder(ctx, kind, str(value))
        return value

    def _item(self, item: Any, kind: str | None, scan: bool, ctx: _Context) -> Any:
        if isinstance(item, str):
            return self._leaf(item, kind, scan, ctx)
        if isinstance(item, Mapping):
            return self._walk(item, ctx)
        if isinstance(item, (list, tuple)):
            return [self._item(inner, None, scan, ctx) for inner in item]
        return item

    def _leaf(self, text: str, kind: str | None, scan: bool, ctx: _Context) -> str:
        if kind is not None:
            if _TOKEN_RE.fullmatch(text):
                # already masked (gateway retry / double pass): keep the token stable
                return text
            return self._placeholder(ctx, kind, text)
        return self._body(text, ctx) if scan else text

    # -- body layer -------------------------------------------------------
    def _body(self, text: str, ctx: _Context) -> str:
        if not text:
            return text
        if not ctx.org_allowed and ctx.org_terms:
            text = self._replace_terms(text, ctx.org_terms, "ORG", ctx)
        if ctx.contact_names:
            text = self._replace_terms(text, ctx.contact_names, "PERSON", ctx)
        for pattern in self.rules.patterns:
            text = self._apply_pattern(text, pattern, ctx)
        return text

    def _replace_terms(self, text: str, terms: Sequence[str], kind: str, ctx: _Context) -> str:
        usable = [t for t in dict.fromkeys(terms) if len(t) >= 2]
        if not usable:
            return text
        alternation = "|".join(re.escape(t) for t in sorted(usable, key=len, reverse=True))
        pattern = re.compile(f"(?:{alternation})")
        return pattern.sub(lambda m: self._placeholder(ctx, kind, m.group(0)), text)

    def _apply_pattern(self, text: str, rule: TextPattern, ctx: _Context) -> str:
        def replace(match: re.Match[str]) -> str:
            if rule.group is not None:
                start, end = match.span(rule.group)
                value = match.group(rule.group)
                token = self._placeholder(ctx, rule.kind, value)
                base = match.start()
                return match.group(0)[: start - base] + token + match.group(0)[end - base :]
            return self._placeholder(ctx, rule.kind, match.group(0))

        return rule.regex.sub(replace, text)

    # -- placeholders -----------------------------------------------------
    def _placeholder(self, ctx: _Context, kind: str, original: str) -> str:
        existing = self.store.has(ctx.task_id, original)
        if existing is not None:
            return existing
        token = ""
        for _ in range(1024):
            index = self.store.next_index(ctx.task_id, kind)
            token = self.rules.placeholder(kind, index)
            if self.store.get_original(ctx.task_id, token) is None:
                break
        self.store.put(ctx.task_id, original, token)
        return token


def redact(
    payload: Mapping[str, Any],
    task_type: str,
    *,
    task_id: str | None = None,
    store: MappingStore | None = None,
    contact_names: Sequence[str] | None = None,
    directory: ContactDirectory | None = None,
    org_names: Sequence[str] | None = None,
    rules: RuleSet | None = None,
) -> dict[str, Any]:
    """Public API: ``redact(payload, task_type)`` -> payload with ``redacted=True``."""
    redactor = Redactor(
        store,
        rules=rules,
        contact_names=contact_names,
        directory=directory,
        org_names=org_names,
    )
    return redactor.redact(payload, task_type, task_id)


def restore(
    output: str,
    task_id: str,
    *,
    store: MappingStore | None = None,
    rules: RuleSet | None = None,
) -> RestoredText:
    """Public API: ``restore(output, task_id)`` -> restored text (+ error_code)."""
    return Redactor(store, rules=rules).restore(output, task_id)
