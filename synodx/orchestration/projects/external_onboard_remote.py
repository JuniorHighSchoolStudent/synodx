"""Layer 4: allowlisted remote Git import with DNS pinning and safe clone cleanup."""
from __future__ import annotations

import ipaddress
import os
import shlex
import shutil
import socket
import subprocess
import urllib.parse
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.paths import reject_reparse_chain
from synodx.orchestration.projects.external_onboard_inspect import REMOTE_IMPORT_RECEIPT_SCHEMA, ExternalOnboardingError, _REMOTE_HOST_RE, _RESERVED_DEST_STEMS, _SCP_URL_RE, _allowed_import_root_paths, _iter_arg_values
from synodx.orchestration.projects.external_onboard_publish import onboard_external_project


def _clean_remote_url(repo_url: str) -> str:
    if not isinstance(repo_url, str):
        raise ExternalOnboardingError("url_invalid")
    text = repo_url.strip()
    if not text:
        raise ExternalOnboardingError("option_injection_rejected")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text):
        raise ExternalOnboardingError("option_injection_rejected")
    if text.startswith("-"):
        raise ExternalOnboardingError("option_injection_rejected")
    return text


def _parse_scheme_url(text: str) -> dict:
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        raise ExternalOnboardingError("url_invalid") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "ssh"):
        raise ExternalOnboardingError("remote_scheme_not_allowed")
    netloc = parsed.netloc
    if "@" in netloc and scheme == "https":
        raise ExternalOnboardingError("url_credentials_rejected")
    if parsed.password is not None:
        raise ExternalOnboardingError("url_credentials_rejected")
    if scheme == "ssh" and parsed.username not in (None, "git"):
        raise ExternalOnboardingError("url_credentials_rejected")
    try:
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else 22)
    except ValueError:
        raise ExternalOnboardingError("url_invalid") from None
    if not host or not parsed.path or parsed.path == "/":
        raise ExternalOnboardingError("url_invalid")
    if not _valid_remote_host(host):
        raise ExternalOnboardingError("url_invalid")
    return {"url": text, "scheme": scheme, "host": host, "port": port,
            "path": parsed.path.lstrip("/")}


def _has_unsafe_text(value: str) -> bool:
    return any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)


def _valid_remote_host(host) -> bool:
    if not isinstance(host, str) or not host:
        return False
    if _has_unsafe_text(host):
        return False
    return _REMOTE_HOST_RE.fullmatch(host) is not None


def _parse_remote_url(repo_url: str, allowed_remote_hosts) -> dict:
    text = _clean_remote_url(repo_url)
    if text.lower().startswith("ext::"):
        raise ExternalOnboardingError("remote_scheme_not_allowed")
    if "://" in text:
        parsed = _parse_scheme_url(text)
    else:
        match = _SCP_URL_RE.fullmatch(text)
        if match is None:
            raise ExternalOnboardingError("remote_scheme_not_allowed")
        parsed = {"url": text, "scheme": "ssh", "host": match.group(1).lower(),
                  "port": 22, "path": match.group(2)}
    if not _valid_remote_host(parsed["host"]):
        raise ExternalOnboardingError("url_invalid")
    allowed = {str(item).strip().lower()
               for item in _iter_arg_values(allowed_remote_hosts) if str(item).strip()}
    if not allowed or parsed["host"] not in allowed:
        raise ExternalOnboardingError("remote_host_not_allowed")
    return parsed


def _validate_import_parent(dest_parent, allowed_import_roots) -> Path:
    parent = Path(dest_parent)
    try:
        reject_reparse_chain(parent)
    except (OSError, ValueError):
        raise ExternalOnboardingError("import_root_not_allowed") from None
    try:
        resolved = parent.resolve(strict=False)
    except (OSError, ValueError):
        raise ExternalOnboardingError("import_root_not_allowed") from None
    if resolved.exists() and not resolved.is_dir():
        raise ExternalOnboardingError("import_root_not_allowed")
    roots = _allowed_import_root_paths(allowed_import_roots)
    for root in roots:
        try:
            if resolved != root and resolved.is_relative_to(root):
                return resolved
        except ValueError:
            continue
    raise ExternalOnboardingError("import_root_not_allowed")


