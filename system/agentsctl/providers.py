"""Host-side provider service store and global active-provider switch.

Secrets live only in the host config directory (``~/.config/agents`` by default,
overridable with ``AGENTS_PROVIDER_STATE_DIR``), mode ``0600``, outside the
repository.  ``copilot.env`` remains the single effective provider config read
by systemd and the runner; the active switch rewrites only the six provider
keys there atomically, backs up the previous file outside the repo, and queues
the existing supervisor restart path.

Public payloads and API responses never include an API key: they expose only
``has_key``.  ``provider_lanes.allow`` and per-agent ``provider`` blocks are
never touched by this module.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import restart as restart_mod
from .config import Settings, _read_env_file

PROVIDER_TYPES = ("anthropic", "openai")
MANAGED_ENV_KEYS = (
    "COPILOT_PROVIDER_TYPE",
    "COPILOT_PROVIDER_BASE_URL",
    "COPILOT_MODEL",
    "COPILOT_PROVIDER_API_KEY",
    "COPILOT_PROVIDER_MAX_PROMPT_TOKENS",
    "COPILOT_PROVIDER_MAX_OUTPUT_TOKENS",
)
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@+\-]{1,200}$")
MAX_SERVICES = 50
# GET /models is unusable on these gateways; fall back to a messages probe.
MODELS_UNUSABLE_STATUSES = frozenset({404, 405, 406, 501})
MAX_BACKUPS = 50

DEEPSEEK_FALLBACK = {
    "name": "DeepSeek (direct)",
    "provider_type": "anthropic",
    "base_url": "https://api.deepseek.com/anthropic",
    "model": "deepseek-flash",
    "max_prompt_tokens": 840000,
    "max_output_tokens": 384000,
}
OPENSCALE_SEED = {
    "id": "openscale-unlimited",
    "name": "OpenScale Unlimited",
    "provider_type": "anthropic",
    "base_url": "https://api.openscale.so/anthropic",
    "model": "deepseek/deepseek-v4.1-flash",
    # OpenScale counts prompt + max_tokens against one 1,048,568 window, so
    # 664568 + 384000 is the largest prompt that can ride with the 384000 cap.
    "max_prompt_tokens": 664568,
    "max_output_tokens": 384000,
    "api_key": "",
}
DIRECT_ID = "deepseek-direct"


class ProviderError(ValueError):
    """A validation or state error safe to show to the panel human."""


# -- paths and private writes ------------------------------------------------
def state_dir(settings: Settings) -> Path:
    override = settings.get("AGENTS_PROVIDER_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".config" / "agents"


def store_path(settings: Settings) -> Path:
    return state_dir(settings) / "providers.json"


def backups_dir(settings: Settings) -> Path:
    return state_dir(settings) / "backups"


def env_path(settings: Settings) -> Path:
    return settings.home / "copilot.env"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    _ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_private_text(path: Path, text: str) -> None:
    _write_private_bytes(path, text.encode("utf-8"))


def _write_store(settings: Settings, store: dict) -> None:
    text = json.dumps(store, indent=2, ensure_ascii=False) + "\n"
    _write_private_text(store_path(settings), text)


@contextmanager
def _locked(settings: Settings):
    directory = state_dir(settings)
    _ensure_dir(directory)
    lock_path = directory / ".providers.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "r+", encoding="utf-8") as lock:
            fd = -1
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


# -- validation --------------------------------------------------------------
def _parse_int(value, field: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ProviderError(f"{field} must be a positive integer")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{field} must be a positive integer") from exc
    if number <= 0:
        raise ProviderError(f"{field} must be a positive integer")
    if number > 100_000_000:
        raise ProviderError(f"{field} is too large")
    return number


def _validate_model(model: object, field: str = "model") -> str:
    text = str(model or "").strip()
    if not text:
        raise ProviderError(f"{field} is required")
    if not MODEL_RE.fullmatch(text):
        raise ProviderError(
            f"{field} must be 1-200 characters of letters, digits, . _ : / @ + -"
        )
    return text


def _validate_base_url(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise ProviderError("base_url is required")
    if len(text) > 500 or any(ch.isspace() for ch in text):
        raise ProviderError("base_url must be a single URL without spaces")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ProviderError("base_url is not a valid URL") from exc
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ProviderError("base_url must be an http(s) URL with a host")
    return text


def _validate_key(key: object) -> str:
    text = str(key or "").strip()
    if not text:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ProviderError("api_key must not contain whitespace or control characters")
    if len(text) > 4096:
        raise ProviderError("api_key is too long")
    return text


def _clean_models(values, model: str) -> list[str]:
    out: list[str] = []
    if isinstance(values, list):
        for item in values:
            text = str(item or "").strip()
            if text and MODEL_RE.fullmatch(text) and text not in out:
                out.append(text)
    if model and model not in out:
        out.append(model)
    return out[:50]


def _clean_name(value: object) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ProviderError("name is required")
    if len(text) > 120:
        raise ProviderError("name must be at most 120 characters")
    return text


def _validate_service(service: dict) -> dict:
    service["name"] = _clean_name(service.get("name"))
    ptype = str(service.get("provider_type") or "").strip().lower()
    if ptype not in PROVIDER_TYPES:
        raise ProviderError("provider_type must be anthropic or openai")
    service["provider_type"] = ptype
    service["base_url"] = _validate_base_url(service.get("base_url"))
    service["model"] = _validate_model(service.get("model"))
    service["models"] = _clean_models(service.get("models"), service["model"])
    service["max_prompt_tokens"] = _parse_int(
        service.get("max_prompt_tokens"), "max_prompt_tokens"
    )
    service["max_output_tokens"] = _parse_int(
        service.get("max_output_tokens"), "max_output_tokens"
    )
    service["api_key"] = _validate_key(service.get("api_key"))
    return service


def _slug(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "service"
    candidate = base
    index = 2
    while candidate in taken:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


# -- store load/seed ---------------------------------------------------------
def _seed_store(settings: Settings) -> dict:
    raw = _read_env_file(env_path(settings))
    model = raw.get("COPILOT_MODEL") or DEEPSEEK_FALLBACK["model"]
    try:
        prompt = int(raw.get("COPILOT_PROVIDER_MAX_PROMPT_TOKENS") or DEEPSEEK_FALLBACK["max_prompt_tokens"])
    except ValueError:
        prompt = DEEPSEEK_FALLBACK["max_prompt_tokens"]
    try:
        output = int(raw.get("COPILOT_PROVIDER_MAX_OUTPUT_TOKENS") or DEEPSEEK_FALLBACK["max_output_tokens"])
    except ValueError:
        output = DEEPSEEK_FALLBACK["max_output_tokens"]
    direct = {
        "id": DIRECT_ID,
        "name": DEEPSEEK_FALLBACK["name"],
        "provider_type": raw.get("COPILOT_PROVIDER_TYPE") or DEEPSEEK_FALLBACK["provider_type"],
        "base_url": raw.get("COPILOT_PROVIDER_BASE_URL") or DEEPSEEK_FALLBACK["base_url"],
        "model": model,
        "models": _clean_models([DEEPSEEK_FALLBACK["model"]], model),
        "max_prompt_tokens": prompt,
        "max_output_tokens": output,
        "api_key": raw.get("COPILOT_PROVIDER_API_KEY") or "",
    }
    direct = _validate_service(direct)
    openscale = _validate_service(dict(OPENSCALE_SEED))
    return {
        "version": 1,
        "active": DIRECT_ID,
        "services": [direct, openscale],
        "backups": [],
    }


def _normalise_store(store: object, settings: Settings) -> dict:
    if not isinstance(store, dict) or not isinstance(store.get("services"), list):
        raise ProviderError("provider store is invalid; remove it to reseed")
    out_services: list[dict] = []
    seen: set[str] = set()
    for raw in store["services"]:
        if not isinstance(raw, dict):
            continue
        service = {
            "id": str(raw.get("id") or "").strip(),
            "name": raw.get("name"),
            "provider_type": raw.get("provider_type"),
            "base_url": raw.get("base_url"),
            "model": raw.get("model"),
            "models": raw.get("models"),
            "max_prompt_tokens": raw.get("max_prompt_tokens"),
            "max_output_tokens": raw.get("max_output_tokens"),
            "api_key": raw.get("api_key") or "",
        }
        if not service["id"]:
            service["id"] = _slug(str(raw.get("name") or "service"), seen)
        if service["id"] in seen:
            continue
        try:
            service = _validate_service(service)
        except ProviderError:
            continue
        seen.add(service["id"])
        out_services.append(service)
    if not out_services:
        return _seed_store(settings)
    active = str(store.get("active") or "")
    if active not in seen:
        active = DIRECT_ID if DIRECT_ID in seen else out_services[0]["id"]
    backups = []
    raw_backups = store.get("backups")
    if isinstance(raw_backups, list):
        for item in raw_backups[-MAX_BACKUPS:]:
            if isinstance(item, dict) and item.get("id") and item.get("file"):
                backups.append(item)
    return {
        "version": 1,
        "active": active,
        "services": out_services,
        "backups": backups,
    }


def _load_locked(settings: Settings) -> dict:
    path = store_path(settings)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProviderError("provider store could not be read") from exc
        return _normalise_store(data, settings)
    store = _seed_store(settings)
    _write_store(settings, store)
    return store


def _find(store: dict, service_id: str) -> dict | None:
    for service in store["services"]:
        if service["id"] == service_id:
            return service
    return None


# -- public views (never expose api_key) -------------------------------------
def _public_service(service: dict, active_id: str) -> dict:
    return {
        "id": service["id"],
        "name": service["name"],
        "provider_type": service["provider_type"],
        "base_url": service["base_url"],
        "model": service["model"],
        "models": list(service.get("models") or [service["model"]]),
        "max_prompt_tokens": service["max_prompt_tokens"],
        "max_output_tokens": service["max_output_tokens"],
        "has_key": bool(service.get("api_key")),
        "active": service["id"] == active_id,
    }


def _public_backup(backup: dict) -> dict:
    return {
        "id": backup.get("id", ""),
        "created_at": backup.get("created_at", ""),
        "label": backup.get("label", ""),
        "service_id": backup.get("service_id", ""),
    }


def _effective(settings: Settings) -> tuple[dict, dict[str, str]]:
    raw = _read_env_file(env_path(settings))
    key = raw.get("COPILOT_PROVIDER_API_KEY", "") or ""
    prompt = raw.get("COPILOT_PROVIDER_MAX_PROMPT_TOKENS")
    output = raw.get("COPILOT_PROVIDER_MAX_OUTPUT_TOKENS")
    effective = {
        "provider_type": raw.get("COPILOT_PROVIDER_TYPE", ""),
        "base_url": raw.get("COPILOT_PROVIDER_BASE_URL", ""),
        "model": raw.get("COPILOT_MODEL", ""),
        "max_prompt_tokens": int(prompt) if str(prompt or "").isdigit() else prompt,
        "max_output_tokens": int(output) if str(output or "").isdigit() else output,
        "has_key": bool(key.strip()),
    }
    return effective, raw


def _matches(service: dict | None, raw: dict[str, str]) -> bool:
    if service is None:
        return False
    env_key = (raw.get("COPILOT_PROVIDER_API_KEY") or "").strip()
    service_key = (service.get("api_key") or "").strip()
    return (
        str(raw.get("COPILOT_PROVIDER_TYPE", "")).strip() == service["provider_type"]
        and str(raw.get("COPILOT_PROVIDER_BASE_URL", "")).strip() == service["base_url"]
        and str(raw.get("COPILOT_MODEL", "")).strip() == service["model"]
        and str(raw.get("COPILOT_PROVIDER_MAX_PROMPT_TOKENS", "")).strip()
        == str(service["max_prompt_tokens"])
        and str(raw.get("COPILOT_PROVIDER_MAX_OUTPUT_TOKENS", "")).strip()
        == str(service["max_output_tokens"])
        and bool(env_key) == bool(service_key)
        and (not service_key or env_key == service_key)
    )


def _status_from_store(settings: Settings, store: dict) -> dict:
    active_id = store.get("active") or ""
    active = _find(store, active_id)
    effective, raw = _effective(settings)
    matches = _matches(active, raw)
    restart = restart_mod.pending_state(settings)
    if restart.get("queued"):
        state = "pending_restart"
    elif not matches:
        state = "apply_pending"
    else:
        state = "healthy"
    return {
        "active_id": active_id,
        "active": _public_service(active, active_id) if active else None,
        "effective": effective,
        "matches_active": matches,
        "restart_required": not matches,
        "restart_pending": restart,
        "state": state,
        "services": [
            _public_service(service, active_id) for service in store["services"]
        ],
        "backups": [
            _public_backup(backup)
            for backup in reversed(store.get("backups") or [])
        ],
        "provider_types": list(PROVIDER_TYPES),
    }


def status(settings: Settings) -> dict:
    with _locked(settings):
        store = _load_locked(settings)
    return _status_from_store(settings, store)


# -- service CRUD ------------------------------------------------------------
def save_service(settings: Settings, payload: dict, service_id: str | None = None) -> dict:
    if not isinstance(payload, dict):
        raise ProviderError("JSON body must be an object")
    with _locked(settings):
        store = _load_locked(settings)
        target_id = service_id or str(payload.get("id") or "").strip()
        existing = _find(store, target_id) if target_id else None
        if target_id and existing is None:
            raise LookupError(f"no service {target_id}")
        if existing is None:
            if len(store["services"]) >= MAX_SERVICES:
                raise ProviderError(f"at most {MAX_SERVICES} provider services are allowed")
            taken = {service["id"] for service in store["services"]}
            name = _clean_name(payload.get("name"))
            service = {"id": _slug(name, taken), "api_key": ""}
            store["services"].append(service)
        else:
            service = existing
        for field in (
            "name",
            "provider_type",
            "base_url",
            "model",
            "max_prompt_tokens",
            "max_output_tokens",
        ):
            if field in payload:
                service[field] = payload[field]
        if "models" in payload:
            models = payload.get("models")
            if isinstance(models, str):
                models = [part.strip() for part in models.split(",") if part.strip()]
            if models is not None and not isinstance(models, list):
                raise ProviderError("models must be a list or comma-separated text")
            service["models"] = models
        if payload.get("clear_key"):
            service["api_key"] = ""
        elif "api_key" in payload and isinstance(payload.get("api_key"), str):
            supplied = payload["api_key"].strip()
            if supplied:
                service["api_key"] = _validate_key(supplied)
        # Editing without a key preserves the stored key; saving a new model
        # also records it in the service's selectable model list.
        service = _validate_service(service)
        _write_store(settings, store)
        view = _public_service(service, store.get("active") or "")
        response = _status_from_store(settings, store)
        response["service"] = view
    return response


def delete_service(settings: Settings, service_id: str) -> dict:
    with _locked(settings):
        store = _load_locked(settings)
        service = _find(store, service_id)
        if service is None:
            raise LookupError(f"no service {service_id}")
        if store.get("active") == service_id:
            raise RuntimeError(
                "cannot remove the active service; switch the active provider first"
            )
        store["services"] = [
            item for item in store["services"] if item["id"] != service_id
        ]
        _write_store(settings, store)
        return _status_from_store(settings, store)


# -- copilot.env apply / backup / rollback -----------------------------------
def _render_env_bytes(existing_text: str, updates: dict[str, str]) -> str:
    lines = existing_text.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    managed = set(updates)
    for line in lines:
        match = re.match(r"^(?:export\s+)?([A-Z0-9_]+)=", line.strip())
        if match and match.group(1) in managed:
            name = match.group(1)
            if name not in seen:
                out.append(f"{name}={updates[name]}")
                seen.add(name)
            continue
        out.append(line)
    for name, value in updates.items():
        if name not in seen:
            out.append(f"{name}={value}")
    return "\n".join(out) + "\n"


def _apply_env(settings: Settings, service: dict, model: str) -> None:
    updates = {
        "COPILOT_PROVIDER_TYPE": service["provider_type"],
        "COPILOT_PROVIDER_BASE_URL": service["base_url"],
        "COPILOT_MODEL": model,
        "COPILOT_PROVIDER_API_KEY": service["api_key"],
        "COPILOT_PROVIDER_MAX_PROMPT_TOKENS": str(service["max_prompt_tokens"]),
        "COPILOT_PROVIDER_MAX_OUTPUT_TOKENS": str(service["max_output_tokens"]),
    }
    path = env_path(settings)
    existing = ""
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
    rendered = _render_env_bytes(existing, updates)
    _write_private_text(path, rendered)


def _backup_env(settings: Settings, store: dict, label: str) -> dict | None:
    path = env_path(settings)
    if not path.is_file():
        return None
    directory = backups_dir(settings)
    _ensure_dir(directory)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_id = f"{stamp}-{secrets.token_hex(3)}"
    filename = f"copilot.env.{backup_id}"
    target = directory / filename
    _write_private_bytes(target, path.read_bytes())
    record = {
        "id": backup_id,
        "file": filename,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "label": label,
        "service_id": store.get("active") or "",
    }
    backups = list(store.get("backups") or [])
    backups.append(record)
    store["backups"] = backups[-MAX_BACKUPS:]
    return record


def _match_service(store: dict, raw: dict[str, str]) -> str:
    for service in store["services"]:
        if _matches(service, raw):
            return service["id"]
    return ""


def _request_restart(settings: Settings, reason: str) -> None:
    restart_mod.request(settings, reason, by="web panel provider switch")


def activate(settings: Settings, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ProviderError("JSON body must be an object")
    service_id = str(payload.get("service_id") or payload.get("id") or "").strip()
    if not service_id:
        raise ProviderError("service_id is required")
    with _locked(settings):
        store = _load_locked(settings)
        service = _find(store, service_id)
        if service is None:
            raise LookupError(f"no service {service_id}")
        model = _validate_model(payload.get("model") or service.get("model"))
        if not (service.get("api_key") or "").strip():
            raise ProviderError(
                f"cannot activate {service['name']}: no API key is stored for this service"
            )
        if model != service["model"]:
            service["model"] = model
            service["models"] = _clean_models(service.get("models"), model)
        service = _validate_service(service)
        backup = _backup_env(settings, store, f"pre-activate-{service_id}")
        _apply_env(settings, service, model)
        store["active"] = service_id
        _write_store(settings, store)
        _request_restart(settings, f"provider switch: {service['name']} ({model})")
    response = _status_from_store(settings, store)
    response["applied"] = True
    response["backup"] = _public_backup(backup) if backup else None
    return response


def rollback(settings: Settings, payload: dict | None = None) -> dict:
    payload = payload or {}
    if not isinstance(payload, dict):
        raise ProviderError("JSON body must be an object")
    backup_id = str(payload.get("backup_id") or "").strip()
    with _locked(settings):
        store = _load_locked(settings)
        backups = list(store.get("backups") or [])
        if not backups:
            raise ProviderError("no provider rollback backup is available")
        if backup_id:
            record = next((b for b in backups if b.get("id") == backup_id), None)
            if record is None:
                raise LookupError(f"no backup {backup_id}")
        else:
            record = backups[-1]
        source = backups_dir(settings) / str(record.get("file") or "")
        if not source.is_file():
            raise ProviderError("the rollback backup file is missing")
        data = source.read_bytes()
        _write_private_bytes(env_path(settings), data)
        try:
            restored_raw = _parse_env_text(data.decode("utf-8"))
        except UnicodeDecodeError:
            restored_raw = {}
        matched = _match_service(store, restored_raw)
        if matched:
            store["active"] = matched
        elif record.get("service_id") and _find(store, record["service_id"]):
            store["active"] = record["service_id"]
        _write_store(settings, store)
        _request_restart(settings, f"provider rollback to {record.get('id')}")
    response = _status_from_store(settings, store)
    response["rolled_back"] = True
    response["backup"] = _public_backup(record)
    return response


def _parse_env_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


# -- best-effort connection test --------------------------------------------
def _open(request: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(request, timeout=timeout)


def _sanitize(text: object, secret: str) -> str:
    value = str(text or "")
    if secret:
        value = value.replace(secret, "[redacted]")
    value = " ".join(value.split())
    return value[:240]


def _models_url(service: dict) -> str:
    base = service["base_url"].rstrip("/")
    if service["provider_type"] == "anthropic":
        if base.endswith("/anthropic"):
            return base[: -len("/anthropic")] + "/v1/models"
        if base.endswith("/v1"):
            return base + "/models"
        return base + "/v1/models"
    if base.endswith("/v1"):
        return base + "/models"
    return base + "/v1/models"


def _messages_url(service: dict) -> str:
    base = service["base_url"].rstrip("/")
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def _probe_headers(service: dict, key: str, *, json_body: bool = False) -> dict:
    if service["provider_type"] == "anthropic":
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "accept": "application/json",
        }
    else:
        headers = {"Authorization": f"Bearer {key}", "accept": "application/json"}
    if json_body:
        headers["content-type"] = "application/json"
    return headers


def _send_probe(request, *, timeout: float, opener=None) -> tuple:
    """One probe request; return (ok, status, body, detail)."""
    call = opener or _open
    status_code = None
    body = b""
    try:
        response = call(request, timeout=timeout)
        try:
            status_code = int(getattr(response, "status", None) or response.getcode())
            body = response.read(4096) or b""
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
        return 200 <= status_code < 300, status_code, body, f"HTTP {status_code}"
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
        try:
            body = exc.read(2048) or b""
        except Exception:
            body = b""
        return False, status_code, body, f"HTTP {status_code}"
    except Exception as exc:  # best-effort probe: report a short sanitized reason
        return False, None, b"", f"{type(exc).__name__}: {exc}"


def _messages_request(service: dict, key: str) -> urllib.request.Request:
    """Smallest real completion: the probe for gateways that 406 GET /models."""
    payload = {
        "model": service["model"],
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }
    return urllib.request.Request(
        _messages_url(service),
        data=json.dumps(payload).encode("utf-8"),
        headers=_probe_headers(service, key, json_body=True),
        method="POST",
    )


def test_service(
    settings: Settings,
    service_id: str,
    *,
    timeout: float = 10.0,
    opener=None,
) -> dict:
    if not service_id:
        raise ProviderError("service_id is required")
    with _locked(settings):
        store = _load_locked(settings)
        service = _find(store, service_id)
    if service is None:
        raise LookupError(f"no service {service_id}")
    key = (service.get("api_key") or "").strip()
    if not key:
        raise ProviderError("no API key is stored for this service")
    url = _models_url(service)
    request = urllib.request.Request(
        url, headers=_probe_headers(service, key), method="GET"
    )
    ok, status_code, body, detail = _send_probe(
        request, timeout=timeout, opener=opener
    )
    probe = "models"
    if (
        not ok
        and status_code in MODELS_UNUSABLE_STATUSES
        and service["provider_type"] == "anthropic"
    ):
        # Some Anthropic-compatible gateways serve /models as an HTML route only
        # (OpenScale answers 406 "Only HTML requests are supported here"), so a
        # 406 there is not a key or connection failure. A one-token
        # /v1/messages POST is the real check.
        url = _messages_url(service)
        msg_ok, msg_status, msg_body, msg_detail = _send_probe(
            _messages_request(service, key), timeout=timeout, opener=opener
        )
        detail = f"GET /v1/models {detail}; POST /v1/messages {msg_detail}"
        probe = "messages"
        ok, status_code, body = msg_ok, msg_status, msg_body
    models_count = None
    if body:
        try:
            parsed = json.loads(body.decode("utf-8", "replace"))
            items = parsed.get("data") if isinstance(parsed, dict) else None
            if not isinstance(items, list) and isinstance(parsed, dict):
                items = parsed.get("models")
            if isinstance(items, list):
                models_count = len(items)
        except (json.JSONDecodeError, TypeError):
            pass
    return {
        "ok": ok,
        "status": status_code,
        "detail": _sanitize(detail, key),
        "url": _sanitize(url, key),
        "provider_type": service["provider_type"],
        "probe": probe,
        "models_count": models_count,
    }
