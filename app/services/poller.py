"""Per-site event-log pollers.

Each enabled site gets one asyncio task that reads new NX event-log rows every few
seconds, turns qualifying rows into Alarm records, and pushes them onto the bus.
A failing site backs off on its own; it never blocks the others.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.config import get_settings
from app.db import sessionmaker
from app.models import Alarm, Site, Tenant, monitored_tenants
from app.nx.client import NXClient
from app.services import arming, mute
from app.services.alarm_filter import DEFAULT_POLICY, Policy, classify, rule_tag
from app.services.bus import bus
from app.services.nx_events import event_key, summarize
from app.services.serialize import alarm_dict
from app.services.sites import describe_http_error, site_client

log = logging.getLogger("portal.poller")


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class SiteRuntime:
    site_id: int
    tenant_id: int
    client: NXClient
    device_names: dict[str, str] = field(default_factory=dict)
    user_names: dict[str, str] = field(default_factory=dict)
    rule_levels: dict[str, str] = field(default_factory=dict)   # NX rule id -> level from its #tag
    rule_always: set[str] = field(default_factory=set)          # NX rule ids tagged #24h (raise even when disarmed)
    rule_delays: list[dict] = field(default_factory=list)       # alarm rules whose "Interval of action" holds repeats back
    rule_ids: set[str] = field(default_factory=set)
    rules: list[dict] = field(default_factory=list)                # the last rule list read from NX (for the rules view)
    rules_read_at: float | None = None                              # when (epoch s)
    rules_refreshed: float = 0.0
    rules_forbidden: bool = False
    devices_refreshed: float = 0.0
    failing_since: float | None = None
    task: asyncio.Task | None = None
    push_task: asyncio.Task | None = None
    push_connected: bool = False
    ingest_lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # push and poll never ingest at once
    arm_rules: dict = field(default_factory=dict)       # NX rules tagged #arm, switched with arming (app/services/arm_rules.py)
    arm_kick: asyncio.Event = field(default_factory=asyncio.Event)
    arm_task: asyncio.Task | None = None


FUTURE_SKEW_MS = 60_000             # an event stamped further ahead than this is dated when it reached us
_clock_warned: dict[tuple[int, str], float] = {}


def _clock_off(site: Site, info: dict, now: int) -> None:
    """A camera stamped the event in the future (its clock is wrong; NX passes camera time through for
    camera-side analytics). Date it when it arrived: clips, arming and the queue all go by event time, and
    a clip asked for "tomorrow" waits forever. The raw row keeps the camera's time."""
    ahead = info["event_ts_ms"] - now
    info["event_ts_ms"] = now
    k = (site.id, info["device_id"])
    if time.monotonic() - _clock_warned.get(k, -1e9) > 3600:
        _clock_warned[k] = time.monotonic()
        log.warning("site %s camera %s (%s) stamps events %.0f s ahead: dated on arrival; check its clock / NTP",
                    site.id, info["source_name"], info["device_id"], ahead / 1000)


