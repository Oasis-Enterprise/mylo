# Copyright 2026 Maxwell Monson / Oasis Enterprise LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""In-memory cache of HA's entity / device / area / label registries.

The registries are fetched on every READY transition (initial connect and
after reconnects) and refreshed whenever HA emits a ``*_registry_updated``
event. Refresh strategy is "refetch the whole list" — simple, correct, and
these events are rare (minutes or hours apart in normal operation).

The :class:`Registries` cache is safe to read from any coroutine: all mutation
happens inside a single asyncio task (the event dispatcher), so readers see
consistent snapshots between events.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from mylo.ha.ws_client import CommandError, CommandTimeout, HaWsClient, Subscription
from mylo.logging_setup import get_logger

log = get_logger(__name__)


def _registry_fetch_timeout() -> float:
    """Generous fixed backstop for a registry list fetch.

    With event dispatch off the read loop (no deadlock) and registry storms
    coalesced, the list returns in seconds; this is only a backstop against a
    genuinely wedged HA, not a per-size knob.
    """
    return 120.0


@dataclass(frozen=True, slots=True)
class EntityEntry:
    entity_id: str
    name: str | None
    original_name: str | None
    platform: str | None
    device_id: str | None
    area_id: str | None
    labels: tuple[str, ...]
    disabled_by: str | None
    hidden_by: str | None
    # Why: when True and ``name`` is unset, HA builds the displayed name from
    # the device name, so renaming the device renames this entity on screen.
    has_entity_name: bool = False
    icon: str | None = None
    # Why: UI-built device triggers/actions reference entities by this id,
    # not by entity_id, so reference scans need it.
    registry_id: str | None = None

    @property
    def friendly_name(self) -> str:
        return self.name or self.original_name or self.entity_id

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> EntityEntry:
        labels = raw.get("labels") or []
        return cls(
            entity_id=raw["entity_id"],
            name=raw.get("name"),
            original_name=raw.get("original_name"),
            platform=raw.get("platform"),
            device_id=raw.get("device_id"),
            area_id=raw.get("area_id"),
            labels=tuple(labels),
            disabled_by=raw.get("disabled_by"),
            hidden_by=raw.get("hidden_by"),
            has_entity_name=bool(raw.get("has_entity_name", False)),
            icon=raw.get("icon"),
            registry_id=raw.get("id"),
        )


@dataclass(frozen=True, slots=True)
class DeviceEntry:
    id: str
    name: str | None
    name_by_user: str | None
    manufacturer: str | None
    model: str | None
    area_id: str | None
    labels: tuple[str, ...]
    disabled_by: str | None
    config_entries: tuple[str, ...] = ()

    @property
    def display_name(self) -> str:
        return self.name_by_user or self.name or self.id

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> DeviceEntry:
        labels = raw.get("labels") or []
        return cls(
            id=raw["id"],
            name=raw.get("name"),
            name_by_user=raw.get("name_by_user"),
            manufacturer=raw.get("manufacturer"),
            model=raw.get("model"),
            area_id=raw.get("area_id"),
            labels=tuple(labels),
            disabled_by=raw.get("disabled_by"),
            # Why: newer HA gives each device one ``config_entry_id`` and keeps
            # ``config_entries`` only for compatibility (going away in 2027.8).
            config_entries=tuple(
                raw.get("config_entries")
                or ([raw["config_entry_id"]] if raw.get("config_entry_id") else [])
            ),
        )


@dataclass(frozen=True, slots=True)
class AreaEntry:
    area_id: str
    name: str
    floor_id: str | None
    labels: tuple[str, ...]

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> AreaEntry:
        labels = raw.get("labels") or []
        return cls(
            area_id=raw["area_id"],
            name=raw.get("name", raw["area_id"]),
            floor_id=raw.get("floor_id"),
            labels=tuple(labels),
        )


@dataclass(frozen=True, slots=True)
class LabelEntry:
    label_id: str
    name: str
    color: str | None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> LabelEntry:
        return cls(
            label_id=raw["label_id"],
            name=raw.get("name", raw["label_id"]),
            color=raw.get("color"),
        )


@dataclass(frozen=True, slots=True)
class FloorEntry:
    floor_id: str
    name: str
    level: int | None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> FloorEntry:
        return cls(
            floor_id=raw["floor_id"],
            name=raw.get("name", raw["floor_id"]),
            level=raw.get("level"),
        )


