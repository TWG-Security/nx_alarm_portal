"""JSON shapes shared by the API and the SSE stream."""

import time
from datetime import timezone

from sqlalchemy import inspect

from app.models import Alarm, AlarmNote, AuditLog, Site
from app.services import arm_event, arming, mute
from app.services import profile as client_profile
from app.services.alarm_filter import LEVEL_NAMES


def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:  # SQLite drops the offset; values are always stored as UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _tenant_label(site) -> str:
    """The site's company name, if it's loaded (it's eager-loaded with every site query)."""
    if site is None or "tenant" in inspect(site).unloaded or site.tenant is None:
        return ""
    return site.tenant.label


def _clock_off_ms(a: Alarm) -> int:
    """How far ahead the camera stamped this event when ingest dated it on arrival instead (0 = it didn't)."""
    try:
        raw = int((a.raw or {}).get("timestampMs") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0
    return raw - a.event_ts_ms if raw - (a.event_ts_ms or 0) > 60_000 else 0


def alarm_dict(a: Alarm) -> dict:
    return {
        "id": a.id,
        "tenant_id": a.tenant_id,
        "tenant_name": _tenant_label(a.site),
        "site_id": a.site_id,
        "site_name": a.site.name if a.site else "",
        "site_address": a.site.address if a.site else "",
        "site_status": a.site.status if a.site else "",            # now: online / offline / auth_error / …
        "site_package": ((a.site.profile or {}).get("package", "") if a.site else ""),   # ground_response / monitoring_only
        "level": LEVEL_NAMES.get(a.priority, "warning"),
        "level_source": a.level_source,
        "event_type": a.event_type,
        "event_subtype": a.event_subtype,
        "category": a.category,
        "priority": a.priority,
        "caption": a.caption,
        "description": a.description,
        "source_name": a.source_name,
        "device_id": a.device_id,
        "has_snapshot": bool(a.device_id),
        "event_ts_ms": a.event_ts_ms,
        "camera_clock_off_ms": _clock_off_ms(a),
        "state": a.state,
        "muted": bool(a.muted) and a.priority > 1,
        "nx_ack_required": a.nx_ack_required,
        "received_at": _iso(a.received_at),
        "acked_at": _iso(a.acked_at),
        "acked_by": a.acked_by.label if a.acked_by else None,
        "ack_note": a.ack_note,
        "verdict": a.verdict or "",
        "verdict_by": a.verdict_by.label if a.verdict_by else None,
        "verdict_at": _iso(a.verdict_at),
        "nx_ack_result": a.nx_ack_result,
        "call_state": a.call_state or "",
        "call_ended_at": _iso(a.call_ended_at),
        "call_ended_by": a.call_ended_by.label if a.call_ended_by else None,
        "call_end_note": a.call_end_note or "",
        "call_id": a.call_id,
    }


def _model(s: Site) -> dict | None:
    from app.routers.site_models import public
    return public(s.model)


def site_dict(s: Site, open_counts: dict | None = None) -> dict:
    """open_counts: {priority: n} of unacknowledged alarms. Never includes credentials."""
    open_counts = open_counts or {}
    critical, alarm, warning = (open_counts.get(p, 0) for p in (1, 2, 3))
    monitoring = "tenant" in inspect(s).unloaded or s.tenant is None or s.tenant.monitoring
    if s.status in ("offline", "auth_error") or not s.enabled or not monitoring:
        marker = "offline"
    elif critical or alarm:
        marker = "alarm"
    elif warning:
        marker = "warn"
    else:
        marker = "ok"
    return {
        "id": s.id,
        "tenant_id": s.tenant_id,
        "tenant_name": _tenant_label(s),
        "name": s.name,
        "cloud_id": s.cloud_id,
        "host": s.host,
        "nx_user": s.nx_user,
        "address": s.address,
        "lat": s.lat,
        "lng": s.lng,
        "notes": s.notes,
        "enabled": s.enabled,
        "monitoring": monitoring,           # False: its company's monitoring is off (Companies page), nothing is watched
        "status": s.status,
        "status_detail": s.status_detail,
        "last_seen_at": _iso(s.last_seen_at),
        "nx_site_name": s.nx_site_name,
        "nx_version": s.nx_version,
        "camera_count": s.camera_count,
        "tunnel": {"id": s.tunnel.id, "name": s.tunnel.name, "kind": s.tunnel.kind} if s.tunnel_id and s.tunnel else None,
        "camera_places": s.camera_places or {},
        "model": _model(s),
        "open_critical": critical,
        "open_alarm": alarm,
        "open_warning": warning,
        "marker": marker,
        "timezone": s.timezone or "",
        "timezone_effective": arming.zone(s.timezone).key,
        "arm_schedule": (s.arm_schedule or {}).get("entries", []),
        "arming": arming.site_state(s, int(time.time() * 1000)).as_dict(),
        "arm_event": arm_event.config(s),
        "mute": mute.active(s.mute, int(time.time() * 1000)),
        "profile": client_profile.public(s.profile),
    }


def note_dict(n: AlarmNote) -> dict:
    return {"id": n.id, "alarm_id": n.alarm_id, "text": n.text, "by": n.user.label if n.user else "system",
            "at": _iso(n.created_at)}


def audit_dict(r: AuditLog) -> dict:
    return {
        "id": r.id,
        "ts": _iso(r.ts),
        "action": r.action,
        "user": r.user.label if r.user else "system",
        # Someone from another company acted here: TWG support. Shown so the company can see it.
        "support": bool(r.user and r.user.tenant_id != r.tenant_id),
        "tenant_id": r.tenant_id,
        "site_name": r.site.name if r.site else "",
        "site_id": r.site_id,
        "alarm_id": r.alarm_id,
        "ip": r.ip,
        "client": r.client or "",                   # ios | android | app | api | web | "" (models.AuditLog.client)
        "client_version": r.client_version or "",
        "detail": r.detail,
    }