async def ingest(db: AsyncSession, site: Site, rows: list[dict], device_names: dict[str, str],
                 user_names: dict[str, str] | None = None, policy: Policy = DEFAULT_POLICY,
                 rule_levels: dict[str, str] | None = None, always_armed: set[str] | None = None,
                 now: int | None = None, known_rules: set[str] | None = None) -> list[Alarm]:
    """Store qualifying rows as alarms. Returns the alarms to raise now: new ones, plus any
    promoted from "disarmed" by a #24h rule. Security events at a disarmed site are stored
    with state "disarmed" and not returned (see app/services/arming.py)."""
    candidates: dict[str, tuple[dict, object]] = {}
    always: set[str] = set()       # event keys that some #24h rule fired on
    acks = lambda r: bool((r.get("actionData") or {}).get("acknowledge"))  # noqa: E731
    from app.services.arm_event import is_echo
    for row in rows:
        if is_echo(site, row):                 # the portal's own "Site armed / disarmed" message to NX, logged back
            continue
        c = classify(row, policy, site.alarm_types, rule_levels, known_rules)
        if not c.is_alarm:
            continue
        key = event_key(row)
        if always_armed and (row.get("ruleId") or "").strip("{}") in always_armed:
            always.add(key)
        prev = candidates.get(key)
        # Several rules can fire for one event: keep the loudest; on a tie, the one NX can acknowledge.
        if prev is None or (c.priority, not acks(row)) < (prev[1].priority, not acks(prev[0])):
            candidates[key] = (row, c)
    if not candidates:
        return []

    existing = {
        a.event_key: a
        for a in (await db.scalars(
            select(Alarm).where(Alarm.site_id == site.id, Alarm.event_key.in_(list(candidates)))
        )).all()
    }

    now = now_ms() if now is None else now
    created: list[Alarm] = []
    upgraded: list[Alarm] = []
    promoted: list[Alarm] = []
    for key, (row, c) in candidates.items():
        info = summarize(row, device_names, user_names)
        prior = existing.get(key)
        if prior is not None:
            if prior.state == "disarmed" and key in always:
                # NX pushes one row per rule: the #24h rule's row can land after another rule's
                # row already stored the event as "disarmed". Raise it now.
                prior.state, prior.priority, prior.level_source = "new", c.priority, c.source
                if info["nx_ack_required"]:
                    prior.nx_ack_required = True
                    prior.nx_action_id = info["nx_action_id"]
                    prior.nx_action_server_id = info["nx_action_server_id"]
                promoted.append(prior)
                continue
            if prior.state != "new":
                continue
            changed = False
            if info["nx_ack_required"] and not prior.nx_ack_required:
                prior.nx_ack_required = True
                prior.nx_action_id = info["nx_action_id"]
                prior.nx_action_server_id = info["nx_action_server_id"]
            if c.priority < prior.priority:
                prior.priority, prior.level_source = c.priority, c.source
                changed = True
            if changed:
                upgraded.append(prior)
            continue
        if info["event_ts_ms"] > now + FUTURE_SKEW_MS:
            _clock_off(site, info, now)
        suppressed = (c.category == "security" and key not in always
                      and not arming.armed_for_event(site, info["event_ts_ms"], now))
        silent = (not suppressed and mute.applies(c.priority, c.category)
                  and mute.is_muted(site.mute, info["device_id"], now))
        alarm = Alarm(tenant_id=site.tenant_id, site_id=site.id, event_key=key, state="disarmed" if suppressed else "new",
                      category=c.category, priority=c.priority, level_source=c.source, raw=row, muted=silent, **info)
        alarm.site = site
        db.add(alarm)
        created.append(alarm)
    if created:
        await db.flush()
        for a in created:
            extra = {"site_disarmed": True} if a.state == "disarmed" else {"muted": True} if a.muted else {}
            audit(db, site.tenant_id, "alarm.received", site_id=site.id, alarm_id=a.id,
                  event_type=a.event_type, caption=a.caption, priority=a.priority, **extra)
    for a in promoted:
        audit(db, site.tenant_id, "alarm.raised", site_id=site.id, alarm_id=a.id, reason="#24h rule while disarmed")
    for a in upgraded:
        bus.publish(site.tenant_id, "alarm.updated", alarm_dict(a))
    # An active call at this site takes the new alarms in (services/calls.py join_active_call).
    from app.services import calls
    raised = await calls.join_active_call(db, site.id, site.tenant_id, [a for a in created if a.state == "new"])
    return raised + promoted


_SCOPE_IGNORE = {"type", "omitLogging"}


def _covers(c: dict, r: dict) -> bool:
    """Does rule event filter c match at least every event rule event filter r matches?"""
    if c.get("type") != r.get("type"):
        return False
    for k, cv in c.items():
        if k in _SCOPE_IGNORE:
            continue
        rv = r.get(k)
        if isinstance(cv, dict) and ("acceptAll" in cv or "ids" in cv):        # devices / users
            if cv.get("acceptAll"):
                continue
            if not isinstance(rv, dict) or rv.get("acceptAll") or not set(rv.get("ids") or []) <= set(cv.get("ids") or []):
                return False
        elif isinstance(cv, dict) and "checkType" in cv:                         # caption/description filters
            if cv.get("value") and (not isinstance(rv, dict) or rv != cv):
                return False
        elif cv not in (None, "", [], {}) and cv != rv:                          # eventTypeId, triggerId, state...
            return False
    return True


