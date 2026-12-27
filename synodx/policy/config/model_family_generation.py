"""Brand-neutral generation ranking for model families.

Pure helpers that read generic version/speed signals from model ids. No
vendor, model, or pool brand names live in this module: everything is derived
from numeric version tokens and generic speed/lightweight words.
"""

import re
from collections.abc import Mapping, Sequence

UNKNOWN_GENERATION_FAMILIES = frozenset({
    "", "unknown", "local-runtime", "configured-pool",
})

_FAST_TOKEN = re.compile(
    r"(?:^|[-_.\s/]|(?<=\d))(flashx?|fast|lite|turbo|mini|highspeed|high-speed|nano|light|low)(?:$|[-_.\s/])",
    re.IGNORECASE,
)
_FAST_CJK = ("高速", "极速", "轻量")

_DATE_TOKEN = re.compile(r"(?<!\d)\d{6,8}(?!\d)")
_SIZE_TOKEN = re.compile(r"(?<!\d)\d{1,4}(?:b|k|m)(?!\d)", re.IGNORECASE)
_UUID_TOKEN = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])",
    re.IGNORECASE,
)
_HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{2,}(?![0-9A-Za-z])")

_DOTTED_VERSION = re.compile(
    r"(?:^|[-_.\s/])(?:[a-z]{1,2})?(\d{1,2})\.(\d{1,2})(?:\.(\d{1,2}))?(?=$|[-_.\s/a-z])",
    re.IGNORECASE,
)
_HYPHEN_VERSION = re.compile(
    r"(?:^|[-_\s/])(?:[a-z]{1,2})?(\d{1,2})-(\d{1,2})(?=$|[-_\s/])",
    re.IGNORECASE,
)
_MAJOR_VERSION = re.compile(
    r"(?:^|[-_\s/])(?:[a-z]{1,2})?(\d{1,2})(?=$|[-_\s/]|[a-z])",
    re.IGNORECASE,
)


def is_fast_variant(model_id: str) -> bool:
    """True when the id carries a generic speed/lightweight token."""
    text = str(model_id or "")
    if any(word in text for word in _FAST_CJK):
        return True
    return _FAST_TOKEN.search(text) is not None


def _drop_hex_token(match: re.Match) -> str:
    token = match.group(0)
    mixed = any(char in "abcdefABCDEF" for char in token) and any(char.isdigit() for char in token)
    return " " if mixed else token


def _strip_noise(text: str) -> str:
    """Remove date, size, UUID and mixed-hex tokens before version scanning."""
    text = _UUID_TOKEN.sub(" ", text)
    text = _HEX_TOKEN.sub(_drop_hex_token, text)
    text = _DATE_TOKEN.sub(" ", text)
    return _SIZE_TOKEN.sub(" ", text)


def parse_model_generation(model_id: str) -> tuple[int, ...] | None:
    """Extract the primary semantic generation tuple from a model id."""
    text = _strip_noise(str(model_id or ""))
    for pattern in (_DOTTED_VERSION, _HYPHEN_VERSION, _MAJOR_VERSION):
        match = pattern.search(text)
        if not match:
            continue
        parts = tuple(int(group) for group in match.groups() if group is not None)
        if parts and parts[0] != 0:
            return parts
    return None


def format_generation_version(ver: tuple[int, ...] | None) -> str | None:
    """Render a version tuple as a dotted string."""
    return None if ver is None else ".".join(str(part) for part in ver)


def _pad_ver(ver: tuple[int, ...]) -> tuple[int, int, int]:
    """Pad a version to three components for order-safe comparison."""
    return (tuple(ver) + (0, 0, 0))[:3]


def _group_key(row: Mapping, group_by_pool: bool) -> tuple:
    pool = str(row.get("backend_pool_id") or row.get("account_group_id") or row.get("pool")
               or row.get("runtime") or row.get("runtime_id") or "")
    family = str(row.get("origin_family") or row.get("declared_family") or "").strip()
    return (pool, family) if group_by_pool else (family,)


def _group_members(rows: Sequence[Mapping]) -> list[dict]:
    members = []
    for row in rows:
        model_id = str(row.get("model_id") or row.get("exact_model_id") or "")
        ver = parse_model_generation(model_id)
        members.append({
            "row": row,
            "ver": ver,
            "pad": _pad_ver(ver) if ver is not None else None,
            "fast": is_fast_variant(model_id),
        })
    return members


def _classify_group(members: list[dict]) -> dict:
    versioned = [item for item in members if item["pad"] is not None]
    if not versioned:
        return {"latest": None}
    max_overall_item = max(versioned, key=lambda item: item["pad"])
    max_overall = max_overall_item["pad"]
    flagship = [item["pad"] for item in versioned if not item["fast"]]
    fast = [item["pad"] for item in versioned if item["fast"]]
    return {
        "latest": max_overall_item["ver"],
        "max_overall": max_overall,
        "max_flagship": max(flagship) if flagship else None,
        "max_fast": max(fast) if fast else None,
    }


def _classify_item(item: dict, summary: dict) -> tuple[str, int]:
    pad, fast = item["pad"], item["fast"]
    max_overall = summary.get("max_overall")
    if pad is None or max_overall is None:
        return "unversioned", 1
    if fast:
        latest = (pad == summary["max_fast"]
                  and (summary["max_flagship"] is None or pad >= summary["max_flagship"])
                  and pad[0] == max_overall[0])
        return ("latest_fast", 2) if latest else ("legacy", 0)
    latest = pad == summary["max_flagship"] and pad[0] == max_overall[0]
    return ("latest_flagship", 2) if latest else ("legacy", 0)


def annotate_family_generations(models: Sequence[Mapping], *, group_by_pool: bool = True) -> list[dict]:
    """Return shallow copies of models annotated with generation metadata."""
    groups: dict[tuple, list[int]] = {}
    for index, row in enumerate(models):
        groups.setdefault(_group_key(row, group_by_pool), []).append(index)
    annotated: list[dict | None] = [None] * len(models)
    for key, indexes in groups.items():
        family = key[1] if group_by_pool else key[0]
        members = _group_members([models[index] for index in indexes])
        summary = _classify_group(members)
        unknown = family.lower() in UNKNOWN_GENERATION_FAMILIES
        for position, item in zip(indexes, members):
            copy = dict(item["row"])
            if unknown or summary.get("max_overall") is None:
                status, rank, latest = "unversioned", 1, None
                version = None if unknown else format_generation_version(item["ver"])
            else:
                status, rank = _classify_item(item, summary)
                latest = format_generation_version(summary["latest"])
                version = format_generation_version(item["ver"])
            copy.update({
                "generation_version": version,
                "generation_status": status,
                "is_fast_variant": bool(item["fast"]),
                "family_latest_version": latest,
                "generation_rank": rank,
            })
            annotated[position] = copy
    return [row for row in annotated if row is not None]


def generation_sort_key(row: Mapping) -> tuple[int, int]:
    """Sort key: flagship, then fast, then unversioned, then legacy."""
    status = row.get("generation_status")
    tie = 0 if status == "latest_flagship" else (1 if status == "latest_fast" else 2)
    return (-int(row.get("generation_rank", 1)), tie)