def _derive_dest_name(parsed: dict, dest_name: str | None) -> str:
    if dest_name is None:
        tail = parsed["path"].rstrip("/").split("/")[-1]
        name = urllib.parse.unquote(tail)
        if name.endswith(".git"):
            name = name[:-4]
    else:
        name = dest_name
    if (not isinstance(name, str) or not name or name != name.strip()
            or "/" in name or "\\" in name or ".." in name
            or name.startswith((".", "-")) or ":" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ExternalOnboardingError("invalid_dest_name")
    stem = name.split(".", 1)[0].upper()
    if stem in _RESERVED_DEST_STEMS:
        raise ExternalOnboardingError("invalid_dest_name")
    return name


def _call_dns_resolver(host: str, port: int, dns_resolver):
    resolver = dns_resolver or socket.getaddrinfo
    attempts = (
        lambda: resolver(host, port, type=socket.SOCK_STREAM),
        lambda: resolver(host, port),
        lambda: resolver(host),
    )
    for attempt in attempts:
        try:
            return attempt()
        except TypeError:
            continue
        except Exception:
            raise ExternalOnboardingError("remote_dns_failed") from None
    raise ExternalOnboardingError("remote_dns_failed")


def _extract_resolved_ips(resolved) -> list[str]:
    if isinstance(resolved, (str, bytes)):
        resolved = [resolved]
    try:
        items = list(resolved)
    except TypeError:
        return []
    ips: list[str] = []
    for item in items:
        candidate = None
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, (tuple, list)) and len(item) >= 5:
            sockaddr = item[4]
            if isinstance(sockaddr, (tuple, list)) and sockaddr:
                candidate = sockaddr[0]
        elif isinstance(item, (tuple, list)) and item and isinstance(item[0], str):
            candidate = item[0]
        elif isinstance(item, dict):
            candidate = item.get("ip") or item.get("address")
        if isinstance(candidate, bytes):
            candidate = candidate.decode("ascii", errors="ignore")
        if isinstance(candidate, str) and candidate.strip():
            ips.append(candidate.strip())
    return ips


def _resolve_remote_ips(host: str, port: int, dns_resolver, failure_code: str) -> list:
    raw = _call_dns_resolver(host, port, dns_resolver)
    texts = _extract_resolved_ips(raw)
    if not texts:
        raise ExternalOnboardingError(failure_code)
    parsed = []
    for text in texts:
        try:
            parsed.append(ipaddress.ip_address(text))
        except ValueError:
            raise ExternalOnboardingError(failure_code) from None
    return parsed


def _ip_is_disallowed(address) -> bool:
    candidates = [address]
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        candidates.append(address.ipv4_mapped)
    return any(
        addr.is_loopback or addr.is_private or addr.is_link_local
        or addr.is_multicast or addr.is_reserved or addr.is_unspecified
        or getattr(addr, "scope_id", None) is not None
        for addr in candidates)


def _ensure_public_ips(addresses: list, failure_code: str) -> list[str]:
    if not addresses:
        raise ExternalOnboardingError(failure_code)
    result: list[str] = []
    for address in addresses:
        if _ip_is_disallowed(address):
            raise ExternalOnboardingError(failure_code)
        canonical = str(address)
        if "%" in canonical or _has_unsafe_text(canonical):
            raise ExternalOnboardingError(failure_code)
        if canonical not in result:
            result.append(canonical)
    return result


def _canonical_pinned_ip(pinned_ip) -> str:
    if not isinstance(pinned_ip, str) or not pinned_ip:
        raise ExternalOnboardingError("remote_dns_rebinding_blocked")
    if "%" in pinned_ip or _has_unsafe_text(pinned_ip):
        raise ExternalOnboardingError("remote_dns_rebinding_blocked")
    try:
        address = ipaddress.ip_address(pinned_ip)
    except ValueError:
        raise ExternalOnboardingError("remote_dns_rebinding_blocked") from None
    return _ensure_public_ips([address], "remote_dns_rebinding_blocked")[0]


def _git_clone_env(scheme: str = "https", *, pinned_ip=None, host=None) -> dict:
    env = dict(os.environ)
    for key in list(env):
        if (key in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
                or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))):
            env.pop(key, None)
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if os.name == "nt" else "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    })
    if scheme == "ssh":
        canonical_ip = _canonical_pinned_ip(pinned_ip)
        if not _valid_remote_host(host):
            raise ExternalOnboardingError("url_invalid")
        env["GIT_SSH_COMMAND"] = (
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ProxyCommand=none -o "
            + shlex.quote(f"HostName={canonical_ip}")
            + " -o " + shlex.quote(f"HostKeyAlias={host}"))
    return env


def _build_clone_command(parsed: dict, dest_dir: Path, pinned_ip: str) -> list[str]:
    command = ["git", "-c", "protocol.file.allow=never",
               "-c", "protocol.ext.allow=never",
               "-c", "credential.interactive=never"]
    if parsed["scheme"] == "https":
        command.extend([
            "-c", "http.followRedirects=false",
            "-c", f"http.curloptResolve={parsed['host']}:{parsed['port']}:{pinned_ip}",
        ])
    command.extend(["clone", "--", parsed["url"], str(dest_dir)])
    return command