@dataclass(slots=True)
class Registries:
    """Live cache of HA registries. Created via :meth:`attach`."""

    entities: dict[str, EntityEntry] = field(default_factory=dict)
    devices: dict[str, DeviceEntry] = field(default_factory=dict)
    areas: dict[str, AreaEntry] = field(default_factory=dict)
    labels: dict[str, LabelEntry] = field(default_factory=dict)
    floors: dict[str, FloorEntry] = field(default_factory=dict)

    _client: HaWsClient | None = None
    _refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _loaded_event: asyncio.Event = field(default_factory=asyncio.Event)
    _subs: list[Subscription] = field(default_factory=list)
    _last_full_refresh: float = 0.0

    # Debounce window for full refreshes in seconds. Initial ``attach()`` and
    # the client's own ``_post_ready_setup`` can both try to refresh back-to-
    # back on startup; the second one is wasted work.
    _REFRESH_DEBOUNCE: float = 0.5

    # Debounce + coalescing for ``*_registry_updated`` events. A busy
    # instance can fire dozens in a burst; each one used to trigger a full
    # refetch. Collapse a burst into a single refetch after a quiet window.
    _REFRESH_FOR_DEBOUNCE: float = 0.3
    _pending_refreshes: set[str] = field(default_factory=set)
    _refresh_for_task: asyncio.Task[None] | None = None

    # ─── Lifecycle ──────────────────────────────────────────────────────────

    @classmethod
    async def attach(cls, client: HaWsClient) -> Registries:
        """Bind to a client: initial fetch on ready + live updates thereafter."""
        reg = cls()
        reg._client = client
        client.on_ready(reg._on_client_ready)
        # If the client is already ready (unusual but possible), fetch now.
        if client.state.value == "ready":
            await reg.refresh()
            reg._loaded_event.set()
        for event_type in (
            "entity_registry_updated",
            "device_registry_updated",
            "area_registry_updated",
            "label_registry_updated",
            "floor_registry_updated",
        ):
            sub = await client.subscribe_events(event_type, reg._make_handler(event_type))
            reg._subs.append(sub)
        return reg

    async def wait_loaded(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        # Public API: callers pass a timeout; we map it to asyncio.wait_for.
        await asyncio.wait_for(self._loaded_event.wait(), timeout=timeout)

    async def _on_client_ready(self) -> None:
        await self.refresh()
        self._loaded_event.set()

    def _make_handler(self, event_type: str) -> Callable[[dict[str, Any]], Awaitable[None]]:
        async def handler(event: dict[str, Any]) -> None:
            log.debug("ha.registries.event", event_type=event_type)
            # A targeted delta would be faster but HA's payload format differs
            # per registry and changes between versions. Refetching is cheap
            # and never wrong.
            await self.refresh_for(event_type)

        return handler

    # ─── Fetch ──────────────────────────────────────────────────────────────

    async def _fetch_all(self, timeout: float) -> tuple[Any, Any, Any, Any]:  # noqa: ASYNC109
        assert self._client is not None
        return await asyncio.gather(
            self._client.send_command("config/entity_registry/list", timeout=timeout),
            self._client.send_command("config/device_registry/list", timeout=timeout),
            self._client.send_command("config/area_registry/list", timeout=timeout),
            self._client.send_command("config/label_registry/list", timeout=timeout),
        )

    async def _fetch_floors(self, timeout: float) -> None:  # noqa: ASYNC109
        # Why: separate from _fetch_all and failure-tolerant — floors are
        # optional context, and a refresh must never fail because of them.
        assert self._client is not None
        try:
            raw = await self._client.send_command("config/floor_registry/list", timeout=timeout)
        except (CommandError, CommandTimeout, TimeoutError):
            log.warning("ha.registries.floors_unavailable")
            return
        self._replace_floors(raw)

    async def refresh(self, *, force: bool = False) -> None:
        async with self._refresh_lock:
            now = time.monotonic()
            if not force and (now - self._last_full_refresh) < self._REFRESH_DEBOUNCE:
                log.debug("ha.registries.refresh_skipped_debounced")
                return
            timeout = _registry_fetch_timeout()
            try:
                entities_raw, devices_raw, areas_raw, labels_raw = await self._fetch_all(timeout)
            except (CommandTimeout, TimeoutError):
                log.warning("ha.registries.refresh_timeout_retrying", timeout=timeout)
                try:
                    entities_raw, devices_raw, areas_raw, labels_raw = await self._fetch_all(
                        timeout * 2
                    )
                except (CommandTimeout, TimeoutError):
                    # Degrade: keep the warm registry rather than clearing it.
                    log.error("ha.registries.refresh_failed_keeping_warm")
                    return
            self._replace_entities(entities_raw)
            self._replace_devices(devices_raw)
            self._replace_areas(areas_raw)
            self._replace_labels(labels_raw)
            await self._fetch_floors(timeout)
            self._last_full_refresh = time.monotonic()
            log.info(
                "ha.registries.loaded",
                entities=len(self.entities),
                devices=len(self.devices),
                areas=len(self.areas),
                labels=len(self.labels),
                floors=len(self.floors),
            )

    async def refresh_for(self, event_type: str) -> None:
        # Record the event and schedule a single coalesced flush; a burst of
        # events collapses into one refetch after the debounce window.
        self._pending_refreshes.add(event_type)
        if self._refresh_for_task is None or self._refresh_for_task.done():
            self._refresh_for_task = asyncio.create_task(self._flush_refreshes())

    async def _flush_refreshes(self) -> None:
        await asyncio.sleep(self._REFRESH_FOR_DEBOUNCE)
        pending = self._pending_refreshes
        self._pending_refreshes = set()
        assert self._client is not None
        timeout = _registry_fetch_timeout()
        try:
            if "entity_registry_updated" in pending:
                self._replace_entities(
                    await self._client.send_command("config/entity_registry/list", timeout=timeout)
                )
            if "device_registry_updated" in pending:
                self._replace_devices(
                    await self._client.send_command("config/device_registry/list", timeout=timeout)
                )
            if "area_registry_updated" in pending:
                self._replace_areas(
                    await self._client.send_command("config/area_registry/list", timeout=timeout)
                )
            if "label_registry_updated" in pending:
                self._replace_labels(
                    await self._client.send_command("config/label_registry/list", timeout=timeout)
                )
            if "floor_registry_updated" in pending:
                await self._fetch_floors(timeout)
        except (CommandTimeout, TimeoutError):
            # Degrade: a slow registry refresh keeps the warm copy.
            log.warning("ha.registries.refresh_for_timeout_keeping_warm", pending=sorted(pending))
        # Events that arrived during the fetch get their own debounced flush.
        if self._pending_refreshes:
            self._refresh_for_task = asyncio.create_task(self._flush_refreshes())

    def _replace_entities(self, raw: Any) -> None:
        items = raw if isinstance(raw, list) else []
        self.entities = {e["entity_id"]: EntityEntry.from_raw(e) for e in items}

    def _replace_devices(self, raw: Any) -> None:
        items = raw if isinstance(raw, list) else []
        self.devices = {d["id"]: DeviceEntry.from_raw(d) for d in items}

    def _replace_areas(self, raw: Any) -> None:
        items = raw if isinstance(raw, list) else []
        self.areas = {a["area_id"]: AreaEntry.from_raw(a) for a in items}

    def _replace_labels(self, raw: Any) -> None:
        items = raw if isinstance(raw, list) else []
        self.labels = {el["label_id"]: LabelEntry.from_raw(el) for el in items}

    def _replace_floors(self, raw: Any) -> None:
        items = raw if isinstance(raw, list) else []
        self.floors = {f["floor_id"]: FloorEntry.from_raw(f) for f in items}

    # ─── Read helpers ───────────────────────────────────────────────────────

    def entities_by_area(self, area_id: str) -> list[EntityEntry]:
        return [e for e in self.entities.values() if e.area_id == area_id]

    def entities_by_domain(self, domain: str) -> list[EntityEntry]:
        return [e for e in self.entities.values() if e.domain == domain]

    def domain_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for e in self.entities.values():
            counts[e.domain] = counts.get(e.domain, 0) + 1
        return counts

    def unassigned_entities(self) -> list[EntityEntry]:
        """Entities not assigned to any area (directly or via their device)."""
        device_area = {d.id: d.area_id for d in self.devices.values()}
        out = []
        for e in self.entities.values():
            if e.area_id:
                continue
            if e.device_id and device_area.get(e.device_id):
                continue
            out.append(e)
        return out
