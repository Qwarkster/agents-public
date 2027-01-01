"""Project-services control plane: allowlisted systemd unit status and actions.

The registry (``projects.<slug>.services`` in ``system/config/org.json``) is an
explicit allowlist of ``{id, label, unit}`` entries, optionally carrying the
``port`` the service listens on.  This module never accepts
an arbitrary unit or command: status and actions only address units registered
for the named project, on the local site, and only through ``systemctl`` argv
lists (no shell).  Office-owned projects are reported remote and are never
passed to ``systemctl`` from another site's host.

Public payloads expose only active/inactive/failed/unknown plus substate,
unit-file and load state; they never include environment values, unit-file
contents or arbitrary ``systemctl show`` metadata.
"""

from __future__ import annotations

import subprocess
import time
from datetime import datetime, timezone

from . import location
from .config import ConfigError, Org, ProjectConfig, Settings, validate_service_unit

ALLOWED_ACTIONS = ("start", "stop", "restart")
SHOW_PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState")
STATUS_TIMEOUT = 5.0
ACTION_TIMEOUT = 30.0


class ServiceError(ValueError):
    """A structured error safe to return to the panel."""

    def __init__(self, status: int, code: str, message: str, *, payload: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = {"error": message, "code": code, **(payload or {})}


class _Timeout(Exception):
    pass


class _Unavailable(Exception):
    pass


def local_site(settings: Settings) -> str:
    raw = settings.get("AGENTS_SITE")
    if raw and str(raw).strip():
        try:
            return location.normalize(str(raw))
        except location.LocationError:
            pass
    try:
        return location.load(settings).name
    except location.LocationError:
        return location.DEFAULT_LOCATION


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_runner(argv: list[str], timeout: float):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _run(runner, argv: list[str], timeout: float):
    try:
        if runner is None:
            return _default_runner(argv, timeout)
        return runner(argv, timeout)
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        raise _Timeout() from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise _Unavailable(str(exc)) from exc


def _parse_show(stdout: str | None) -> dict[str, str]:
    props: dict[str, str] = {}
    for raw in (stdout or "").splitlines():
        key, sep, value = raw.partition("=")
        key = key.strip()
        if sep and key in SHOW_PROPERTIES:
            props[key] = value.strip()
    return props


def _map_status(active: str | None) -> str:
    value = (active or "").strip().lower()
    if value == "active":
        return "active"
    if value == "failed":
        return "failed"
    if value in {"activating", "reloading", "refreshing"}:
        return "active"
    if value in {"inactive", "deactivating", "dead", "exit", "waiting"}:
        return "inactive"
    return "unknown"


def _query_unit(unit: str, runner, timeout: float) -> tuple[list[str] | None, dict[str, str], str | None]:
    """Read only the allowlisted properties for ``unit`` (user scope, then system)."""
    last_props: dict[str, str] = {}
    last_error: str | None = None
    for scope in (["systemctl", "--user"], ["systemctl"]):
        argv = [
            *scope, "show", unit, "--no-pager",
            f"--property={','.join(SHOW_PROPERTIES)}",
        ]
        try:
            completed = _run(runner, argv, timeout)
        except _Timeout:
            return None, last_props, "systemctl timed out"
        except _Unavailable:
            last_error = "systemctl unavailable"
            continue
        if getattr(completed, "returncode", 1) == 0:
            props = _parse_show(getattr(completed, "stdout", ""))
            if props.get("LoadState") == "not-found":
                last_props = props
                last_error = "unit not found"
                continue
            return scope, props, None
        props = _parse_show(getattr(completed, "stdout", ""))
        if props:
            last_props = props
        last_error = f"systemctl show exited {getattr(completed, 'returncode', 1)}"
    return None, last_props, last_error or "systemctl unavailable"


def _status_entry(service: dict[str, str], *, runner, detail: str | None = None,
                  controllable: bool = True) -> dict:
    props: dict[str, str] = {}
    error = detail
    if controllable:
        _scope, props, error = _query_unit(service["unit"], runner, STATUS_TIMEOUT)
    status = _map_status(props.get("ActiveState")) if props else "unknown"
    if status == "failed" and not error:
        error = "unit is failed"
    return {
        "id": service["id"],
        "label": service["label"],
        "unit": service["unit"],
        "status": status,
        "substate": props.get("SubState") or None,
        "unit_file": props.get("UnitFileState") or None,
        "load_state": props.get("LoadState") or None,
        "controllable": controllable,
        "detail": error,
    }


def _project_services(project: ProjectConfig, local: str, runner) -> dict:
    remote = bool(project.site and project.site.strip().lower() != local)
    reason = None
    if remote:
        reason = (
            f"project belongs to site '{project.site}'; services are not"
            f" controllable from site '{local}'"
        )
    services: list[dict] = []
    for raw in project.services:
        port = raw.get("port") if isinstance(raw, dict) else None
        if isinstance(port, bool) or not isinstance(port, int):
            port = None
        try:
            service = {
                "id": raw["id"],
                "label": raw["label"],
                "unit": validate_service_unit(raw.get("unit"), "unit"),
            }
        except (KeyError, TypeError, ConfigError) as exc:
            entry = {
                "id": str(raw.get("id") or ""),
                "label": str(raw.get("label") or ""),
                "unit": str(raw.get("unit") or ""),
                "status": "unknown",
                "substate": None,
                "unit_file": None,
                "load_state": None,
                "controllable": False,
                "detail": str(exc),
            }
            if port is not None:
                entry["port"] = port
            services.append(entry)
            continue
        if remote:
            entry = _status_entry(service, runner=runner, detail=reason, controllable=False)
        else:
            entry = _status_entry(service, runner=runner)
        if port is not None:
            entry["port"] = port
        services.append(entry)
    return {
        "project": project.slug,
        "site": project.site,
        "controllable": not remote,
        "reason": reason,
        "services": services,
    }


def status_payload(org: Org, settings: Settings, *, project: str | None = None,
                   runner=None) -> dict:
    """``GET /api/projects/services``: every project with its service statuses."""
    local = local_site(settings)
    chosen: list[str]
    if project:
        if project not in org.projects:
            raise ServiceError(404, "unknown_project", f"unknown project: {project}")
        chosen = [project]
    else:
        chosen = sorted(org.projects)
    projects = {
        slug: _project_services(org.projects[slug], local, runner)
        for slug in chosen
    }
    return {"site": local, "updated_at": _now_iso(), "projects": projects}


def _validate_action_payload(payload: object) -> tuple[str, str, str | None, str | None]:
    if not isinstance(payload, dict):
        raise ServiceError(400, "invalid_request", "JSON body must be an object")
    extra = sorted(set(payload) - {"project", "service", "unit", "action", "confirm"})
    if extra:
        raise ServiceError(
            400, "invalid_request", f"unknown field(s): {', '.join(extra)}"
        )
    project = payload.get("project")
    if not isinstance(project, str) or not project.strip():
        raise ServiceError(400, "invalid_request", "project is required")
    project = project.strip()
    action = payload.get("action")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        raise ServiceError(
            400, "invalid_action", "action must be one of start, stop, restart"
        )
    if payload.get("confirm") is not True:
        raise ServiceError(
            400, "confirmation_required", "confirm: true is required to act on a service"
        )
    raw_service = payload.get("service")
    raw_unit = payload.get("unit")
    if raw_service is not None and (not isinstance(raw_service, str) or not raw_service.strip()):
        raise ServiceError(400, "invalid_request", "service must be a non-empty string")
    if raw_unit is not None and (not isinstance(raw_unit, str) or not raw_unit.strip()):
        raise ServiceError(400, "invalid_request", "unit must be a non-empty string")
    service = raw_service.strip() if isinstance(raw_service, str) else None
    unit = raw_unit.strip() if isinstance(raw_unit, str) else None
    if service is None and unit is None:
        raise ServiceError(400, "invalid_request", "service or unit is required")
    return project, action, service, unit


def action_payload(org: Org, settings: Settings, payload: dict, *, runner=None) -> dict:
    """``POST /api/projects/services/action``: one allowlisted unit action."""
    project, action, service_id, requested_unit = _validate_action_payload(payload)
    config = org.projects.get(project)
    if config is None:
        raise ServiceError(404, "unknown_project", f"unknown project: {project}")
    local = local_site(settings)
    if config.site and config.site.strip().lower() != local:
        raise ServiceError(
            409,
            "remote_project",
            f"project '{project}' belongs to site '{config.site}' and is not"
            f" controllable from site '{local}'",
            payload={"project": project, "action": action, "site": local},
        )

    match: dict[str, str] | None = None
    for item in config.services:
        if service_id is not None and item.get("id") == service_id:
            if requested_unit is not None and item.get("unit") != requested_unit:
                raise ServiceError(
                    400, "invalid_request", "service and unit do not match"
                )
            match = item
            break
        if service_id is None and item.get("unit") == requested_unit:
            match = item
            break
    if match is None:
        target = service_id or requested_unit or ""
        raise ServiceError(
            400,
            "not_allowlisted",
            f"service or unit is not allowlisted for project '{project}': {target}",
            payload={"project": project, "action": action, "site": local},
        )
    try:
        unit = validate_service_unit(match.get("unit"), "unit")
        service = {"id": match["id"], "label": match["label"], "unit": unit}
    except (KeyError, TypeError, ConfigError) as exc:
        raise ServiceError(
            400, "not_allowlisted", f"invalid allowlist entry for project '{project}'"
        ) from exc

    common = {"project": project, "service": service, "action": action, "site": local}
    scope, props, query_error = _query_unit(unit, runner, STATUS_TIMEOUT)
    if scope is None:
        if props.get("LoadState") == "not-found" or query_error == "unit not found":
            raise ServiceError(
                409,
                "unit_not_found",
                f"unit '{unit}' is not installed on this host",
                payload={**common, "status": _status_entry(service, runner=runner, detail=query_error)},
            )
        if query_error == "systemctl timed out":
            raise ServiceError(
                504,
                "timeout",
                f"timed out checking service '{unit}'",
                payload=common,
            )
        raise ServiceError(
            503,
            "systemctl_unavailable",
            f"systemctl is unavailable for unit '{unit}'",
            payload=common,
        )

    argv = [*scope, action, unit]
    try:
        completed = _run(runner, argv, ACTION_TIMEOUT)
    except _Timeout:
        raise ServiceError(
            504,
            "timeout",
            f"systemctl {action} timed out for unit '{unit}'",
            payload=common,
        )
    except _Unavailable:
        raise ServiceError(
            503,
            "systemctl_unavailable",
            f"systemctl is unavailable for unit '{unit}'",
            payload=common,
        )
    fresh = _status_entry(service, runner=runner)
    result = {
        "ok": True,
        "result": "ok",
        **common,
        "status": fresh,
        "updated_at": _now_iso(),
    }
    returncode = getattr(completed, "returncode", 1)
    if returncode != 0:
        raise ServiceError(
            502,
            "action_failed",
            f"systemctl {action} failed for unit '{unit}' (exit {returncode})",
            payload={**result, "ok": False},
        )
    if fresh["status"] == "failed":
        raise ServiceError(
            409,
            "unit_failed",
            f"unit '{unit}' is failed after {action}",
            payload={**result, "ok": False},
        )
    return result
