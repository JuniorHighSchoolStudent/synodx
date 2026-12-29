"""Layer 1 pure-stdlib provenance, envelope, binding, and artifact vocabulary SSOT.

Single authoritative owner for cross-layer review/author categories, launchable
artifact names, managed store envelope keys, and file/code binding keys.
Zero imports from Layer 2-6 modules.
"""

from __future__ import annotations

import hashlib
import marshal
from pathlib import Path

from synodx.runtime.io_primitives import HEX64_LOWER_RE
from synodx.runtime.paths import canonical_absolute

AUTHOR_CATEGORIES: tuple[str, ...] = (
    "candidate_source",
    "input_bundle",
)
AUTHOR_CATEGORY_SET: frozenset[str] = frozenset(AUTHOR_CATEGORIES)

REVIEW_CATEGORIES: tuple[str, ...] = (
    "candidate_source",
    "input_bundle",
    "delivery",
    "verification",
)
REVIEW_CATEGORY_SET: frozenset[str] = frozenset(REVIEW_CATEGORIES)

LAUNCHABLE_ARTIFACTS: tuple[str, ...] = (
    "agent_artifact",
    "config",
    "entry",
    "executable",
    "package",
)
LAUNCHABLE_ARTIFACT_SET: frozenset[str] = frozenset(LAUNCHABLE_ARTIFACTS)

STORE_ENVELOPE_KEYS: frozenset[str] = frozenset({
    "schema",
    "idempotency_key",
    "request_digest",
    "store_revision",
    "record_digest",
    "document",
})

FILE_REF_KEYS: frozenset[str] = frozenset({"path", "sha256"})
FILE_BINDING_KEYS: frozenset[str] = frozenset({"path", "sha256", "code_sha256"})


def read_ref(ref) -> bytes:
    """Validate an absolute ``{path, sha256}`` FileRef and return verified bytes."""
    if not isinstance(ref, dict) or set(ref) != FILE_REF_KEYS:
        raise ValueError("resource evidence reference invalid")
    if (
        not isinstance(ref["path"], str)
        or not Path(ref["path"]).is_absolute()
        or not isinstance(ref["sha256"], str)
        or not HEX64_LOWER_RE.fullmatch(ref["sha256"])
    ):
        raise ValueError("resource evidence absolute path/SHA256 required")
    path = canonical_absolute(ref["path"])
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError("resource evidence digest drift")
    return data


def controller_binding(callback) -> dict[str, str]:
    """Compute canonical ``{path, sha256, code_sha256}`` binding for a Python callable."""
    target = (
        callback
        if getattr(callback, "__code__", None) is not None
        else getattr(callback, "__call__", None)
    )
    code = getattr(target, "__code__", None)
    if code is None:
        raise ValueError("resource Python controller code required")
    path = canonical_absolute(code.co_filename)
    return {
        "path": path,
        "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        # format 0 does not depend on marshal reference/intern flags.
        "code_sha256": hashlib.sha256(marshal.dumps(code, 0)).hexdigest(),
    }