def _rule_label(r: dict) -> str:
    from app.services.alarm_filter import EVENT_TYPES
    ev = r.get("event") or {}
    t = ev.get("type", "")
    if (r.get("comment") or "").strip():
        return r["comment"].strip()
    label = re.sub(r"\s*\([^)]*\)$", "", EVENT_TYPES.get(t, (t,))[0])     # drop a trailing explanation
    bits = [ev.get("triggerName") or "", (ev.get("eventTypeId") or ev.get("objectTypeId") or "").rsplit(".", 2)[-1]]
    ids = (ev.get("devices") or {}).get("ids") or []
    if ids:
        bits.append(f"{len(ids)} camera{'s' if len(ids) > 1 else ''}")
    extra = ", ".join(b for b in bits if b)
    return f"{label} ({extra})" if extra else label


_LEVEL_ORDER = {"critical": 0, "alarm": 1, "warning": 2, "ignore": 3, "off": 4}


def describe_rules(rules: list[dict], policy: Policy, site_override: dict | None = None) -> list[dict]:
    """The NX rules the portal read, as the map's "NX rules" list shows them: what each one does in the portal
    (level, or ignored and why), its #tags, and an Interval of action that delays repeats."""
    from app.services.alarm_filter import EVENT_TYPES, category_of
    out = []
    for r in rules:
        ev, act = r.get("event") or {}, r.get("action") or {}
        comment = (r.get("comment") or "").strip()
        t, tag = ev.get("type", ""), rule_tag(comment)
        enabled = r.get("enabled") is not False
        if not enabled:
            level, why = "off", "Disabled in NX"
        elif tag == "ignore":
            level, why = "ignore", "#ignore tag"
        elif tag:
            level, why = tag, f"#{tag} tag"
        elif policy.tagged_only:
            level, why = "ignore", "No #critical / #alarm / #warning tag (tagged rules only)"
        elif policy.force_ack_critical and act.get("acknowledge"):
            level, why = "critical", "Force acknowledgement"
        else:
            level = policy.level_for(t, site_override)
            why = "this site's setting" if site_override and t in site_override else (
                "Settings → Alarm levels" if t in policy.levels else "event type default")
        interval = int(act.get("intervalS") or 0)
        from app.services.rule_edit import has_secrets
        out.append({"id": (r.get("id") or "").strip("{}"), "name": _rule_label(r), "comment": comment,
                    "action_has_login": has_secrets(act),
                    "event_type": t, "event_label": EVENT_TYPES.get(t, (t,))[0], "category": category_of(t),
                    "action": act.get("type", ""), "enabled": enabled, "tag": tag, "always": arming.rule_always_armed(comment),
                    "arm": arming.rule_follows_arming(comment),
                    "level": level, "why": why, "interval_s": interval,
                    "delayed": interval > 0 and level not in ("ignore", "off")})
    return sorted(out, key=lambda x: (_LEVEL_ORDER.get(x["level"], 9), x["category"] != "security", x["name"].lower()))


