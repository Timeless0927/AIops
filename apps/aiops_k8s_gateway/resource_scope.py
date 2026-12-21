"""Pure matching rules for resource target and scope entries.

The matcher deliberately receives the identity-key registry from its caller.
That keeps resource-type ownership outside this module and makes malformed or
unknown scope data fail closed without consulting a database or global state.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence


_REVISION = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*@[1-9][0-9]*$")
IdentityKeySpec = Mapping[str, Collection[str]] | None


def entries_cover_target(
    entries: object,
    target: object,
    *,
    identity_keys: IdentityKeySpec = None,
) -> bool:
    """Return whether one entry covers one concrete target.

    ``identity_keys`` maps each registered resource-type revision to its complete
    identity-key set. It is required so an unknown revision cannot become
    valid merely because both sides happen to use the same keys.
    """
    target_value = _target(target, identity_keys)
    if target_value is None or not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return False
    resource_type, identity, _keys = target_value
    for raw in entries:
        entry = _entry(raw, identity_keys)
        if entry is None or entry[0] != resource_type:
            continue
        if all(value is None or value == identity[key] for key, value in entry[1].items()):
            return True
    return False


def entries_cover_scope(
    entries: object,
    selectors: object,
    *,
    identity_keys: IdentityKeySpec = None,
) -> bool:
    """Return whether every selector is covered by an entry.

    A selector's explicit ``None`` is a wide scope and can only be covered by
    another explicit ``None``.  A concrete selector value may be covered by a
    concrete equal value or by an entry wildcard.
    """
    if (
        not isinstance(entries, Sequence)
        or isinstance(entries, (str, bytes))
        or not isinstance(selectors, Sequence)
        or isinstance(selectors, (str, bytes))
        or not entries
        or not selectors
    ):
        return False
    parsed_entries = [_entry(item, identity_keys) for item in entries]
    parsed_selectors = [_entry(item, identity_keys) for item in selectors]
    if any(item is None for item in parsed_selectors):
        return False
    for selector in parsed_selectors:
        assert selector is not None
        resource_type, values, keys = selector
        if not any(
            entry is not None
            and entry[0] == resource_type
            and entry[2] == keys
            and all(
                entry_value is None
                or selector_value is not None
                and entry_value == selector_value
                for key, selector_value in values.items()
                for entry_value in (entry[1][key],)
            )
            for entry in parsed_entries
        ):
            return False
    return True


def _target(value: object, identity_keys: IdentityKeySpec) -> tuple[str, dict[str, str], frozenset[str]] | None:
    if not isinstance(value, dict) or set(value) != {"resource_type", "identity"}:
        return None
    resource_type = value["resource_type"]
    identity = value["identity"]
    if not _revision(resource_type) or not isinstance(identity, dict):
        return None
    keys = _keys_for(resource_type, identity_keys)
    if keys is None or set(identity) != keys or any(not _value(item) for item in identity.values()):
        return None
    return resource_type, identity, keys


def _entry(value: object, identity_keys: IdentityKeySpec) -> tuple[str, dict[str, str | None], frozenset[str]] | None:
    if not isinstance(value, dict) or set(value) != {"resource_type", "match"}:
        return None
    resource_type = value["resource_type"]
    match = value["match"]
    if not _revision(resource_type) or not isinstance(match, dict):
        return None
    keys = _keys_for(resource_type, identity_keys)
    if keys is None or set(match) != keys or any(item is not None and not _value(item) for item in match.values()):
        return None
    return resource_type, match, keys


def _keys_for(
    resource_type: object,
    identity_keys: IdentityKeySpec,
) -> frozenset[str] | None:
    if not isinstance(resource_type, str) or not isinstance(identity_keys, Mapping):
        return None
    raw_keys = identity_keys.get(resource_type)
    if raw_keys is None or isinstance(raw_keys, (str, bytes)):
        return None
    try:
        keys = frozenset(raw_keys)
    except TypeError:
        return None
    return keys if keys and all(isinstance(key, str) and key for key in keys) else None


def _revision(value: object) -> bool:
    return isinstance(value, str) and bool(_REVISION.fullmatch(value))


def _value(value: object) -> bool:
    return isinstance(value, str) and not isinstance(value, bool) and bool(value)
