"""本地优先语音口述接入：清洗转写并写入私有账本，音频不上云。"""
from __future__ import annotations
from synodx.runtime.execution.process_env_policy import runtime_timeout
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
VOICE_INTAKE_SCHEMA = "voice-blurt-intake/1"
MAX_TRANSCRIPT_CHARS = 8000
MAX_AUDIO_BYTES = 10 * 1024 * 1024
ALLOWED_VOICE_SOURCES = ("keyboard_dictation", "browser_web_speech", "local_stt", "manual_transcript")
_LEDGER_LIMIT = 200
_AUDIO_SUFFIXES = {".webm", ".wav", ".ogg", ".mp3", ".m4a", ".flac", ".mp4"}
_LOCK_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_STATUS_BY_CODE = {"capability_missing": 501, "audio_too_large": 413}
_SPACE_RUN = re.compile(r"[ \t\f\v]+")
_DUP_PUNCT = re.compile(r"([。！？；，、!?;:])\1+")
_FILLER = re.compile(
    r"(^|[。！？；，、,.!?;:\n \t])[ \t]*(?:(?:就是说|那个|呃|嗯|啊)(?![\w])|(?:um|uh)(?![A-Za-z0-9_-])|like,)(?:[ \t]*[,，、])?",
    re.IGNORECASE,
)
_HINT = "local speech-to-text is unavailable; install whisper-cli, whisper, or faster_whisper; audio stays on this machine and is never uploaded"
class VoiceCapabilityError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, status_code: int | None = None) -> None:
        self.code = str(code)
        chosen = _STATUS_BY_CODE.get(self.code, 400) if status_code is None else status_code
        self.status_code = int(chosen)
        super().__init__(message or self.code)
def _lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))
    with _LOCK_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())
def _read_gitdir(git_file: Path) -> Path | None:
    try:
        line = git_file.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeError, IndexError):
        return None
    marker = "gitdir:"
    if not line.lower().startswith(marker):
        return None
    target = line[len(marker):].strip()
    if target == "":
        return None
    path = Path(target)
    if not path.is_absolute():
        path = git_file.parent / path
    return path.resolve()
def default_voice_ledger_path(project_root: Path) -> Path:
    root = Path(project_root)
    git_entry = root / ".git"
    tail = Path("synodx") / "mobile_sync" / "voice_intakes.json"
    if not git_entry.exists():
        return root / ".synodx" / "mobile_sync" / "voice_intakes.json"
    if git_entry.is_dir():
        return git_entry / tail
    resolved = _read_gitdir(git_entry)
    return (resolved if resolved is not None else git_entry) / tail
def _probe_cli(names: tuple[str, ...]) -> dict | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return {"name": name, "kind": "cli", "path_or_module": found}
    return None
def detect_local_stt_backends() -> dict:
    backends: list[dict] = []
    for names in (("whisper-cli", "whisper-cpp"), ("whisper",)):
        found = _probe_cli(names)
        if found is not None:
            backends.append(found)
    spec = importlib.util.find_spec("faster_whisper")
    if spec is not None:
        origin = spec.origin or "faster_whisper"
        backends.append({"name": "faster_whisper", "kind": "module", "path_or_module": origin})
    available = bool(backends)
    return {
        "available": available, "backends": backends, "local_only": True, "cloud_upload": False,
        "tiers": [
            {"tier": 1, "id": "keyboard_dictation", "requires_https": False},
            {"tier": 2, "id": "browser_web_speech", "requires_https": True},
            {"tier": 3, "id": "local_stt", "requires_https": True, "available": available},
        ],
    }
def _require_transcript(raw_transcript: object) -> str:
    if not isinstance(raw_transcript, str) or raw_transcript.strip() == "" or len(raw_transcript) > MAX_TRANSCRIPT_CHARS:
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    return raw_transcript
def _normalize_layout(text: str) -> str:
    flattened = text.replace("\r\n", "\n").replace("\r", "\n")
    collapsed = re.sub(r" *\n *", "\n", _SPACE_RUN.sub(" ", flattened))
    return _DUP_PUNCT.sub(r"\1", collapsed).strip()
