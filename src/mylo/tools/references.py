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

"""Find where entities and devices are used before something disables or removes them.

Scans the YAML files Mylo and the HA editors write (configuration,
automations, scripts, scenes, packages) and every storage-mode dashboard,
reading each source once however many terms are checked.

A term is any id that can appear in config: an entity_id, but also the
hex ids that UI-built device triggers, conditions and actions use
(``device_id: <device id>``, ``entity_id: <entity registry id>``) and
that never contain the ``sensor.foo`` string.

Matching is whole-id: ``sensor.door`` does not match ``sensor.door_battery``
or ``binary_sensor.door``, but does match ``states.sensor.door.state``.

The result says which sources were scanned, so "nothing found" is read
as "nothing in these places", not "safe".
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from mylo.files.manager import exists, read_text
from mylo.ha.ws_client import CommandError, CommandTimeout
from mylo.tools.context import ToolContext

_YAML_FILES = ("configuration.yaml", "automations.yaml", "scripts.yaml", "scenes.yaml")


async def find_references(ctx: ToolContext, terms: dict[str, str]) -> dict[str, Any]:
    """Scan for ``terms`` (search id → label to report it under).

    Several ids can share a label (an entity_id and its registry id both
    report under the entity_id). Returns ``{"found": {label: [location]},
    "scanned": [source]}``; labels with no hits are left out of ``found``.
    """
    sources = _yaml_sources(ctx.config.ha_config_dir) + await _dashboard_sources(ctx)
    scanned = [_source_name(loc) for loc, _text in sources]
    if not terms:
        return {"found": {}, "scanned": scanned}
    patterns = [(_pattern(term), label) for term, label in terms.items() if term]
    found: dict[str, list[dict[str, Any]]] = {}
    for location, text in sources:
        per_label: dict[str, int] = {}
        for pattern, label in patterns:
            count = len(pattern.findall(text))
            if count:
                per_label[label] = per_label.get(label, 0) + count
        for label, count in per_label.items():
            found.setdefault(label, []).append({**location, "occurrences": count})
    return {"found": found, "scanned": scanned}


def entity_terms(ctx: ToolContext, entity_ids: list[str]) -> dict[str, str]:
    """Search terms for entities: the entity_id and its registry id."""
    terms: dict[str, str] = {}
    for eid in entity_ids:
        terms[eid] = eid
        entry = ctx.registries.entities.get(eid)
        if entry is not None and entry.registry_id:
            terms[entry.registry_id] = eid
    return terms


def _pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")


def _source_name(location: dict[str, Any]) -> str:
    if location["type"] == "yaml_file":
        return str(location["path"])
    return f"dashboard:{location['dashboard']}"


def _yaml_sources(config_dir: Path) -> list[tuple[dict[str, Any], str]]:
    paths = [config_dir / name for name in _YAML_FILES]
    packages = config_dir / "packages"
    if packages.is_dir():
        paths += sorted(packages.rglob("*.yaml"))
    out: list[tuple[dict[str, Any], str]] = []
    for path in paths:
        if exists(path):
            rel = str(path.relative_to(config_dir))
            out.append(({"type": "yaml_file", "path": rel}, read_text(path)))
    return out


async def _dashboard_sources(ctx: ToolContext) -> list[tuple[dict[str, Any], str]]:
    try:
        dashboards = await ctx.ws_client.send_command("lovelace/dashboards/list")
    except (CommandError, CommandTimeout):
        dashboards = []
    url_paths: list[str | None] = [None]
    for d in dashboards or []:
        if isinstance(d, dict) and d.get("url_path"):
            url_paths.append(d["url_path"])
    out: list[tuple[dict[str, Any], str]] = []
    for url_path in url_paths:
        try:
            config = await ctx.ws_client.send_command("lovelace/config", url_path=url_path)
        except (CommandError, CommandTimeout):
            continue  # YAML-mode or auto-generated dashboard: nothing stored to scan.
        out.append(
            (
                {"type": "dashboard", "dashboard": url_path or "default"},
                json.dumps(config, default=str),
            )
        )
    return out