def _run_clone(command: list[str], *, dest_parent: Path, env: dict,
               timeout_sec: int, runner) -> None:
    executor = runner or subprocess.run
    kwargs = {
        "capture_output": True, "text": True, "encoding": "utf-8",
        "errors": "replace", "timeout": timeout_sec, "check": False,
        "env": env, "cwd": str(dest_parent), "stdin": subprocess.DEVNULL,
    }
    try:
        result = executor(command, **kwargs)
    except (subprocess.TimeoutExpired, TimeoutError):
        raise ExternalOnboardingError("remote_clone_timeout") from None
    except Exception:
        raise ExternalOnboardingError("remote_clone_failed") from None
    returncode = getattr(result, "returncode", result if isinstance(result, int) else 0)
    if returncode not in (0, None):
        raise ExternalOnboardingError("remote_clone_failed")


def _cleanup_destination(dest_dir: Path) -> None:
    try:
        if dest_dir.is_dir() and not dest_dir.is_symlink():
            shutil.rmtree(dest_dir, ignore_errors=True)
        elif dest_dir.exists() or dest_dir.is_symlink():
            dest_dir.unlink()
    except OSError:
        pass


def _verify_cloned_repo(dest_dir: Path) -> None:
    if not dest_dir.is_dir() or not (dest_dir / ".git").exists():
        raise ExternalOnboardingError("remote_clone_failed")
    try:
        completed = subprocess.run(
            ["git", "-C", str(dest_dir), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=runtime_timeout("GIT_WORKTREE"), check=False, stdin=subprocess.DEVNULL, env=_git_clone_env())
    except (OSError, subprocess.TimeoutExpired):
        return
    if completed.returncode == 0 and completed.stdout.strip():
        raise ExternalOnboardingError("remote_clone_failed")


def import_remote_project(repo_url: str, *, dest_parent: Path | str,
                          dest_name: str | None = None, allowed_import_roots=(),
                          allowed_remote_hosts=(), registry_path=None,
                          timeout_sec: int = 120, runner=None,
                          dns_resolver=None) -> dict:
    """Clone allowlisted public remote into allowed root and auto-mount in observe mode."""
    parsed = _parse_remote_url(repo_url, allowed_remote_hosts)
    parent = _validate_import_parent(dest_parent, allowed_import_roots)
    name = _derive_dest_name(parsed, dest_name)
    dest_dir = parent / name
    if dest_dir.exists() or dest_dir.is_symlink():
        raise ExternalOnboardingError("import_dest_already_exists")
    try:
        reject_reparse_chain(dest_dir)
    except (OSError, ValueError):
        raise ExternalOnboardingError("import_dest_already_exists") from None
    initial = _resolve_remote_ips(
        parsed["host"], parsed["port"], dns_resolver, "remote_dns_failed")
    pinned_candidates = _ensure_public_ips(initial, "remote_private_ip_blocked")
    pinned_ip = pinned_candidates[0]
    rechecked = _resolve_remote_ips(
        parsed["host"], parsed["port"], dns_resolver, "remote_dns_rebinding_blocked")
    rechecked_public = _ensure_public_ips(rechecked, "remote_dns_rebinding_blocked")
    if pinned_ip not in rechecked_public:
        raise ExternalOnboardingError("remote_dns_rebinding_blocked")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ExternalOnboardingError("remote_clone_failed") from None
    command = _build_clone_command(parsed, dest_dir, pinned_ip)
    env = _git_clone_env(parsed["scheme"], pinned_ip=pinned_ip, host=parsed["host"])
    try:
        _run_clone(command, dest_parent=parent, env=env,
                   timeout_sec=timeout_sec, runner=runner)
        _verify_cloned_repo(dest_dir)
        receipt = onboard_external_project(
            dest_dir, mode="observe", registry_path=registry_path)
    except ExternalOnboardingError:
        _cleanup_destination(dest_dir)
        raise
    except Exception:
        _cleanup_destination(dest_dir)
        raise ExternalOnboardingError("remote_clone_failed") from None
    result = {
        "schema": REMOTE_IMPORT_RECEIPT_SCHEMA,
        "repo_url": parsed["url"],
        "host": parsed["host"],
        "pinned_ip": pinned_ip,
        "dest_dir": str(dest_dir),
        "credentials_handled_by_coop": False,
        "mount_mode": "observe",
        "receipt": receipt,
        "onboarding_receipt": receipt,
    }
    for key in ("project_id", "mode", "target_root", "config_path", "snapshot_path",
                "onboarding_status", "zero_tracked_tree_pollution",
                "dashboard_binding", "project_config", "inspection"):
        if key in receipt:
            result[key] = receipt[key]
    return result