def _strip_fillers(text: str) -> str:
    current = text
    for _ in range(len(text) + 1):
        updated = _FILLER.sub(r"\1", current)
        if updated == current:
            break
        current = updated
    return _normalize_layout(current)
def clean_oral_transcript(raw_transcript: str, *, locale: str = "zh-CN") -> dict:
    original = _require_transcript(raw_transcript)
    cleaned = _strip_fillers(_normalize_layout(original)) or original.strip()
    return {
        "raw_transcript": original, "cleaned_text": cleaned, "locale": locale,
        "changed": cleaned != original.strip(),
    }
def _validate_audio(audio_bytes: object, max_bytes: int) -> bytes:
    bad_payload = isinstance(audio_bytes, bool) or not isinstance(audio_bytes, bytes) or audio_bytes == b""
    bad_limit = isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1
    if bad_payload or bad_limit:
        raise VoiceCapabilityError("invalid_audio_payload", status_code=400)
    if len(audio_bytes) > max_bytes:
        raise VoiceCapabilityError("audio_too_large", status_code=413)
    return audio_bytes
def _lang(locale: object) -> str:
    text = locale.strip().lower().replace("_", "-") if isinstance(locale, str) else ""
    return text.split("-", 1)[0] or "zh"
def _run_cli(executable: str, backend_name: str, temp_path: str, locale: str) -> str:
    lang = _lang(locale)
    if backend_name in {"whisper-cli", "whisper-cpp"}:
        argv = [executable, "-f", temp_path, "-l", lang, "-nt"]
    else:
        argv = [executable, temp_path, "--language", lang, "--task", "transcribe", "--verbose", "False"]
    try:
        completed = subprocess.run(
            argv, check=False, capture_output=True, text=True,
            timeout=runtime_timeout("SPEECH"), stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VoiceCapabilityError("capability_missing", _HINT, status_code=501) from exc
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        raise VoiceCapabilityError("capability_missing", _HINT, status_code=501)
    return completed.stdout
def _run_faster_whisper(temp_path: str, locale: str) -> str:
    try:
        module = importlib.import_module("faster_whisper")
        model = module.WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
        segments, _info = model.transcribe(temp_path, language=_lang(locale))
        return "".join(segment.text for segment in segments)
    except VoiceCapabilityError:
        raise
    except Exception as exc:
        raise VoiceCapabilityError("capability_missing", _HINT, status_code=501) from exc
def _remove_file(name: str) -> None:
    try:
        os.unlink(name)
    except OSError:
        pass
def _suffix(filename: object) -> str:
    suffix = Path(filename).suffix.lower() if isinstance(filename, str) else ""
    return suffix if suffix in _AUDIO_SUFFIXES else ".webm"
def _invoke_local(name: str, locale: str, detected: dict) -> tuple[str, str]:
    backend = detected["backends"][0]
    if backend["name"] == "faster_whisper":
        transcript = _run_faster_whisper(name, locale)
    else:
        transcript = _run_cli(str(backend["path_or_module"]), str(backend["name"]), name, locale)
    return str(backend["name"]), transcript
def _transcribe_file(audio_bytes: bytes, filename: object, locale: str, runner, detected: dict) -> tuple[str, str]:
    fd, name = tempfile.mkstemp(prefix="voice-intake-", suffix=_suffix(filename))
    try:
        os.write(fd, audio_bytes)
        os.close(fd)
        fd = -1
        if runner is not None:
            picked = ("injected_runner", runner(name, locale))
        else:
            picked = _invoke_local(name, locale, detected)
    finally:
        if fd >= 0:
            os.close(fd)
        _remove_file(name)
    backend_name, transcript = picked
    if not isinstance(transcript, str) or transcript.strip() == "":
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    return backend_name, transcript
def transcribe_local_audio_bytes(
    audio_bytes: bytes, *, filename: str = "clip.webm", locale: str = "zh-CN",
    max_bytes: int = MAX_AUDIO_BYTES, runner=None,
) -> dict:
    payload = _validate_audio(audio_bytes, max_bytes)
    detected = detect_local_stt_backends()
    if runner is None and not detected["available"]:
        raise VoiceCapabilityError("capability_missing", _HINT, status_code=501)
    backend_name, transcript = _transcribe_file(payload, filename, locale, runner, detected)
    cleaned = clean_oral_transcript(transcript, locale=locale)
    return {
        "ok": True, "backend": backend_name, "local_only": True, "cloud_upload": False,
        "raw_transcript": cleaned["raw_transcript"], "cleaned_text": cleaned["cleaned_text"],
        "locale": locale,
    }
def _context_refs(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    refs: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise VoiceCapabilityError("invalid_voice_input", status_code=400)
        text = item.strip()
        if text:
            refs.append(text)
    return refs
def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    return value.strip() or None
def _build_record(cleaned: dict, source: str, actor_id: str, refs: list[str], help_id, backend) -> dict:
    created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "schema": VOICE_INTAKE_SCHEMA, "intake_id": "vi-" + uuid.uuid4().hex, "created_at": created_at,
        "source": source, "locale": cleaned["locale"], "actor_id": actor_id,
        "raw_transcript": cleaned["raw_transcript"], "cleaned_text": cleaned["cleaned_text"],
        "context_refs": refs, "target_help_id": help_id, "stt_backend": backend,
        "local_only": True, "cloud_upload": False,
    }
def _load_ledger(path: Path) -> dict:
    if not path.is_file():
        return {"schema": VOICE_INTAKE_SCHEMA, "intakes": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise VoiceCapabilityError("ledger_unreadable", status_code=500) from exc
    items = data.get("intakes") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise VoiceCapabilityError("ledger_unreadable", status_code=500)
    return {"schema": VOICE_INTAKE_SCHEMA, "intakes": [item for item in items if isinstance(item, dict)]}
def _replace_file(tmp_name: str, path: Path) -> None:
    for attempt in range(8):
        try:
            os.replace(tmp_name, path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.02 * (attempt + 1))
def _write_ledger(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    handle, tmp_name = tempfile.mkstemp(prefix=".voice-intakes-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_file(tmp_name, path)
    except Exception:
        _remove_file(tmp_name)
        raise
def _append_record(path: Path, record: dict) -> None:
    with _lock_for(path):
        payload = _load_ledger(path)
        payload["intakes"].append(record)
        if len(payload["intakes"]) > _LEDGER_LIMIT:
            payload["intakes"] = payload["intakes"][-_LEDGER_LIMIT:]
        _write_ledger(path, payload)
def _clamp_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    return min(100, max(1, limit))
def save_voice_blurt_intake(
    project_root: Path, *, raw_transcript: str, source: str = "keyboard_dictation",
    locale: str = "zh-CN", actor_id: str = "local-loopback", context_refs: object = (),
    target_help_id: str | None = None, stt_backend: str | None = None, ledger_path: Path | None = None,
) -> dict:
    if not isinstance(source, str) or source not in ALLOWED_VOICE_SOURCES:
        raise VoiceCapabilityError("invalid_voice_source", status_code=400)
    if not isinstance(locale, str) or locale.strip() == "" or not isinstance(actor_id, str) or actor_id.strip() == "":
        raise VoiceCapabilityError("invalid_voice_input", status_code=400)
    cleaned = clean_oral_transcript(raw_transcript, locale=locale)
    record = _build_record(
        cleaned, source, actor_id.strip(), _context_refs(context_refs),
        _optional_text(target_help_id), _optional_text(stt_backend),
    )
    chosen = Path(ledger_path) if ledger_path is not None else default_voice_ledger_path(project_root)
    _append_record(chosen, record)
    return record
def list_voice_blurt_intakes(project_root: Path, *, limit: int = 20, ledger_path: Path | None = None) -> list[dict]:
    path = Path(ledger_path) if ledger_path is not None else default_voice_ledger_path(project_root)
    with _lock_for(path):
        items = list(_load_ledger(path)["intakes"])
    items.reverse()
    return items[:_clamp_limit(limit)]