def rule_delays(rules: list[dict], policy: Policy, site_override: dict | None = None) -> list[dict]:
    """Events that reach the portal late because of NX's "Interval of action".

    NX logs each rule separately and merges repeat events inside a rule's interval into one
    row written when the interval ends. So a repeat reaches us as soon as the quickest rule
    covering that event logs it: the delay is the smallest interval among the enabled rules
    whose filter covers it. The first event always comes through immediately. One entry per
    distinct event filter, with that effective delay.
    """
    from app.services.alarm_filter import category_of
    enabled = [r for r in rules if r.get("enabled") is not False]
    seen, out = set(), []
    for r in enabled:
        ev = r.get("event") or {}
        own = int((r.get("action") or {}).get("intervalS") or 0)
        if own <= 0:
            continue
        key = json.dumps(ev, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        delay = min(int((c.get("action") or {}).get("intervalS") or 0)
                    for c in enabled if _covers(c.get("event") or {}, ev))
        if delay <= 0:
            continue
        level = rule_tag(r.get("comment")) or policy.level_for(ev.get("type", ""), site_override)
        if level == "ignore":
            continue
        out.append({"id": (r.get("id") or "").strip("{}"), "name": _rule_label(r), "event_type": ev.get("type", ""),
                    "category": category_of(ev.get("type", "")), "interval_s": delay, "level": level})
    return sorted(out, key=lambda d: (d["category"] != "security", -d["interval_s"], d["name"]))


class PollerManager:
    def __init__(self) -> None:
        self._rt: dict[int, SiteRuntime] = {}

    # --- client access (also used by ack + media routes) -------------------
    def client_for(self, site: Site) -> NXClient:
        rt = self._rt.get(site.id)
        if rt is None:
            rt = self._runtime(site)
        return rt.client

    def _runtime(self, site: Site) -> SiteRuntime:
        client = site_client(site)
        rt = SiteRuntime(site.id, site.tenant_id, client)
        self._rt[site.id] = rt
        return rt

    # --- lifecycle ----------------------------------------------------------
    async def start_all(self) -> None:
        async with sessionmaker()() as db:
            sites = (await db.scalars(
                select(Site).where(Site.enabled.is_(True), Site.archived_at.is_(None), Site.tenant_id.in_(monitored_tenants()))
            )).all()
        for s in sites:
            self.start(s)
        log.info("started %d site pollers", len(sites))

    def start(self, site: Site) -> None:
        settings = get_settings()
        if not settings.start_pollers or not site.monitored:
            return
        rt = self._rt.get(site.id) or self._runtime(site)
        if rt.task is None or rt.task.done():
            rt.task = asyncio.create_task(self._run(rt), name=f"poller-site-{site.id}")
        if settings.push_enabled and (rt.push_task is None or rt.push_task.done()):
            from app.services.push import run_push  # late import: push uses this module
            rt.push_task = asyncio.create_task(run_push(self, rt), name=f"push-site-{site.id}")
        if rt.arm_task is None or rt.arm_task.done():
            from app.services import arm_rules
            rt.arm_task = asyncio.create_task(arm_rules.run(self, rt), name=f"arm-rules-site-{site.id}")

    def kick_arm_rules(self, site_id: int) -> None:
        """The site armed or disarmed: switch its NX rules tagged #arm now (app/services/arm_rules.py)."""
        rt = self._rt.get(site_id)
        if rt is not None:
            rt.arm_kick.set()

    def device_names(self, site_id: int) -> dict[str, str]:
        """{device id: name} from the last device refresh (empty until the site's first poll)."""
        rt = self._rt.get(site_id)
        return dict(rt.device_names) if rt else {}

    def rule_info(self, site_id: int) -> dict:
        """For the Sites/map pages: can we read the site's NX rules, and which alarm rules delay repeats."""
        rt = self._rt.get(site_id)
        if rt is None or not rt.rules_refreshed:
            return {"rules_readable": None, "rule_delays": [], "system_delays": {"count": 0, "max_s": 0},
                    "arm_rules": rt.arm_rules or None if rt else None}
        sec = [d for d in rt.rule_delays if d["category"] == "security"]
        system = [d for d in rt.rule_delays if d["category"] != "security"]
        return {"rules_readable": not rt.rules_forbidden, "rule_delays": sec, "arm_rules": rt.arm_rules or None,
                "system_delays": {"count": len(system), "max_s": max((d["interval_s"] for d in system), default=0),
                                  "worst": max(system, key=lambda d: d["interval_s"])["name"] if system else ""}}

    def rules_view(self, site, policy: Policy) -> dict:
        """What the portal knows of a site's NX rules right now (no NX call)."""
        rt = self._rt.get(site.id)
        if rt is None:
            return {"readable": None, "read_at": None, "tagged_only": policy.tagged_only, "rules": []}
        return {"readable": not rt.rules_forbidden if rt.rules_read_at or rt.rules_forbidden else None,
                "read_at": rt.rules_read_at, "tagged_only": policy.tagged_only,
                "rules": describe_rules(rt.rules, policy, site.alarm_types)}

    def rules_raw(self, site_id: int) -> list[dict]:
        rt = self._rt.get(site_id)
        return list(rt.rules) if rt else []

    async def check_now(self, site_id: int) -> str:
        """The site's "Check now": re-read its cameras, users and NX rules and poll its events right away, instead of
        waiting for the next refresh. Returns "" or what went wrong (the regular loop keeps running either way)."""
        rt = self._rt.get(site_id)
        if rt is None:
            return "This site isn't being monitored (disabled or archived)"
        rt.devices_refreshed = 0.0
        rt.rules_refreshed = 0.0
        try:
            await self.poll_once(rt)
        except Exception as e:  # noqa: BLE001 - reported to the operator; the loop handles the site's status
            return f"{type(e).__name__}: {e}"[:300]
        return ""

    def push_state(self, site_id: int) -> bool | None:
        rt = self._rt.get(site_id)
        return rt.push_connected if rt and rt.push_task else None

    async def stop(self, site_id: int) -> None:
        rt = self._rt.pop(site_id, None)
        if rt is None:
            return
        for task in (rt.task, rt.push_task, rt.arm_task):
            if task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        await rt.client.close()

    async def reconnect_tunnel(self, tunnel_id: int) -> None:
        """A site VPN connection (app/tunnels.py) just came up: its sites that are offline or whose live push is down
        reconnect now (a restart polls at once), not at their next retry."""
        async with sessionmaker()() as db:
            sites = (await db.scalars(select(Site).where(Site.tunnel_id == tunnel_id, Site.enabled.is_(True),
                                                         Site.archived_at.is_(None), Site.tenant_id.in_(monitored_tenants())))).all()
        for site in sites:
            if not self.push_state(site.id) or site.status != "online":
                log.info("site %s: its VPN connection is up, reconnecting now", site.id)
                await self.restart(site)

    async def restart(self, site: Site) -> None:
        await self.stop(site.id)
        if site.monitored:
            self.start(site)

    async def shutdown(self) -> None:
        for site_id in list(self._rt):
            await self.stop(site_id)

    # --- loop ---------------------------------------------------------------
    async def _run(self, rt: SiteRuntime) -> None:
        settings = get_settings()
        delay = settings.poll_interval_s
        while True:
            try:
                await self.poll_once(rt)
                delay = self.poll_delay(rt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                err = describe_http_error(exc)
                now = time.monotonic()
                rt.failing_since = rt.failing_since or now
                failing_for = now - rt.failing_since
                log.warning("site %s poll failed (%.0fs): %s", rt.site_id, failing_for, err)
                # Bad credentials show at once; transient errors only after offline_after_s.
                if err.status == "auth_error" or failing_for >= settings.offline_after_s:
                    await self._set_status(rt, err.status, str(err))
                    delay = min(max(delay * 2, settings.poll_interval_s), settings.poll_max_backoff_s)
                else:
                    delay = settings.poll_retry_s      # don't lose a whole cycle to a one-off relay error
            await asyncio.sleep(delay)

    @staticmethod
    def poll_delay(rt: SiteRuntime) -> float:
        """Push delivers in ~0.1 s; while it isn't connected, polling carries the load at 1 s."""
        s = get_settings()
        if s.push_enabled and not rt.push_connected:
            return min(s.poll_interval_s, s.poll_no_push_s)
        return s.poll_interval_s

    async def poll_once(self, rt: SiteRuntime) -> list[Alarm]:
        settings = get_settings()
        async with sessionmaker()() as db:
            site = await db.get(Site, rt.site_id)
            if site is None or not site.monitored:
                return []

            if time.monotonic() - rt.devices_refreshed > settings.device_refresh_s:
                devices = await rt.client.list_devices() or []
                rt.device_names = {(d.get("id") or "").strip("{}"): d.get("name", "") for d in devices}
                site.camera_count = sum(1 for d in devices if (d.get("deviceType") or "Camera").lower() != "server")
                try:  # user names label soft triggers ("pressed by ..."); needs user-list rights, so optional
                    users = await rt.client.list_users() or []
                    rt.user_names = {(u.get("id") or "").strip("{}"): u.get("fullName") or u.get("name", "") for u in users}
                except Exception:  # noqa: BLE001
                    pass
                rt.devices_refreshed = time.monotonic()
            tenant = await db.get(Tenant, site.tenant_id)
            policy = Policy.from_settings(tenant.settings if tenant else None)
            relevelled = await self._refresh_rules(rt, db, site, policy)

            # The cursor never runs ahead of our clock. Cameras at 2 Rothmere Dr stamped some events a day ahead
            # (2026-10-24..25) and pushed it 23 h into the future, so this backstop asked NX for "tomorrow" and
            # would have missed every normal event until then. Rows stamped ahead are re-read (deduped) instead.
            t_now = now_ms()
            cursor = min(site.event_cursor_ms or (t_now - settings.initial_lookback_ms), t_now)
            rows = await rt.client.get_events(limit=500, from_ms=max(1, cursor - settings.poll_overlap_ms),
                                              descending=False) or []
            created, more = await self._ingest_rows(rt, db, site, policy, rows)
            relevelled += more
            failed_for = time.monotonic() - rt.failing_since if rt.failing_since else None   # the outage, from its first failure
            rt.failing_since = None
            site.event_cursor_ms = max([cursor] + [min(int(r.get("timestampMs") or 0), t_now) for r in rows])

            status_changed = site.status != "online"
            site.status, site.status_detail = "online", ""
            site.last_seen_at = datetime.now(timezone.utc)
            await db.commit()

            if status_changed:
                audit(db, site.tenant_id, "site.online", site_id=site.id)
                await db.commit()
                await self._mark_restored(db, site, failed_for)
                bus.publish(site.tenant_id, "site.status", {"site_id": site.id, "status": "online"})
            if relevelled:
                bus.publish(site.tenant_id, "alarms.reload", {})
            self._announce(created)
            return created

    async def _ingest_rows(self, rt: SiteRuntime, db: AsyncSession, site: Site, policy: Policy,
                           rows: list[dict]) -> tuple[list[Alarm], int]:
        """Shared by push and poll. Returns (new alarms, alarms re-levelled by a rule refresh)."""
        relevelled = 0
        # A rule we haven't seen yet (just created in NX): re-read rules now.
        if not rt.rules_forbidden and any((r.get("ruleId") or "").strip("{}") not in rt.rule_ids for r in rows):
            relevelled = await self._refresh_rules(rt, db, site, policy, force=True)
        async with rt.ingest_lock:
            created = await ingest(db, site, rows, rt.device_names, rt.user_names, policy, rt.rule_levels,
                                   rt.rule_always, known_rules=None if rt.rules_forbidden else rt.rule_ids)
            await db.commit()
        return created, relevelled

    def _announce(self, created: list[Alarm]) -> None:
        from app import sms
        from app.services import clips  # late import: clips uses this module's manager
        for a in created:
            bus.publish(a.tenant_id, "alarm.new", alarm_dict(a))
            clips.schedule_prefetch(a)
        sms.notify(created)            # after the browsers have it; never waits (background texts)
        from app import apns
        apns.notify(created)           # the iPhone app's notifications, the same way (app/apns.py)

    async def ingest_pushed(self, rt: SiteRuntime, rows: list[dict]) -> list[Alarm]:
        """Rows pushed by NX over the JSON-RPC websocket: store and announce immediately."""
        async with sessionmaker()() as db:
            site = await db.get(Site, rt.site_id)
            if site is None or not site.monitored:
                return []
            tenant = await db.get(Tenant, site.tenant_id)
            policy = Policy.from_settings(tenant.settings if tenant else None)
            created, relevelled = await self._ingest_rows(rt, db, site, policy, rows)
            if relevelled:
                bus.publish(site.tenant_id, "alarms.reload", {})
            self._announce(created)
            return created

    async def _refresh_rules(self, rt: SiteRuntime, db: AsyncSession, site: Site, policy: Policy,
                             force: bool = False) -> int:
        """Re-read NX rules for #critical/#alarm/#warning/#ignore tags in their Title/Comment.

        Runs every rules_refresh_s (so tag edits apply within a minute), or right away for
        a rule id we haven't seen. If a rule's tag changed, its still-open alarms are
        re-levelled. Returns how many alarms changed level.
        """
        settings = get_settings()
        interval = settings.device_refresh_s if rt.rules_forbidden else settings.rules_refresh_s
        if time.monotonic() - rt.rules_refreshed < (min(interval, 5) if force else interval):
            return 0
        rt.rules_refreshed = time.monotonic()
        try:
            rules = await rt.client.get_rules() or []
        except httpx.HTTPStatusError as exc:
            if not rt.rules_forbidden:
                log.warning("site %s: NX account can't read rules (HTTP %s); #tags ignored, using event-type levels",
                            rt.site_id, exc.response.status_code)
            rt.rules_forbidden = True
            return 0
        except Exception as exc:  # noqa: BLE001 — rules are optional; never let them break alarm polling
            log.info("site %s: could not read NX rules (%s)", rt.site_id, exc.__class__.__name__)
            return 0
        rt.rules_forbidden = False
        rt.rules, rt.rules_read_at = rules, time.time()
        old = rt.rule_levels
        rt.rule_ids = {(r.get("id") or "").strip("{}") for r in rules}
        rt.rule_always = {rid for r in rules
                          if arming.rule_always_armed(r.get("comment")) and (rid := (r.get("id") or "").strip("{}"))}
        rt.rule_delays = rule_delays(rules, policy, site.alarm_types)
        rt.rule_levels = {rid: lvl for r in rules
                          if (lvl := rule_tag(r.get("comment"))) and (rid := (r.get("id") or "").strip("{}"))}
        from app.services import arm_rules
        if arm_rules.tagged(rules) or rt.arm_rules:
            want = arm_rules.wanted(site, now_ms())
            behind = bool(arm_rules.out_of_step(rules, want))
            arm_rules.pending(rt, [_rule_label(r) for r in arm_rules.tagged(rules)], want, behind)
            if behind:
                rt.arm_kick.set()
        changed_rules = {rid for rid in set(old) | set(rt.rule_levels) if old.get(rid) != rt.rule_levels.get(rid)}
        if not changed_rules:
            return 0
        n = 0
        open_alarms = (await db.scalars(select(Alarm).where(
            Alarm.site_id == site.id, Alarm.state == "new", Alarm.rule_id.in_(changed_rules)))).all()
        for a in open_alarms:
            c = classify(a.raw or {}, policy, site.alarm_types, rt.rule_levels)
            if c.is_alarm and (c.priority, c.source) != (a.priority, a.level_source):
                a.priority, a.level_source = c.priority, c.source
                n += 1
        if n:
            log.info("site %s: re-levelled %d open alarm(s) after NX rule tag changes", site.id, n)
        return n

    async def _set_status(self, rt: SiteRuntime, status: str, detail: str) -> None:
        async with sessionmaker()() as db:
            site = await db.get(Site, rt.site_id)
            if site is None:
                return
            changed = site.status != status
            site.status, site.status_detail = status, detail[:1000]
            created: list[Alarm] = []
            if changed:
                audit(db, site.tenant_id, f"site.{status}", site_id=site.id, detail_text=detail[:500])
                # Losing contact means the site is not being monitored: that is an alarm in itself.
                tenant = await db.get(Tenant, site.tenant_id)
                policy = Policy.from_settings(tenant.settings if tenant else None)
                ts = now_ms()
                row = {"timestampMs": ts, "ruleId": "", "actionData": {},
                       "eventData": {"type": "portalSiteOffline", "timestamp": str(ts * 1000), "state": "instant",
                                     "source": site.name, "caption": "Site connection lost",
                                     "description": f"The portal cannot reach this NX site: {detail}. "
                                                    "Alarms from this site are not being received until the connection is back."}}
                async with rt.ingest_lock:
                    created = await ingest(db, site, [row], {}, policy=policy)
            await db.commit()
            if changed:
                bus.publish(site.tenant_id, "site.status", {"site_id": site.id, "status": status, "detail": detail})
                await self._offline_again(db, site)
            self._announce(created)

    async def _mark_restored(self, db: AsyncSession, site: Site, failed_for: float | None = None) -> None:
        """Note the reconnect on any still-open 'connection lost' alarm. It stays open for the operator (the user,
        2026-10-20: "alarm should stay open but it shows online or offline in the alarm"): alarm_dict's site_status
        shows "Site back online" on it, the timeline says when and after how long, and so does its description."""
        from app import sms
        rows = (await db.scalars(select(Alarm).where(Alarm.site_id == site.id, Alarm.state == "new",
                                                     Alarm.event_type == "portalSiteOffline"))).all()
        now = datetime.now(timezone.utc)
        for a in rows:
            received = a.received_at.replace(tzinfo=a.received_at.tzinfo or timezone.utc)
            # How long NX was unreachable: from the first failed contact (the alarm comes offline_after_s later),
            # or since the alarm when the outage started before a restart (the portal doesn't know then).
            since_alarm = max(0.0, (now - received).total_seconds())
            down_s = failed_for if failed_for is not None and failed_for >= since_alarm else since_alarm
            a.description = f"{a.description}\nBack online at {sms._clock(a, now)} (unreachable for {_duration(down_s)})."
            audit(db, site.tenant_id, "alarm.site_restored", site_id=site.id, alarm_id=a.id, down_s=round(down_s))
        if rows:
            await db.commit()
            for a in rows:
                bus.publish(site.tenant_id, "alarm.updated", alarm_dict(a))

    async def _offline_again(self, db: AsyncSession, site: Site) -> None:
        """The site dropped again while older 'connection lost' alarms are still open: they show it (site_status)."""
        rows = (await db.scalars(select(Alarm).where(Alarm.site_id == site.id, Alarm.state == "new",
                                                     Alarm.event_type == "portalSiteOffline"))).all()
        for a in rows:
            bus.publish(site.tenant_id, "alarm.updated", alarm_dict(a))



def _duration(s: float) -> str:
    """3 min 41 s, 1 h 5 min, 12 s."""
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {s % 3600 // 60} min"


manager = PollerManager()
