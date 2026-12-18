"""Core logic: spool inventory, tray assignment, NFC, consumption and notifications."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from typing import Any
import uuid

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACTIVE_STATES,
    BAMBU_DOMAIN,
    CONF_DEFAULT_NET_WEIGHT,
    CONF_DEFAULT_SPOOL_WEIGHT,
    CONF_IGNORED_TAGS,
    CONF_LOW_THRESHOLD,
    CONF_BED_AUTO,
    CONF_HUMIDITY,
    CONF_SHOPPING_LIST,
    CONF_NOTIFY_BED,
    CONF_NOTIFY_INSUFFICIENT,
    CONF_NOTIFY_SCAN,
    CONF_NOTIFY_SUMMARY,
    CONF_NOTIFY_TARGETS,
    CONF_NOTIFY_UNKNOWN_TAG,
    CONF_SCAN_TARGETS,
    CONF_TRACK_BAMBU_SPOOLS,
    CONF_USB_DAYS,
    DEFAULTS,
    DOMAIN,
    EMPTY_UUID,
    END_STATES,
    EVENT_CONSUMED,
    EVENT_SCANNED,
    EVENT_UNKNOWN_TAG,
    NON_SLOT_ATTRS,
    SIGNAL_SPOOLS_CHANGED,
    SIGNAL_UPDATE,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from . import history, usb
from .printer import Printer, Tray, discover
from .texts import t

_LOGGER = logging.getLogger(__name__)

SPOOL_FIELDS = {
    "name": str,
    "vendor": str,
    "material": str,
    "filament_id": str,
    "color": str,
    "nozzle_min": int,
    "nozzle_max": int,
    "bed_temp": int,
    "price": float,
    "spool_weight": float,
    "net_weight": float,
    "remaining": float,
    "tag": str,
    "note": str,
}


def norm_color(value: Any) -> str:
    """Normalize a color to RRGGBBAA upper case without '#'."""
    c = str(value or "").strip().lstrip("#").upper()
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) == 6:
        c += "FF"
    if len(c) != 8 or any(ch not in "0123456789ABCDEF" for ch in c):
        return "808080FF"
    return c


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class FilamentManager:
    """Holds all state of the integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.spools: dict[str, dict[str, Any]] = {}
        self.assign: dict[str, dict[str, Any]] = {}  # tray unique_id -> {spool, color, filament_id}
        self.jobs: dict[str, dict[str, Any]] = {}  # printer device_id -> job info
        self.pending: str | None = None  # spool id scanned via NFC, waiting for a tray
        self.unknown_tag: str | None = None
        self.printers: list[Printer] = []
        self.catalog: dict[str, Any] = {}
        self.images: dict[str, str] = {}
        # buttons in scan messages: token -> (spool_id, tray entity_id); kept in memory only
        self._buttons: dict[str, tuple[str, str]] = {}
        self._scan_pages: dict[str, dict[str, Any]] = {}  # session -> {spool, choices, text}
        self._card_url: str | None = None
        self._bed_buttons: dict[str, tuple[str, int]] = {}  # token -> (printer device_id, temperature)
        self._dry_buttons: dict[str, tuple[str, int, int]] = {}  # token -> (AMS device_id, °C, hours)
        self._humid_since: dict[str, Any] = {}  # AMS device_id -> time above threshold / cancel handle
        self._humid_warned: dict[str, Any] = {}  # AMS device_id -> last warning time
        self._unsubs: list[CALLBACK_TYPE] = []
        self._state_unsub: CALLBACK_TYPE | None = None
        self._started_unsub: CALLBACK_TYPE | None = None
        self._save_lock = asyncio.Lock()
        self._rediscover = Debouncer(
            hass, _LOGGER, cooldown=2, immediate=False, function=self._async_rediscover
        )

    # ------------------------------------------------------------------ setup
    @property
    def options(self) -> dict[str, Any]:
        return {**DEFAULTS, **self.entry.options}

    @property
    def lang(self) -> str:
        return (self.hass.config.language or "en").split("-")[0]

    async def async_setup(self) -> None:
        data = await self._store.async_load() or {}
        self.spools = data.get("spools", {})
        self.assign = data.get("assign", {})
        self.jobs = data.get("jobs", {})
        self.pending = data.get("pending")
        self.unknown_tag = data.get("unknown_tag")
        self.stats: dict[str, dict[str, Any]] = data.get("stats", {})  # "YYYY-MM" -> {grams, cost, materials}
        self.catalog = await self.hass.async_add_executor_job(self._load_catalog)

        self._unsubs.append(async_track_time_change(self.hass, self._usb_daily, hour=4, minute=17, second=0))
        self._unsubs.append(self.hass.bus.async_listen("tag_scanned", self._on_tag_scanned))
        self._unsubs.append(self.hass.bus.async_listen("mobile_app_notification_action", self._on_phone_action))
        self._unsubs.append(self.hass.bus.async_listen("telegram_callback", self._on_telegram_callback))
        self._unsubs.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry_updated)
        )
        if self.hass.is_running:
            await self._async_rediscover()
        else:
            self._started_unsub = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._on_started
            )
            await self._async_rediscover()

    async def async_unload(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._started_unsub:
            self._started_unsub()
            self._started_unsub = None
        if self._state_unsub:
            self._state_unsub()
            self._state_unsub = None
        self._rediscover.async_cancel()
        await self._async_save()

    async def _on_started(self, _event: Event) -> None:
        self._started_unsub = None  # a one-time listener removes itself
        await self._async_rediscover()

    @callback
    def _on_registry_updated(self, event: Event) -> None:
        entity_id = event.data.get("entity_id", "")
        entry = er.async_get(self.hass).async_get(entity_id) if entity_id else None
        if entry is None or entry.platform == BAMBU_DOMAIN or event.data.get("action") == "remove":
            self.hass.async_create_task(self._rediscover.async_call())

    def _load_catalog(self) -> dict[str, Any]:
        """Filament catalog: the one shipped with ha-bambulab if present, else our copy."""
        ours = Path(__file__).parent / "catalog.json"
        candidates = [Path(self.hass.config.path("custom_components", BAMBU_DOMAIN, "filaments_detail.json")), ours]
        for path in candidates:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data:
                    return data
            except (OSError, ValueError):
                continue
        return {}

    def _find_images(self) -> dict[str, str]:
        """Printer/AMS pictures served by ha-bambulab under /bambu_lab/images (names carry a hash)."""
        folder = Path(self.hass.config.path("custom_components", BAMBU_DOMAIN, "frontend", "images"))
        out: dict[str, str] = {}
        try:
            files = [p.name for p in folder.iterdir() if p.is_file()]
        except OSError:
            return out
        for name in files:
            stem = name.split("-")[0]
            out.setdefault(stem.upper(), f"/bambu_lab/images/{name}")
        return out

    async def _async_rediscover(self) -> None:
        self.printers = discover(self.hass)
        self.images = await self.hass.async_add_executor_job(self._find_images)
        watch: list[str] = []
        for p in self.printers:
            for key in ("print_status", "print_weight", "print_progress", "target_bed_temp", "print_bed_type"):
                if key in p.entities:
                    watch.append(p.entities[key])
            watch.extend(t.entity_id for t in p.trays)
            watch.extend(u.entities["humidity"] for u in p.units if u.entities.get("humidity"))
        if self._state_unsub:
            self._state_unsub()
        self._state_unsub = (
            async_track_state_change_event(self.hass, watch, self._on_state) if watch else None
        )
        # Catch up on jobs that ended while HA was down, and on Bambu spools.
        for p in self.printers:
            self._sync_bambu_spools(p)
            await self._process_printer(p, None)
        self._notify_listeners(spools_changed=True)

    # ------------------------------------------------------------------ helpers
    def printer_image(self, model: str) -> str | None:
        return self.images.get((model or "").upper().replace(" ", ""))

    def _printer_for_entity(self, entity_id: str) -> Printer | None:
        for p in self.printers:
            if entity_id in p.entities.values() or any(t.entity_id == entity_id for t in p.trays):
                return p
        return None

    # ------------------------------------------------------------------ bed temperature
    # device model -> model name used in the Bambu Studio profiles ("@BBL A1M" ...)
    MODEL_ALIASES = {"A1MINI": "A1M", "X1CARBON": "X1C", "H2DPRO": "H2DP"}
    # used only if the profiles have no own values for the model
    MODEL_FALLBACK = {"P1S": "P1P", "X1": "X1C", "X1E": "X1C"}

    def _model_key(self, printer: Printer) -> str:
        m = (printer.model or "").upper().replace(" ", "").replace("-", "")
        return self.MODEL_ALIASES.get(m, m)

    def _plate(self, printer: Printer) -> str:
        plate = self._state(printer, "print_bed_type") or ""
        return plate if plate.endswith("_plate") else "textured_plate"

    def catalog_bed(self, filament_id: str, model: str, plate: str) -> int | None:
        bed = (self.catalog.get(filament_id or "") or {}).get("bed_temperature") or {}
        table = bed.get(model) or bed.get(self.MODEL_FALLBACK.get(model, "")) or bed.get("default") or {}
        return table.get(plate)

    def bed_for(self, printer: Printer, spool: dict[str, Any] | None, filament_id: str = "") -> tuple[int | None, str]:
        """Bed temperature a spool needs on this printer and plate: (°C, 'spool'|'profile')."""
        if spool and int(_num(spool.get("bed_temp"))) > 0:
            return int(_num(spool["bed_temp"])), "spool"
        fid = (spool or {}).get("filament_id") or filament_id
        return self.catalog_bed(fid, self._model_key(printer), self._plate(printer)), "profile"

    def can_control(self, printer: Printer) -> bool:
        """False if the printer firmware blocks commands from HA.

        Current Bambu firmware only accepts commands (filament, temperatures) in developer
        LAN mode. ha-bambulab then drops them silently, so we must not assume they worked.
        """
        eid = printer.entities.get("developer_lan_mode")
        if not eid:
            return True  # older firmware without the lock
        st = self.hass.states.get(eid)
        return st is None or st.state != "off"

    def find_tray(self, entity_id: str) -> tuple[Printer, Tray] | None:
        for p in self.printers:
            for tr in p.trays:
                if tr.entity_id == entity_id:
                    return p, tr
        return None

    def _tray_attrs(self, tray: Tray) -> dict[str, Any]:
        state = self.hass.states.get(tray.entity_id)
        return dict(state.attributes) if state else {}

    @staticmethod
    def _bambu_uuid(attrs: dict[str, Any]) -> str:
        u = str(attrs.get("tray_uuid") or "")
        return u if u and u.strip("0") and u != EMPTY_UUID else ""

    def resolve_tray(self, tray: Tray) -> tuple[dict[str, Any] | None, str | None]:
        """Return (spool, source) for a tray. source: 'bambu' | 'assigned' | None."""
        attrs = self._tray_attrs(tray)
        if not attrs or attrs.get("empty"):
            return None, None
        buuid = self._bambu_uuid(attrs)
        if buuid:
            for sp in self.spools.values():
                if sp.get("bambu_uuid") == buuid:
                    return sp, "bambu"
            return None, "bambu"
        link = self.assign.get(tray.unique_id)
        if not link:
            return None, None
        spool = self.spools.get(link.get("spool"))
        if spool is None:
            return None, None
        # The link is only valid while the tray still shows what we set (the user may have
        # changed the filament on the printer in the meantime).
        if norm_color(attrs.get("color")) != link.get("color") or (
            str(attrs.get("filament_id") or "") != link.get("filament_id")
        ):
            return None, None
        return spool, "assigned"

    def tray_remaining(self, tray: Tray) -> tuple[str | None, float | None]:
        """Name and remaining grams of what sits in a tray (own spool or Bambu AMS value)."""
        spool, source = self.resolve_tray(tray)
        if spool is not None:
            return spool["name"], _num(spool.get("remaining"))
        if source == "bambu":
            attrs = self._tray_attrs(tray)
            remain = _num(attrs.get("remain"), -1)
            weight = _num(attrs.get("tray_weight"), 0) or 1000
            if remain >= 0:
                return attrs.get("name"), remain / 100 * weight
        return None, None

    def spool_location(self, spool_id: str) -> dict[str, str] | None:
        for p in self.printers:
            for tr in p.trays:
                sp, _src = self.resolve_tray(tr)
                if sp is not None and sp["id"] == spool_id:
                    return {"printer": p.name, "tray": tr.label, "entity_id": tr.entity_id}
        return None

    # ------------------------------------------------------------------ persistence
    async def _async_save(self) -> None:
        async with self._save_lock:
            await self._store.async_save(
                {
                    "spools": self.spools,
                    "assign": self.assign,
                    "jobs": self.jobs,
                    "pending": self.pending,
                    "unknown_tag": self.unknown_tag,
                    "stats": self.stats,
                }
            )

    @callback
    def _notify_listeners(self, spools_changed: bool = False) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        if spools_changed:
            async_dispatcher_send(self.hass, SIGNAL_SPOOLS_CHANGED)

    async def _changed(self, spools_changed: bool = False) -> None:
        await self._async_save()
        self._notify_listeners(spools_changed)

    # ------------------------------------------------------------------ notifications
    def notify_choices(self) -> dict[str, str]:
        """All notification targets available in this Home Assistant."""
        out: dict[str, str] = {"persistent": "Home Assistant (" + t(self.lang, "persistent") + ")"}
        ent_reg = er.async_get(self.hass)
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        from homeassistant.util import slugify  # noqa: PLC0415

        dev_reg = dr.async_get(self.hass)
        covered: set[str] = set()  # legacy services that have a notify entity for the same phone
        for state in self.hass.states.async_all("notify"):
            out[f"entity:{state.entity_id}"] = f"{state.name} ({state.entity_id})"
            reg = ent_reg.async_get(state.entity_id)
            if reg and reg.platform == "mobile_app" and reg.device_id:
                dev = dev_reg.async_get(reg.device_id)
                if dev:
                    covered.add(f"mobile_app_{slugify(dev.name_by_user or dev.name or '')}")
                    covered.add(f"mobile_app_{slugify(dev.name or '')}")
        selected = set(self.options.get(CONF_NOTIFY_TARGETS, []))
        for svc in sorted(self.hass.services.async_services_for_domain("notify")):
            if svc in ("send_message", "persistent_notification", "notify"):
                continue
            if svc in covered and f"service:{svc}" not in selected:
                continue
            out[f"service:{svc}"] = f"notify.{svc}"
        return out

    async def _notify_one(self, target: str, title: str, message: str) -> None:
        if target == "persistent":
            await self.hass.services.async_call(
                "persistent_notification", "create",
                {"title": title, "message": message, "notification_id": f"{DOMAIN}_{uuid.uuid4().hex[:6]}"},
                blocking=True,
            )
        elif target.startswith("entity:"):
            await self.hass.services.async_call(
                "notify", "send_message", {"entity_id": target[7:], "title": title, "message": message}, blocking=True
            )
        elif target.startswith("service:"):
            svc = target[8:]
            if self.hass.services.has_service("notify", svc):
                await self.hass.services.async_call("notify", svc, {"title": title, "message": message}, blocking=True)

    async def async_notify(self, title: str, message: str) -> None:
        # same formatting as the messages with buttons (bold title in Telegram, channel on phones)
        await self.async_send_rich(self.options.get(CONF_NOTIFY_TARGETS, []), title, message.split("\n"), [])

    # ------------------------------------------------------------------ scan message with slot buttons
    def _phone_service(self, target: str) -> tuple[str | None, bool]:
        """(legacy mobile_app notify service, is_apple) for a target, else (None, False)."""
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        from homeassistant.util import slugify  # noqa: PLC0415

        if target.startswith("service:mobile_app_"):
            svc = target[8:]
            apple = False
            for state in self.hass.states.async_all("notify"):
                reg = er.async_get(self.hass).async_get(state.entity_id)
                if reg and reg.platform == "mobile_app" and reg.device_id:
                    dev = dr.async_get(self.hass).async_get(reg.device_id)
                    if dev and f"mobile_app_{slugify(dev.name or '')}" == svc:
                        apple = (dev.manufacturer or "").lower() == "apple"
            return (svc if self.hass.services.has_service("notify", svc) else None), apple
        if target.startswith("entity:"):
            reg = er.async_get(self.hass).async_get(target[7:])
            if reg and reg.platform == "mobile_app" and reg.device_id:
                dev = dr.async_get(self.hass).async_get(reg.device_id)
                if dev:
                    for name in (dev.name_by_user, dev.name):
                        svc = f"mobile_app_{slugify(name or '')}"
                        if name and self.hass.services.has_service("notify", svc):
                            return svc, (dev.manufacturer or "").lower() == "apple"
        return None, False

    def _telegram_entity(self, target: str) -> str | None:
        if target.startswith("entity:"):
            reg = er.async_get(self.hass).async_get(target[7:])
            if reg and reg.platform == "telegram_bot" and self.hass.services.has_service("telegram_bot", "send_message"):
                return target[7:]
        return None

    def _slot_choices(self, spool: dict[str, Any], include_here: bool = False) -> list[tuple[str, str, str]]:
        """Trays the spool can go into, in AMS order: (tray entity_id, short text, long text).

        Short text fits an Android button ("A1 · PETG"), long text is for Telegram.
        With include_here the slot the spool already sits in is listed with entity_id "".
        """
        out = []
        for p in self.printers:
            prefix = f"{p.name} " if len(self.printers) > 1 else ""
            for tr in p.trays:
                attrs = self._tray_attrs(tr)
                if not attrs or self._bambu_uuid(attrs):
                    continue
                sp, _src = self.resolve_tray(tr)
                if sp is not None and sp["id"] == spool["id"]:
                    if include_here:
                        here = f"{prefix}{tr.label} · {t(self.lang, 'btn_here')}"
                        out.append(("", here, here))
                    continue
                if attrs.get("empty"):
                    short = long = f"{prefix}{tr.label} · {t(self.lang, 'btn_empty')}"
                else:
                    short = f"{prefix}{tr.label} · {sp.get('material') if sp else attrs.get('type') or '?'}"
                    long = f"{prefix}{tr.label} · {sp['name'] if sp else attrs.get('name') or '?'}"
                    if sp is not None:
                        long += f" · {round(_num(sp.get('remaining')))} g"
                out.append((tr.entity_id, short[:24], long[:60]))
        return out

    def _button(self, spool_id: str, tray_entity: str) -> str:
        token = uuid.uuid4().hex[:10]
        if len(self._buttons) > 200:
            self._buttons.clear()
        self._buttons[token] = (spool_id, tray_entity)
        return token

    async def _find_card_url(self) -> str | None:
        """Dashboard view that contains our card (for 'tap the message to open')."""
        try:
            lovelace = self.hass.data.get("lovelace")
            dashboards = getattr(lovelace, "dashboards", None) or {}
            for url_path, dash in dashboards.items():
                try:
                    cfg = await dash.async_load(False)
                except Exception:  # noqa: BLE001
                    continue
                for idx, view in enumerate(cfg.get("views", []) if isinstance(cfg, dict) else []):
                    if "bambu-filament-card" in json.dumps(view):
                        return f"/{url_path or 'lovelace'}/{view.get('path', idx)}"
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Card lookup failed: %s", err)
        return None

    def _phone_payload(self, session: str, page: int) -> dict[str, Any]:
        info = self._scan_pages[session]
        choices = info["choices"]
        if len(choices) <= 3:
            shown, nav = [(c[0], c[1]) for c in choices], None
        else:
            # Android allows only 3 buttons: 2 slots + "more" per page
            pages = (len(choices) + 1) // 2
            page = page % pages
            shown = [(c[0], c[1]) for c in choices[page * 2: page * 2 + 2]]
            if page + 1 < pages:
                rest = [c[1].split(" · ")[0] for c in choices[(page + 1) * 2:]]
                nav = (f"BFM_PAGE_{session}_{page + 1}", f"{' / '.join(rest[:3])} ▸")
            else:
                nav = (f"BFM_PAGE_{session}_0", f"◂ {t(self.lang, 'btn_back')}")
        actions = [{"action": f"BFM_{self._button(info['spool'], eid)}", "title": text} for eid, text in shown]
        if nav:
            actions.append({"action": nav[0], "title": nav[1]})
        data: dict[str, Any] = {"tag": f"{DOMAIN}_scan", "group": DOMAIN, "channel": "Filament",
                                "importance": "high", "actions": actions}
        if page:
            data["alert_once"] = True  # paging must not ring again
        if self._card_url:
            data["clickAction"] = self._card_url
            data["url"] = self._card_url
        return {"title": info["title"], "message": info["text"], "data": data}

    async def async_notify_scan(self, spool: dict[str, Any]) -> None:
        """Easy to read message with slot buttons (HA app and Telegram), plain text elsewhere."""
        rest = round(_num(spool.get("remaining")))
        line1 = t(self.lang, "scan_line", material=spool.get("material") or "?",
                  tmin=spool.get("nozzle_min"), tmax=spool.get("nozzle_max"), rest=rest)
        if self.printers:
            bed, _src = self.bed_for(self.printers[0], spool)
            if bed:
                line1 += " · " + t(self.lang, "scan_bed", temp=bed)
        loc = self.spool_location(spool["id"])
        line2 = t(self.lang, "scan_loc", tray=loc["tray"]) if loc else ""
        title = f"🎨 {spool['name']}"
        choices = self._slot_choices(spool)
        targets = self.options.get(CONF_SCAN_TARGETS) or self.options.get(CONF_NOTIFY_TARGETS, [])
        if self._card_url is None:
            self._card_url = await self._find_card_url() or ""
        for target in targets:
            try:
                phone, apple = self._phone_service(target)
                tg = self._telegram_entity(target)
                if phone:
                    hint = t(self.lang, "scan_pick" if choices else "scan_no_slot")
                    session = uuid.uuid4().hex[:8]
                    if len(self._scan_pages) > 50:
                        self._scan_pages.clear()
                    self._scan_pages[session] = {
                        "spool": spool["id"], "title": title, "phone": phone,
                        "choices": choices[:10],
                        "text": "\n".join(x for x in (line1, line2, hint) if x),
                    }
                    payload = self._phone_payload(session, 0)
                    if apple:  # iOS shows up to 10 actions – no paging needed
                        payload["data"]["actions"] = [
                            {"action": f"BFM_{self._button(spool['id'], c[0])}", "title": c[2]} for c in choices[:10]
                        ]
                    await self.hass.services.async_call("notify", phone, payload, blocking=True)
                elif tg:
                    # one button per row, so the full spool name is readable
                    rows = []
                    for eid, _short, text in self._slot_choices(spool, include_here=True):
                        label = text.replace(":", " ").replace(",", " ")
                        cmd = f"/bfm {self._button(spool['id'], eid)}" if eid else "/bfm here"
                        rows.append(f"{label}:{cmd}")
                    hint = t(self.lang, "scan_pick" if choices else "scan_no_slot")
                    await self.hass.services.async_call("telegram_bot", "send_message", {
                        "entity_id": tg,
                        "message": self._tg_html(title, line1, line2, hint),
                        "parse_mode": "html",
                        **({"inline_keyboard": rows} if rows else {}),
                    }, blocking=True)
                else:
                    await self._notify_one(target, title, "\n".join(x for x in (line1, line2) if x))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Scan message via %s failed: %s", target, err)

    @staticmethod
    def _tg_html(title: str, *lines: str) -> str:
        from html import escape  # noqa: PLC0415

        return "\n".join([f"<b>{escape(title)}</b>"] + [escape(x) for x in lines if x])

    async def _assign_from_button(self, token: str) -> tuple[str, str]:
        """Run a button: returns (title, message) for the answer."""
        if token in self._dry_buttons:
            try:
                return await self._run_dry_button(token)
            except Exception as err:  # noqa: BLE001
                return "⚠️", str(err)
        if token in self._bed_buttons:
            try:
                return await self._run_bed_button(token)
            except Exception as err:  # noqa: BLE001
                return "⚠️", str(err)
        entry = self._buttons.pop(token, None)
        if entry is None:
            return t(self.lang, "btn_expired_title"), t(self.lang, "btn_expired")
        spool_id, tray_entity = entry
        spool = self.spools.get(spool_id)
        found = self.find_tray(tray_entity)
        if spool is None or found is None:
            return t(self.lang, "btn_expired_title"), t(self.lang, "btn_expired")
        printer, tray = found
        try:
            await self.async_assign(tray_entity, spool_id)
        except HomeAssistantError as err:
            return f"⚠️ {spool['name']}", str(err)
        msg = t(self.lang, "btn_sent" if self.can_control(printer) else "btn_linked")
        return f"✅ {spool['name']} → {tray.label}", msg

    async def _on_phone_action(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith("BFM_"):
            return
        if action.startswith("BFM_PAGE_"):
            _, _, session, page = action.split("_", 3)
            info = self._scan_pages.get(session)
            if info is not None:
                await self.hass.services.async_call("notify", info["phone"], self._phone_payload(session, int(page)),
                                                    blocking=False)
            return
        title, msg = await self._assign_from_button(action[4:])
        targets = list(dict.fromkeys(
            (self.options.get(CONF_SCAN_TARGETS) or []) + self.options.get(CONF_NOTIFY_TARGETS, [])))
        for target in targets:
            phone, _apple = self._phone_service(target)
            if phone:
                await self.hass.services.async_call("notify", phone, {
                    "title": title, "message": msg,
                    "data": {"tag": f"{DOMAIN}_scan", "group": DOMAIN, "channel": "Filament", "timeout": 600},
                }, blocking=False)

    async def _on_telegram_callback(self, event: Event) -> None:
        data = str(event.data.get("data") or "")
        if not data.startswith("/bfm "):
            return
        token = data[5:].strip()
        if token == "here":
            await self.hass.services.async_call("telegram_bot", "answer_callback_query", {
                "callback_query_id": event.data.get("id"), "message": t(self.lang, "btn_here_answer"),
            }, blocking=False)
            return
        title, msg = await self._assign_from_button(token)
        try:
            await self.hass.services.async_call("telegram_bot", "answer_callback_query", {
                "callback_query_id": event.data.get("id"), "message": title[:180],
            }, blocking=False)
            message = event.data.get("message") or {}
            if message.get("message_id") and event.data.get("chat_id"):
                await self.hass.services.async_call("telegram_bot", "edit_message", {
                    "message_id": message["message_id"], "chat_id": event.data["chat_id"],
                    "message": self._tg_html(title, msg), "parse_mode": "html", "inline_keyboard": [],
                }, blocking=False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Telegram answer failed: %s", err)

    # ------------------------------------------------------------------ spools
    def _clean_fields(self, data: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, typ in SPOOL_FIELDS.items():
            if key not in data or data[key] is None:
                continue
            val = data[key]
            if typ is str:
                val = str(val).strip()
            elif typ is int:
                val = int(_num(val))
            else:
                val = round(_num(val), 1)
            out[key] = val
        if "color" in out:
            out["color"] = norm_color(out["color"])
        return out

    def _apply_catalog(self, spool: dict[str, Any]) -> None:
        info = self.catalog.get(spool.get("filament_id") or "")
        if not info:
            return
        spool.setdefault("material", info.get("filament_type", ""))
        if not spool.get("material"):
            spool["material"] = info.get("filament_type", "")
        if not spool.get("nozzle_min"):
            spool["nozzle_min"] = int(info.get("nozzle_temperature_range_low") or 190)
        if not spool.get("nozzle_max"):
            spool["nozzle_max"] = int(info.get("nozzle_temperature_range_high") or 230)

    async def async_add_spool(self, data: dict[str, Any]) -> dict[str, Any]:
        fields = self._clean_fields(data)
        if not fields.get("name"):
            raise ServiceValidationError(t(self.lang, "err_name"))
        tag = fields.get("tag", "")
        if tag and any(s.get("tag") == tag for s in self.spools.values()):
            raise ServiceValidationError(t(self.lang, "err_tag_used"))
        opts = self.options
        spool: dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "name": "",
            "vendor": "",
            "material": "",
            "filament_id": "",
            "color": "808080FF",
            "nozzle_min": 0,
            "nozzle_max": 0,
            "spool_weight": float(opts[CONF_DEFAULT_SPOOL_WEIGHT]),
            "net_weight": float(opts[CONF_DEFAULT_NET_WEIGHT]),
            "remaining": None,
            "tag": "",
            "note": "",
            "bambu_uuid": "",
            "created": dt_util.utcnow().isoformat(),
        }
        spool.update(fields)
        self._apply_catalog(spool)
        spool["nozzle_min"] = spool["nozzle_min"] or 190
        spool["nozzle_max"] = spool["nozzle_max"] or 230
        if data.get("gross_weight") not in (None, "", 0):
            spool["remaining"] = max(0.0, round(_num(data["gross_weight"]) - spool["spool_weight"], 1))
        if spool["remaining"] is None:
            spool["remaining"] = spool["net_weight"]
        self.spools[spool["id"]] = spool
        if tag and tag == self.unknown_tag:
            self.unknown_tag = None
            self.pending = spool["id"]
        if data.get("tray"):
            await self._changed(spools_changed=True)
            await self.async_assign(data["tray"], spool["id"])
        else:
            await self._changed(spools_changed=True)
        return spool

    def _get_spool(self, spool_id: str) -> dict[str, Any]:
        spool = self.spools.get(spool_id)
        if spool is None:
            raise ServiceValidationError(t(self.lang, "err_no_spool"))
        return spool

    async def async_update_spool(self, spool_id: str, data: dict[str, Any]) -> dict[str, Any]:
        spool = self._get_spool(spool_id)
        fields = self._clean_fields(data)
        tag = fields.get("tag")
        if tag and any(s.get("tag") == tag and s["id"] != spool_id for s in self.spools.values()):
            raise ServiceValidationError(t(self.lang, "err_tag_used"))
        spool.update(fields)
        if data.get("gross_weight") not in (None, "", 0):
            spool["remaining"] = max(0.0, round(_num(data["gross_weight"]) - _num(spool.get("spool_weight")), 1))
        self._check_restocked(spool)
        spool["updated"] = dt_util.utcnow().isoformat()
        if tag and tag == self.unknown_tag:
            self.unknown_tag = None
        # Keep tray links valid when only weight/name changed. If color/profile changed the
        # printer still shows the old values, so the link is dropped (user should re-assign).
        await self._changed(spools_changed=True)
        return spool

    async def async_weigh(self, spool_id: str, gross: float) -> dict[str, Any]:
        spool = self._get_spool(spool_id)
        spool["remaining"] = max(0.0, round(_num(gross) - _num(spool.get("spool_weight")), 1))
        self._check_restocked(spool)
        spool["updated"] = dt_util.utcnow().isoformat()
        await self._changed(spools_changed=True)
        return spool

    async def async_consume(self, spool_id: str, grams: float) -> dict[str, Any]:
        spool = self._get_spool(spool_id)
        spool["remaining"] = max(0.0, round(_num(spool.get("remaining")) - _num(grams), 1))
        await self._changed(spools_changed=True)
        return spool

    async def async_delete_spool(self, spool_id: str, delete_tag: bool = False) -> None:
        spool = self._get_spool(spool_id)
        self.spools.pop(spool_id)
        self.assign = {k: v for k, v in self.assign.items() if v.get("spool") != spool_id}
        if self.pending == spool_id:
            self.pending = None
        if delete_tag and spool.get("tag"):
            await self._delete_ha_tag(spool["tag"])
        await self._changed(spools_changed=True)

    async def _delete_ha_tag(self, tag_id: str) -> None:
        try:
            from homeassistant.components.tag import TAG_DATA  # noqa: PLC0415

            coll = self.hass.data.get(TAG_DATA)
            if coll is not None and tag_id in coll.data:
                await coll.async_delete_item(tag_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not delete tag %s: %s", tag_id, err)

    async def async_set_pending(self, spool_id: str | None) -> None:
        if spool_id is not None:
            self._get_spool(spool_id)
        self.pending = spool_id
        await self._changed()

    async def async_clear_unknown_tag(self) -> None:
        self.unknown_tag = None
        await self._changed()

    # ------------------------------------------------------------------ tray assignment
    async def async_assign(self, tray_entity: str, spool_id: str | None = None, send: bool = True) -> None:
        found = self.find_tray(tray_entity)
        if found is None:
            raise ServiceValidationError(t(self.lang, "err_no_tray"))
        printer, tray = found
        spool_id = spool_id or self.pending
        if not spool_id:
            raise ServiceValidationError(t(self.lang, "err_no_pending"))
        spool = self._get_spool(spool_id)
        attrs = self._tray_attrs(tray)
        status = self._state(printer, "print_status")
        if status in ACTIVE_STATES and attrs.get("active"):
            raise ServiceValidationError(t(self.lang, "err_tray_active"))
        if self._bambu_uuid(attrs):
            raise ServiceValidationError(t(self.lang, "err_bambu_spool"))
        if send and not spool.get("filament_id"):
            raise ServiceValidationError(t(self.lang, "err_no_profile"))
        color = norm_color(spool.get("color"))
        filament_id = spool.get("filament_id") or ""
        if send and not self.can_control(printer):
            send = False
        if not send and not attrs.get("empty"):
            # Only link: remember what the tray shows now, so the link stays valid until the
            # filament in the slot is changed on the printer.
            color = norm_color(attrs.get("color"))
            filament_id = str(attrs.get("filament_id") or "")
        if send:
            try:
                await self.hass.services.async_call(
                    BAMBU_DOMAIN,
                    "set_filament",
                    {
                        "entity_id": tray.entity_id,
                        "tray_info_idx": spool["filament_id"],
                        "tray_type": spool.get("material") or "PLA",
                        "tray_color": color,
                        "nozzle_temp_min": int(spool.get("nozzle_min") or 190),
                        "nozzle_temp_max": int(spool.get("nozzle_max") or 230),
                    },
                    blocking=True,
                )
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001
                raise HomeAssistantError(str(err)) from err
        # one spool can only sit in one tray
        self.assign = {k: v for k, v in self.assign.items() if v.get("spool") != spool_id}
        self.assign[tray.unique_id] = {
            "spool": spool_id,
            "color": color,
            "filament_id": filament_id,
            "sent": send,
            "since": dt_util.utcnow().isoformat(),
        }
        if self.pending == spool_id:
            self.pending = None
        await self._changed(spools_changed=True)

    async def async_unassign(self, tray_entity: str) -> None:
        found = self.find_tray(tray_entity)
        if found is None:
            raise ServiceValidationError(t(self.lang, "err_no_tray"))
        self.assign.pop(found[1].unique_id, None)
        await self._changed(spools_changed=True)

    # ------------------------------------------------------------------ NFC
    async def _on_tag_scanned(self, event: Event) -> None:
        tag_id = str(event.data.get("tag_id") or "")
        if not tag_id or tag_id in self.options.get(CONF_IGNORED_TAGS, []):
            return
        spool = next((s for s in self.spools.values() if s.get("tag") == tag_id), None)
        if spool is not None:
            self.pending = spool["id"]
            await self._changed()
            self.hass.bus.async_fire(EVENT_SCANNED, {"spool_id": spool["id"], "name": spool["name"], "tag_id": tag_id})
            if self.options[CONF_NOTIFY_SCAN]:
                await self.async_notify_scan(spool)
            return
        # Tags the user gave a real name belong to something else (door, light ...).
        # The companion app names new tags "Tag <id>" by itself – those still count as unknown.
        try:
            from homeassistant.components.tag import TAG_DATA  # noqa: PLC0415

            coll = self.hass.data.get(TAG_DATA)
            info = coll.data.get(tag_id) if coll is not None else None
        except Exception:  # noqa: BLE001
            info = None
        name = str((info or {}).get("name") or "").strip()
        if name and name not in (tag_id, f"Tag {tag_id}"):
            return
        self.unknown_tag = tag_id
        await self._changed()
        self.hass.bus.async_fire(EVENT_UNKNOWN_TAG, {"tag_id": tag_id})
        if self.options[CONF_NOTIFY_UNKNOWN_TAG]:
            await self.async_notify(t(self.lang, "unknown_title"), t(self.lang, "unknown_msg"))

    # ------------------------------------------------------------------ printer tracking
    def _state(self, printer: Printer, key: str) -> str | None:
        eid = printer.entities.get(key)
        st = self.hass.states.get(eid) if eid else None
        return st.state if st else None

    def _weights(self, printer: Printer) -> dict[str, float]:
        eid = printer.entities.get("print_weight")
        st = self.hass.states.get(eid) if eid else None
        if st is None:
            return {}
        out = {}
        for k, v in st.attributes.items():
            if k in NON_SLOT_ATTRS:
                continue
            g = _num(v, 0)
            if g > 0:
                out[k] = g
        return out

    @callback
    def _on_state(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        for p in self.printers:
            for u in p.units:
                if u.entities.get("humidity") == entity_id:
                    self._on_humidity(p, u)
                    return
        printer = self._printer_for_entity(entity_id)
        if printer is None:
            return
        if any(tr.entity_id == entity_id for tr in printer.trays):
            if self._sync_bambu_spools(printer):
                self.hass.async_create_task(self._changed(spools_changed=True))
            else:
                self._notify_listeners()
            return
        self.hass.async_create_task(self._process_printer(printer, event))

    def _sync_bambu_spools(self, printer: Printer) -> bool:
        """Create/update inventory entries for original Bambu spools (RFID) seen in the AMS."""
        if not self.options[CONF_TRACK_BAMBU_SPOOLS]:
            return False
        changed = False
        for tray in printer.trays:
            attrs = self._tray_attrs(tray)
            buuid = self._bambu_uuid(attrs)
            if not buuid or attrs.get("empty"):
                continue
            spool = next((s for s in self.spools.values() if s.get("bambu_uuid") == buuid), None)
            weight = _num(attrs.get("tray_weight"), 0) or 1000
            remain = _num(attrs.get("remain"), -1)
            if spool is None:
                spool = {
                    "id": uuid.uuid4().hex[:12],
                    "name": str(attrs.get("name") or "Bambu"),
                    "vendor": "Bambu Lab",
                    "material": str(attrs.get("type") or ""),
                    "filament_id": str(attrs.get("filament_id") or ""),
                    "color": norm_color(attrs.get("color")),
                    "nozzle_min": int(_num(attrs.get("nozzle_temp_min"), 190)),
                    "nozzle_max": int(_num(attrs.get("nozzle_temp_max"), 230)),
                    "spool_weight": 250.0,
                    "net_weight": weight,
                    "remaining": round(remain / 100 * weight, 1) if remain >= 0 else weight,
                    "tag": "",
                    "note": "",
                    "bambu_uuid": buuid,
                    "created": dt_util.utcnow().isoformat(),
                }
                self.spools[spool["id"]] = spool
                changed = True
            elif remain >= 0:
                new = round(remain / 100 * weight, 1)
                if new != spool.get("remaining"):
                    spool["remaining"] = new
                    changed = True
        return changed

    async def _process_printer(self, printer: Printer, event: Event | None) -> None:
        status = self._state(printer, "print_status")
        if status is None:
            return
        job = self.jobs.get(printer.device_id)
        if status in ACTIVE_STATES:
            name = self._state(printer, "subtask_name") or ""
            if job is None or job.get("name") != name:
                job = {"name": name, "started": dt_util.utcnow().isoformat(), "weights": {}, "checked": False,
                       "p0": _num(self._state(printer, "print_progress"), 0)}
                self.jobs[printer.device_id] = job
            weights = self._weights(printer)
            # Right after a new start the sensor can still show the previous job's figures.
            # Identical figures are only trusted if the sensor was updated after the last job ended.
            last = self.jobs.get(f"last_{printer.device_id}") or {}
            stale = False
            if weights and weights == last.get("weights") and last.get("ended"):
                pw = self.hass.states.get(printer.entities.get("print_weight", ""))
                ended = dt_util.parse_datetime(last["ended"])
                stale = pw is None or ended is None or pw.last_updated <= ended
            if weights and not stale:
                job["weights"] = weights
                # Remember which spool feeds which slot now – at the end of the print (or
                # after a restart) the tray data may not be available yet.
                spools = job.setdefault("spools", {})
                for key in weights:
                    tray = printer.tray_by_key(key)
                    if tray is not None:
                        sp, src = self.resolve_tray(tray)
                        if sp is not None and src == "assigned":
                            spools[key] = sp["id"]
            await self._check_bed(printer, job)
            live = status == "running" and self._live_consume(printer, job)
            # Check again whenever the figures change (they can arrive late or be corrected).
            if job["weights"] and job.get("checked") != job["weights"]:
                job["checked"] = dict(job["weights"])
                await self._async_save()
                await self._check_enough(printer, job)
            else:
                await self._async_save()
            if live:
                self._notify_listeners()
            return
        if status in END_STATES and job is not None:
            weights = job.get("weights") or self._weights(printer)
            factor = 1.0
            if status == "failed":
                factor = max(0.0, min(_num(self._state(printer, "print_progress"), 0), 100)) / 100
            self.jobs.pop(printer.device_id, None)
            self.jobs[f"last_{printer.device_id}"] = {
                "name": job.get("name"), "weights": weights, "ended": dt_util.utcnow().isoformat(),
            }
            await self._consume_job(printer, job.get("name") or "", weights, factor, job.get("spools") or {},
                                    job.get("consumed") or {})
            if int(self.options[CONF_USB_DAYS]) > 0:
                async def _later(_now: Any, dev: str = printer.device_id) -> None:
                    await self._usb_auto(dev)

                self._unsubs.append(async_call_later(self.hass, int(os.environ.get("BFM_USB_DELAY", 600)), _later))
            await self._changed(spools_changed=True)

    async def _check_bed(self, printer: Printer, job: dict[str, Any]) -> None:
        """Warn once per job if the bed is set lower than a used spool needs."""
        if job.get("bed_checked") or not job.get("weights"):
            return
        target = _num(self._state(printer, "target_bed_temp"), 0)
        if target <= 0:
            return  # not heating yet
        job["bed_checked"] = True
        worst: tuple[int, str, str] | None = None
        for key in job["weights"]:
            tray = printer.tray_by_key(key)
            if tray is None:
                continue
            spool = self.spools.get((job.get("spools") or {}).get(key, ""))
            if spool is None:
                spool, _src = self.resolve_tray(tray)
            attrs = self._tray_attrs(tray)
            need, _source = self.bed_for(printer, spool, str(attrs.get("filament_id") or ""))
            name = spool["name"] if spool else str(attrs.get("name") or "?")
            if need and target < need - 5 and (worst is None or need > worst[0]):
                worst = (need, name, tray.label)
        await self._async_save()
        if worst is None:
            return
        need, name, label = worst
        number = printer.entities.get("target_bed_temperature")
        if self.options.get(CONF_BED_AUTO) and number and self.can_control(printer):
            try:
                await self.hass.services.async_call("number", "set_value", {"entity_id": number, "value": need},
                                                    blocking=True)
                if self.options.get(CONF_NOTIFY_BED, True):
                    await self.async_send_rich(
                        self.options.get(CONF_NOTIFY_TARGETS, []),
                        t(self.lang, "bed_auto_title", temp=need),
                        [t(self.lang, "bed_auto_line", job=job.get("name") or "", target=round(target), temp=need,
                           name=name, tray=label)], [])
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Raising the bed temperature failed: %s", err)
        if not self.options.get(CONF_NOTIFY_BED, True):
            return
        token = uuid.uuid4().hex[:10]
        self._bed_buttons[token] = (printer.device_id, need)
        buttons = [(t(self.lang, "bed_button", temp=need), token)] if self.can_control(printer) \
            and printer.entities.get("target_bed_temperature") else []
        plate = t(self.lang, "plate_" + self._plate(printer))
        await self.async_send_rich(
            self.options.get(CONF_NOTIFY_TARGETS, []),
            t(self.lang, "bed_title"),
            [t(self.lang, "bed_line", job=job.get("name") or "", target=round(target)),
             t(self.lang, "bed_need", name=name, tray=label, temp=need, plate=plate)],
            buttons,
        )

    async def async_send_rich(self, targets: list[str], title: str, lines: list[str],
                              buttons: list[tuple[str, str]]) -> None:
        """Message with optional buttons (HA app / Telegram), plain text elsewhere."""
        for target in targets:
            try:
                phone, _apple = self._phone_service(target)
                tg = self._telegram_entity(target)
                if phone:
                    await self.hass.services.async_call("notify", phone, {
                        "title": title, "message": "\n".join(lines),
                        "data": {"tag": f"{DOMAIN}_{uuid.uuid4().hex[:4]}", "group": DOMAIN, "channel": "Filament",
                                 "importance": "high",
                                 "actions": [{"action": f"BFM_{tok}", "title": lbl} for lbl, tok in buttons[:3]]},
                    }, blocking=True)
                elif tg:
                    await self.hass.services.async_call("telegram_bot", "send_message", {
                        "entity_id": tg, "message": self._tg_html(title, *lines), "parse_mode": "html",
                        **({"inline_keyboard": [f"{lbl.replace(':', ' ').replace(',', ' ')}:/bfm {tok}" for lbl, tok in buttons]}
                           if buttons else {}),
                    }, blocking=True)
                else:
                    await self._notify_one(target, title, "\n".join(lines))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Notification via %s failed: %s", target, err)

    async def _run_bed_button(self, token: str) -> tuple[str, str]:
        printer_id, temp = self._bed_buttons.pop(token)
        printer = next((p for p in self.printers if p.device_id == printer_id), None)
        if printer is None or not printer.entities.get("target_bed_temperature"):
            return t(self.lang, "btn_expired_title"), t(self.lang, "btn_expired")
        if not self.can_control(printer):
            return "⚠️", t(self.lang, "err_no_control")
        await self.hass.services.async_call("number", "set_value", {
            "entity_id": printer.entities["target_bed_temperature"], "value": temp}, blocking=True)
        return t(self.lang, "bed_done_title", temp=temp), t(self.lang, "bed_done")

    def _live_consume(self, printer: Printer, job: dict[str, Any]) -> bool:
        """Subtract filament while printing, proportional to the print progress."""
        progress = max(0.0, min(_num(self._state(printer, "print_progress"), 0), 100))
        # Right after the start the progress can still show the value of the previous print.
        # In that case wait until it has dropped before subtracting anything.
        if not job.get("progress_ok"):
            if _num(job.get("p0"), 0) < 1 or progress < _num(job.get("p0"), 0):
                job["progress_ok"] = True
            else:
                return False
        consumed = job.setdefault("consumed", {})
        changed = False
        for key, need in (job.get("weights") or {}).items():
            spool = self.spools.get((job.get("spools") or {}).get(key, ""))
            if spool is None:
                continue
            target = round(need * progress / 100, 1)
            delta = round(target - _num(consumed.get(key)), 1)
            if delta >= 0.1:
                spool["remaining"] = max(0.0, round(_num(spool.get("remaining")) - delta, 1))
                spool["last_used"] = dt_util.utcnow().isoformat()
                consumed[key] = target
                changed = True
                if spool["remaining"] < float(self.options[CONF_LOW_THRESHOLD]) and not spool.get("on_list"):
                    self.hass.async_create_task(self._shopping_add(spool))
        return changed

    async def _check_enough(self, printer: Printer, job: dict[str, Any]) -> None:
        lines = []
        warned = job.setdefault("warned", [])
        for key, need in job["weights"].items():
            tray = printer.tray_by_key(key)
            if tray is None:
                continue
            name, rest = self.tray_remaining(tray)
            need = need - _num((job.get("consumed") or {}).get(key))  # part already subtracted
            if rest is not None and rest < need and key not in warned:
                warned.append(key)
                lines.append(t(self.lang, "short_line", tray=tray.label, name=name or "?",
                               need=round(need), rest=round(rest)))
        if lines and self.options[CONF_NOTIFY_INSUFFICIENT]:
            await self.async_notify(
                t(self.lang, "short_title"),
                t(self.lang, "short_msg", job=job.get("name") or "", lines="\n".join(lines)),
            )

    async def _consume_job(
        self, printer: Printer, job_name: str, weights: dict[str, float], factor: float,
        job_spools: dict[str, str], consumed: dict[str, float] | None = None,
    ) -> None:
        consumed = consumed or {}
        lines = []
        low = float(self.options[CONF_LOW_THRESHOLD])
        any_low = False
        for key, grams in weights.items():
            tray = printer.tray_by_key(key)
            if tray is None:
                continue
            used = round(grams * factor, 1)
            if used <= 0:
                continue
            spool, source = self.resolve_tray(tray)
            if job_spools.get(key) in self.spools:
                spool, source = self.spools[job_spools[key]], "assigned"
            if source == "assigned" and spool is not None:
                # part of it was already subtracted live during the print
                rest_to_take = max(0.0, round(used - _num(consumed.get(key)), 1))
                spool["remaining"] = max(0.0, round(_num(spool.get("remaining")) - rest_to_take, 1))
                spool["last_used"] = dt_util.utcnow().isoformat()
                rest = spool["remaining"]
                name = spool["name"]
            elif source == "bambu":
                name, rest = self.tray_remaining(tray)
                if spool is not None:
                    spool["last_used"] = dt_util.utcnow().isoformat()
                    rest = (rest or 0) - used  # AMS updates remain% a bit later
                    spool["remaining"] = max(0.0, round(rest, 1))
            else:
                continue
            is_low = rest is not None and rest < low
            any_low = any_low or is_low
            cost = self._cost(spool, used)
            self._add_stats(used, cost, (spool or {}).get("material") or str(self._tray_attrs(tray).get("type") or "?"))
            lines.append(t(self.lang, "used_line", tray=tray.label, name=name or "?", used=used,
                           rest=round(rest or 0)) + (f" · ≈ {self._money(cost)}" if cost else "")
                         + (" " + t(self.lang, "low_mark") if is_low else ""))
            if is_low and spool is not None:
                await self._shopping_add(spool)
            self.hass.bus.async_fire(EVENT_CONSUMED, {
                "printer": printer.name, "tray": tray.label, "spool_id": spool["id"] if spool else None,
                "name": name, "grams": used, "remaining": rest, "job": job_name,
            })
        if lines:
            self.stats.setdefault(dt_util.now().strftime("%Y-%m"),
                                  {"grams": 0.0, "cost": 0.0, "materials": {}, "prints": 0})["prints"] += 1
        if lines and self.options[CONF_NOTIFY_SUMMARY]:
            title = t(self.lang, "used_title_low" if any_low else "used_title", job=job_name)
            if factor < 1:
                title += " " + t(self.lang, "aborted")
            await self.async_notify(title, "\n".join(lines))

    # ------------------------------------------------------------------ costs, statistics, shopping list
    def _cost(self, spool: dict[str, Any] | None, grams: float) -> float:
        if not spool or _num(spool.get("price")) <= 0 or _num(spool.get("net_weight")) <= 0:
            return 0.0
        return round(_num(spool["price"]) / _num(spool["net_weight"]) * grams, 2)

    def _money(self, value: float) -> str:
        cur = (self.hass.config.currency or "EUR").upper()
        sym = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF", "JPY": "¥"}.get(cur, cur)
        txt = f"{value:.2f}"
        if self.lang == "de":
            txt = txt.replace(".", ",")
        return f"{txt} {sym}" if sym in ("€", "CHF") or len(sym) > 1 else f"{sym}{txt}"

    def _add_stats(self, grams: float, cost: float, material: str) -> None:
        month = dt_util.now().strftime("%Y-%m")
        st = self.stats.setdefault(month, {"grams": 0.0, "cost": 0.0, "materials": {}, "prints": 0})
        st["grams"] = round(st["grams"] + grams, 1)
        st["cost"] = round(st["cost"] + cost, 2)
        st["materials"][material] = round(st["materials"].get(material, 0.0) + grams, 1)

    def month_stats(self, month: str | None = None) -> dict[str, Any]:
        month = month or dt_util.now().strftime("%Y-%m")
        return self.stats.get(month, {"grams": 0.0, "cost": 0.0, "materials": {}, "prints": 0})

    async def _shopping_add(self, spool: dict[str, Any]) -> None:
        """Put an almost empty spool on the chosen to-do / shopping list (once)."""
        todo = self.options.get(CONF_SHOPPING_LIST) or ""
        if not todo or spool.get("on_list"):
            return
        summary = f"🧵 {spool['name']}"
        try:
            resp = await self.hass.services.async_call(
                "todo", "get_items", {"entity_id": todo, "status": "needs_action"}, blocking=True, return_response=True)
            items = (resp or {}).get(todo, {}).get("items", [])
            if not any(str(i.get("summary") or "").startswith(summary) for i in items):
                desc = " · ".join(x for x in (spool.get("vendor"), spool.get("material"),
                                              t(self.lang, "shop_rest", rest=round(_num(spool.get("remaining"))))) if x)
                st = self.hass.states.get(todo)
                # TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM = 64 (the HA shopping list has no descriptions)
                if st is not None and int(st.attributes.get("supported_features", 0)) & 64:
                    data = {"entity_id": todo, "item": summary, "description": desc}
                else:
                    data = {"entity_id": todo, "item": f"{summary} ({desc})" if desc else summary}
                await self.hass.services.async_call("todo", "add_item", data, blocking=True)
            spool["on_list"] = True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not add %s to %s: %s", spool.get("name"), todo, err)

    def _check_restocked(self, spool: dict[str, Any]) -> None:
        if spool.get("on_list") and _num(spool.get("remaining")) >= float(self.options[CONF_LOW_THRESHOLD]):
            spool["on_list"] = False

    # ------------------------------------------------------------------ AMS humidity
    def _dry_suggestion(self, unit) -> tuple[int, int]:
        """Safe drying values for what is loaded: lowest recommended temperature, longest time."""
        temps, hours, pla = [], [], False
        for tr in unit.trays:
            a = self._tray_attrs(tr)
            if not a or a.get("empty"):
                continue
            if str(a.get("type") or "").upper().startswith("PLA"):
                pla = True
            if _num(a.get("dry_temp")) > 0:
                temps.append(int(_num(a["dry_temp"])))
            if _num(a.get("dry_time")) > 0:
                hours.append(int(_num(a["dry_time"])))
        maximum = 85 if unit.model == "AMS HT" else 65
        temp = min(temps) if temps else (45 if pla else 55)
        return max(45, min(maximum, temp)), max(1, min(24, max(hours) if hours else 8))

    @callback
    def _on_humidity(self, printer: Printer, unit) -> None:
        threshold = float(self.options.get(CONF_HUMIDITY) or 0)
        value = _num(self.hass.states.get(unit.entities["humidity"]).state if self.hass.states.get(unit.entities["humidity"]) else None, -1)
        key = unit.device_id
        if threshold <= 0 or value < threshold:
            handle = self._humid_since.pop(key, None)
            if handle:
                handle()
            return
        if key in self._humid_since:
            return
        from homeassistant.helpers.event import async_call_later  # noqa: PLC0415

        async def later(_now) -> None:
            self._humid_since.pop(key, None)
            await self._warn_humidity(printer, unit)

        # only warn if it stays humid for 10 minutes (opening the lid briefly is fine)
        delay = float(os.environ.get("BFM_HUMIDITY_DELAY", "600"))  # env only for tests
        self._humid_since[key] = async_call_later(self.hass, delay, later)

    async def _warn_humidity(self, printer: Printer, unit) -> None:
        st = self.hass.states.get(unit.entities.get("humidity", ""))
        threshold = float(self.options.get(CONF_HUMIDITY) or 0)
        value = _num(st.state if st else None, -1)
        if threshold <= 0 or value < threshold:
            return
        if self.hass.states.get(unit.entities.get("drying", "")) and self.hass.states.get(unit.entities["drying"]).state == "on":
            return
        last = self._humid_warned.get(unit.device_id)
        if last and (dt_util.utcnow() - last).total_seconds() < 12 * 3600:
            return
        self._humid_warned[unit.device_id] = dt_util.utcnow()
        buttons = []
        if unit.model in ("AMS 2 Pro", "AMS HT") and self.can_control(printer):
            temp, hours = self._dry_suggestion(unit)
            token = uuid.uuid4().hex[:10]
            self._dry_buttons[token] = (unit.device_id, temp, hours)
            buttons.append((t(self.lang, "humid_button", temp=temp, hours=hours), token))
        await self.async_send_rich(
            self.options.get(CONF_NOTIFY_TARGETS, []),
            t(self.lang, "humid_title", unit=unit.name),
            [t(self.lang, "humid_line", unit=unit.name, value=round(value), threshold=round(threshold))],
            buttons,
        )

    async def _run_dry_button(self, token: str) -> tuple[str, str]:
        device_id, temp, hours = self._dry_buttons.pop(token)
        printer = next((p for p in self.printers if any(u.device_id == device_id for u in p.units)), None)
        if printer is None:
            return t(self.lang, "btn_expired_title"), t(self.lang, "btn_expired")
        if not self.can_control(printer):
            return "⚠️", t(self.lang, "err_no_control")
        await self.hass.services.async_call(BAMBU_DOMAIN, "start_filament_drying", {
            "device_id": device_id, "temp": temp, "duration": hours, "rotate_tray": False}, blocking=True)
        return t(self.lang, "humid_done_title", temp=temp, hours=hours), t(self.lang, "humid_done")

    # ------------------------------------------------------------------ export / import
    def export_data(self) -> dict[str, Any]:
        return {"format": "bambu_filament_manager", "version": 1, "exported": dt_util.utcnow().isoformat(),
                "spools": [dict(s) for s in self.spools.values()]}

    async def async_import(self, data: dict[str, Any] | list, replace: bool = False) -> dict[str, int]:
        spools = data.get("spools", []) if isinstance(data, dict) else data
        if not isinstance(spools, list):
            raise ServiceValidationError("spools must be a list")
        if replace:
            self.spools = {}
            self.assign = {}
        added = updated = 0
        for raw in spools:
            if not isinstance(raw, dict) or not str(raw.get("name") or "").strip():
                continue
            fields = self._clean_fields(raw)
            existing = self.spools.get(str(raw.get("id") or "")) or next(
                (s for s in self.spools.values() if fields.get("tag") and s.get("tag") == fields.get("tag")), None)
            if existing is not None:
                existing.update(fields)
                updated += 1
                continue
            spool = {"id": str(raw.get("id") or uuid.uuid4().hex[:12]), "name": "", "vendor": "", "material": "",
                     "filament_id": "", "color": "808080FF", "nozzle_min": 190, "nozzle_max": 230,
                     "spool_weight": float(self.options[CONF_DEFAULT_SPOOL_WEIGHT]),
                     "net_weight": float(self.options[CONF_DEFAULT_NET_WEIGHT]), "remaining": 0.0, "tag": "", "note": "",
                     "bambu_uuid": str(raw.get("bambu_uuid") or ""), "created": raw.get("created") or dt_util.utcnow().isoformat()}
            spool.update(fields)
            if spool["id"] in self.spools:
                spool["id"] = uuid.uuid4().hex[:12]
            self.spools[spool["id"]] = spool
            added += 1
        await self._changed(spools_changed=True)
        return {"added": added, "updated": updated}

    # ------------------------------------------------------------------ print history / reprint
    def printer_by_device(self, device_id: str | None) -> Printer | None:
        if not device_id:
            return self.printers[0] if self.printers else None
        for p in self.printers:
            if p.device_id == device_id or any(u.device_id == device_id for u in p.units):
                return p
        return None

    def _cache_dirs(self, printer: Printer) -> list[Path]:
        return history.cache_dirs(self.hass.config.config_dir, dict(self.hass.config.media_dirs), printer.serial)

    @staticmethod
    def _color_dist(a: str, b: str) -> float:
        a, b = norm_color(a), norm_color(b)
        return sum((int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) ** 2 for i in (0, 2, 4)) ** 0.5

    def _loaded_trays(self, printer: Printer) -> list[dict[str, Any]]:
        out = []
        for tray in printer.trays:
            st = self.hass.states.get(tray.entity_id)
            attrs = dict(st.attributes) if st else {}
            if not st or st.state in ("unavailable", "unknown") or attrs.get("empty") or tray.ams_id < 0:
                continue
            name, rest = self.tray_remaining(tray)
            out.append({
                "tray": tray, "color": norm_color(attrs.get("color")), "type": str(attrs.get("type") or ""),
                "filament_id": str(attrs.get("filament_id") or ""), "name": name or attrs.get("name") or "",
                "rest": rest,
            })
        return out

    def match_filaments(self, printer: Printer, filaments: list[dict[str, Any]],
                        chosen: list[str | None] | None = None) -> list[dict[str, Any]]:
        """Pick a slot for every filament of a print, like Bambu Studio does.

        Same filament profile counts most, then the same material, then the closest color.
        Every slot is used only once. `chosen` (tray entity ids, same order) overrides the choice.
        """
        loaded = self._loaded_trays(printer)
        by_entity = {x["tray"].entity_id: x for x in loaded}
        result: dict[int, dict[str, Any] | None] = {}
        used: set[str] = set()
        for i, eid in enumerate(chosen or []):
            if eid and eid in by_entity and i < len(filaments):
                result[i] = by_entity[eid]
                used.add(eid)
        pairs = []
        for i, f in enumerate(filaments):
            if i in result:
                continue
            for x in loaded:
                same_type = bool(f["type"]) and f["type"].upper() == x["type"].upper()
                same_id = bool(f["filament_id"]) and f["filament_id"] == x["filament_id"]
                if not (same_type or same_id):
                    continue
                score = (100 if same_id else 0) + (10 if same_type else 0) + 9 * (1 - self._color_dist(f["color"], x["color"]) / 442)
                pairs.append((score, i, x))
        for _score, i, x in sorted(pairs, key=lambda p: -p[0]):
            if i in result or x["tray"].entity_id in used:
                continue
            result[i] = x
            used.add(x["tray"].entity_id)
        out = []
        for i, f in enumerate(filaments):
            x = result.get(i)
            row = dict(f)
            if x is None:
                row.update(tray=None, label=None, ams_id=None)
            else:
                tray = x["tray"]
                row.update(
                    tray=tray.entity_id, label=tray.label, ams_id=tray.ams_id, tray_color=x["color"],
                    tray_type=x["type"], tray_name=x["name"],
                    rest=None if x["rest"] is None else round(x["rest"], 1),
                    enough=None if x["rest"] is None else x["rest"] >= f["grams"],
                    type_ok=f["type"].upper() == x["type"].upper(),
                    color_ok=self._color_dist(f["color"], x["color"]) < 60,
                )
            out.append(row)
        return out

    async def async_history(self, device_id: str | None = None, limit: int = 30) -> dict[str, Any]:
        printer = self.printer_by_device(device_id)
        if printer is None:
            return {"prints": []}
        dirs = self._cache_dirs(printer)
        prints = await self.hass.async_add_executor_job(history.list_prints, dirs, limit)
        for pr in prints:
            info = pr.get("info")
            if info:
                pr["match"] = self.match_filaments(printer, info["filaments"])
        status = self._state(printer, "print_status")
        return {
            "device_id": printer.device_id,
            "serial": printer.serial,
            "prints": prints,
            "busy": status in ACTIVE_STATES,
            "can_control": self.can_control(printer),
        }

    def _bambu_print_job(self, printer: Printer) -> Any:
        """print_job object of ha-bambulab for FTP check/upload (internal API, may change)."""
        for coord in (self.hass.data.get(BAMBU_DOMAIN) or {}).values():
            get_model = getattr(coord, "get_model", None)
            if not callable(get_model):
                continue
            try:
                model = get_model()
                if str(model.info.serial) == printer.serial:
                    job = model.print_job
                    if hasattr(job, "async_ftp_file_check") and hasattr(job, "async_ftp_upload_file"):
                        return job
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _usb_daily(self, _now: Any) -> None:
        if int(self.options[CONF_USB_DAYS]) > 0:
            for p in list(self.printers):
                await self._usb_auto(p.device_id)

    async def _usb_auto(self, device_id: str) -> None:
        try:
            r = await self.async_clean_usb(device_id)
            if r["deleted"]:
                _LOGGER.info("USB stick cleaned: %s files, %s MB freed", len(r["deleted"]), r["freed_mb"])
        except HomeAssistantError as err:
            _LOGGER.debug("USB cleanup skipped: %s", err)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("USB cleanup failed")

    async def async_clean_usb(self, device_id: str | None = None, dry_run: bool = False,
                              days: int | None = None, keep: int = 5) -> dict[str, Any]:
        """Delete old videos and print files (that HA has cached) from the printer's USB stick."""
        lang = self.lang
        printer = self.printer_by_device(device_id)
        if printer is None:
            raise ServiceValidationError(t(lang, "err_no_printer"))
        if self._state(printer, "online") == "off":
            raise ServiceValidationError(t(lang, "err_offline"))
        if self._state(printer, "print_status") in ACTIVE_STATES:
            raise ServiceValidationError(t(lang, "err_busy"))
        days = int(self.options[CONF_USB_DAYS]) if days is None else days
        if days <= 0:
            raise ServiceValidationError(t(lang, "err_usb_days"))
        job = self._bambu_print_job(printer)
        connect = getattr(getattr(job, "_client", None), "ftp_connection", None)
        if not callable(connect):
            raise HomeAssistantError(t(lang, "err_no_ftp"))
        prints = await self.hass.async_add_executor_job(history.list_prints, self._cache_dirs(printer), 1000)
        cached: set[tuple[str, int]] = set()
        for pr in prints:
            fname = pr["file"].rsplit("/", 1)[-1]
            cached.add((fname, pr["size"]))
            if fname.startswith(f"{pr['size']}-"):
                cached.add((fname.removeprefix(f"{pr['size']}-"), pr["size"]))
        protect = {str(self._state(printer, "gcode_file") or "").rsplit("/", 1)[-1]}
        result = await self.hass.async_add_executor_job(usb.cleanup, connect, cached, days, keep, protect, dry_run)
        result["days"] = days
        return result

    async def async_reprint(
        self, device_id: str | None, file: str, trays: list[str | None] | None = None,
        bed_leveling: bool = True, flow_cali: bool = True, timelapse: bool = False,
    ) -> dict[str, Any]:
        """Print a cached 3MF again with the filaments currently loaded."""
        lang = self.lang
        printer = self.printer_by_device(device_id)
        if printer is None:
            raise ServiceValidationError(t(lang, "err_no_printer"))
        if self._state(printer, "online") == "off":
            raise ServiceValidationError(t(lang, "err_offline"))
        if self._state(printer, "print_status") in ACTIVE_STATES:
            raise ServiceValidationError(t(lang, "err_busy"))
        if not self.can_control(printer):
            raise ServiceValidationError(t(lang, "err_no_control"))
        dirs = self._cache_dirs(printer)
        path = await self.hass.async_add_executor_job(history.resolve, dirs, file)
        if path is None:
            raise ServiceValidationError(t(lang, "err_no_file"))
        info = await self.hass.async_add_executor_job(history.read_info, path)
        if not info or not info["filaments"]:
            raise ServiceValidationError(t(lang, "err_no_info"))
        # a slot can be given as entity id or as label (A1, HT1, Ext)
        if trays:
            labels = {tr.label.upper(): tr.entity_id for tr in printer.trays}
            trays = [labels.get(str(x).upper(), x) if x else None for x in trays]
            loaded = {x["tray"].entity_id for x in self._loaded_trays(printer)}
            if any(x and x not in loaded for x in trays) or len([x for x in trays if x]) != len({x for x in trays if x}):
                raise ServiceValidationError(t(lang, "err_mapping"))
        match = self.match_filaments(printer, info["filaments"], trays)
        for row in match:
            if row["ams_id"] is None:
                raise ServiceValidationError(t(lang, "err_no_match", type=row["type"], color="#" + row["color"][:6]))
            if not row["type_ok"]:
                raise ServiceValidationError(t(lang, "err_type", slot=row["label"], have=row["tray_type"], type=row["type"]))
        mapping = [-1] * max(f["id"] for f in info["filaments"])
        for row in match:
            mapping[row["id"] - 1] = row["ams_id"]
        use_ams = any(x < 254 for x in mapping if x >= 0)

        size = (await self.hass.async_add_executor_job(path.stat)).st_size
        rel = path.relative_to(next(d.resolve() for d in dirs if path.is_relative_to(d.resolve()))).as_posix()
        candidates = history.remote_paths(rel, size)
        remote = candidates[0]
        job = self._bambu_print_job(printer)
        if job is not None:
            remote = None
            for cand in candidates:
                if await job.async_ftp_file_check(cand, size):
                    remote = cand
                    break
            if remote is None:
                remote = candidates[-1]
                _LOGGER.info("Uploading %s to the printer as %s", path.name, remote)
                if not await job.async_ftp_upload_file(str(path), remote):
                    raise HomeAssistantError(t(lang, "err_upload"))
        else:
            _LOGGER.debug("ha-bambulab FTP helpers not found – assuming %s is on the printer", remote)

        data = {
            "device_id": printer.device_id,
            "filepath": remote.lstrip("/"),
            "plate": info["plate"],
            "timelapse": timelapse,
            "bed_leveling": bed_leveling,
            "flow_cali": flow_cali,
            "vibration_cali": False,
            "layer_inspect": False,
            "use_ams": use_ams,
            "ams_mapping": ",".join(str(x) for x in mapping),
        }
        _LOGGER.info("Reprint %s on %s: %s", path.name, printer.name, data)
        await self.hass.services.async_call(BAMBU_DOMAIN, "print_project_file", data, blocking=True)
        return {
            "name": history.display_name(path.name),
            "plate": info["plate"],
            "slots": [{"type": r["type"], "color": r["color"], "grams": r["grams"], "slot": r["label"]} for r in match],
            "ams_mapping": data["ams_mapping"],
        }

    # ------------------------------------------------------------------ export for card
    def as_dict(self) -> dict[str, Any]:
        printers = []
        for p in self.printers:
            d = p.as_dict()
            d["image"] = self.printer_image(p.model)
            d["can_control"] = self.can_control(p)
            d["model_key"] = self._model_key(p)
            d["plate"] = self._plate(p)
            d["job"] = self.jobs.get(p.device_id)
            for u in d["units"]:
                for tr in u["trays"]:
                    obj = next(x for x in p.trays if x.entity_id == tr["entity_id"])
                    spool, source = self.resolve_tray(obj)
                    tr["spool_id"] = spool["id"] if spool else None
                    tr["source"] = source
                    link = self.assign.get(obj.unique_id)
                    tr["stale_link"] = bool(link) and source is None
            printers.append(d)
        return {
            "printers": printers,
            "spools": list(self.spools.values()),
            "pending": self.pending,
            "unknown_tag": self.unknown_tag,
            "low_threshold": self.options[CONF_LOW_THRESHOLD],
            "default_spool_weight": self.options[CONF_DEFAULT_SPOOL_WEIGHT],
            "default_net_weight": self.options[CONF_DEFAULT_NET_WEIGHT],
            "month": self.month_stats(),
            "currency": self._money(0).replace("0,00", "").replace("0.00", "").strip(),
        }

    def catalog_list(self) -> list[dict[str, Any]]:
        out = []
        for fid, info in self.catalog.items():
            out.append({
                "id": fid,
                "name": info.get("name") or fid,
                "vendor": info.get("filament_vendor") or "",
                "type": info.get("filament_type") or "",
                "min": info.get("nozzle_temperature_range_low"),
                "bed": info.get("bed_temperature"),
                "max": info.get("nozzle_temperature_range_high"),
            })
        out.sort(key=lambda x: (x["vendor"] != "Generic", x["vendor"], x["name"]))
        return out
