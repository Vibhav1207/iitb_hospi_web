"""Room identifiers are labels, never quantities. Preserve prefixes, case and zeros."""
import re


def room_id(value):
    """Accept existing JSON integer clients and text labels; never parse a label as int."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    value = str(value).strip()
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    return value


def room_sort_key(value):
    """Natural ordering only; numeric tokens are never used as room identities."""
    parts = []
    for part in re.split(r"([0-9]+)", str(value)):
        if not part:
            continue
        if part.isascii() and part.isdigit():
            digits = part.lstrip("0") or "0"
            parts.append((0, len(digits), digits, len(part)))
        else:
            parts.append((1, part.casefold(), part))
    return tuple(parts)


def room_pair_key(pair):
    return (str(pair[0]), room_sort_key(pair[1]))


def room_payload(value):
    """Normalize room fields in historical API payloads without changing stored JSON."""
    if isinstance(value, list):
        return [room_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: room_id(item) if key in ("room", "Room Number") else room_payload(item)
                for key, item in value.items()}
    return value
