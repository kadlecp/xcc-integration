"""Support for XCC controllers running the older TECO web firmware.

These controllers (web server banner "TECO Web Server", e.g. v11.4) have no
descriptor pages and no ``P`` prop attribute. A data page such as ``TOP1.XML``
is a flat list of ``<INPUT NAME="__R26171_REAL_.1f" VALUE="22.5"/>``; its
labels live in an XSL stylesheet and are bound by position. The stylesheets
are large and fetching them strains the controller, so instead of parsing
them at runtime this module carries a hand-checked catalog keyed by register
NAME (stable across positions), built offline from a captured web UI.

Writes work like the newer firmware: POST ``NAME=value`` to the owning page.

This module is pure (no Home Assistant imports) so it can be unit-tested.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any

CONF_FIRMWARE = "firmware"
FIRMWARE_TECO = "teco"

# Page fetched during setup to recognise this firmware.
TECO_PROBE_PAGE = "MAIN.XML"

# Polled every scan interval.
TECO_FAST_PAGES: tuple[str, ...] = (
    "N_JEDNOT.XML",
    "TOP1.XML",
    "TOP2.XML",
    "N_TUVn.XML",
    "BIVALENC.XML",
)
# Settings pages: polled every TECO_SLOW_INTERVAL, and on the next poll after
# a write to them.
TECO_SLOW_PAGES: tuple[str, ...] = (
    "TOP1ECO.XML",
    "TOP2ECO.XML",
    "TOP1ADP.XML",
    "TUV_UTLN.XML",
)
TECO_SLOW_INTERVAL = 1800  # seconds
# The controller's web server wedges under bursts: one request at a time,
# spaced out, and the poll stops at the first failure.
TECO_REQUEST_GAP = 1.0  # seconds between requests
TECO_BACKOFF = 60  # seconds to stay away after a failed request
# Consecutive failed polls (the first try plus the retry after the back-off)
# before a Repairs issue asks for a power cycle.
TECO_FAILED_POLLS_ALERT = 2

_INPUT_RE = re.compile(r'<INPUT\s+NAME="([^"]*)"\s+VALUE="([^"]*)"', re.IGNORECASE)
_STYLESHEET_RE = re.compile(r"<\?xml-stylesheet[^>]*href=", re.IGNORECASE)


def is_teco_page(content: str) -> bool:
    """True for a TECO data page: positional INPUTs, no P props, an XSL."""
    if not content or not _STYLESHEET_RE.search(content):
        return False
    if re.search(r"<INPUT\b[^>]*\bP=", content, re.IGNORECASE):
        return False
    return bool(_INPUT_RE.search(content))


def parse_values(content: str) -> dict[str, str]:
    """Map register NAME -> VALUE for one data page."""
    return {name: html.unescape(value) for name, value in _INPUT_RE.findall(content)}


@dataclass(frozen=True)
class TecoField:
    """One catalog entry: a controller register exposed as an HA entity."""

    register: str
    prop: str
    page: str  # page the register is read from and written to
    device: str  # sub-device key (must be in entity_helpers._DEVICE_PRIORITY)
    platform: str  # sensor | binary_sensor | switch | number | select
    name_cs: str
    name_en: str
    unit: str | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    # (value, czech text, english text); for a sensor, the state is the text.
    options: tuple[tuple[str, str, str], ...] = ()


_SETBACK = (("0", "Bez útlumu", "No setback"), ("1", "Automatický", "Automatic"), ("2", "Útlumový", "Setback"))
_ROOM_INFLUENCE = (("0", "Bez čidla", "No sensor"), ("1", "Termostat", "Thermostat"), ("2", "Adaptivní", "Adaptive"))
_CONTROL_MODE = (("0", "Ekviterma", "Weather curve"), ("1", "Konstanta", "Constant"))
_OPERATING_MODE = (("0", "Normální", "Normal"), ("1", "Nátopový", "Warm-up"))


def _circuit(n: int, page: str, eco_page: str, regs: dict[str, str]) -> list[TecoField]:
    """Fields of heating circuit ``n`` (TOP1/TOP2 share a layout)."""
    p = f"TECO-C{n}"
    cs, en = f"Okruh {n}", f"Circuit {n}"
    return [
        TecoField(regs["water_target"], f"{p}-WATER-TARGET-TEMP", page, "OKRUH", "sensor",
                  f"{cs} požadovaná teplota vody", f"{en} target water temperature", "°C"),
        TecoField(regs["water"], f"{p}-WATER-TEMP", page, "OKRUH", "sensor",
                  f"{cs} teplota vody", f"{en} water temperature", "°C"),
        TecoField(regs["room"], f"{p}-ROOM-TEMP", page, "OKRUH", "sensor",
                  f"{cs} teplota v místnosti", f"{en} room temperature", "°C"),
        TecoField(regs["room_setpoint"], f"{p}-ROOM-SETPOINT", page, "OKRUH", "number",
                  f"{cs} požadovaná teplota v místnosti", f"{en} room setpoint", "°C", 10, 30, 0.5),
        TecoField(regs["summer_off"], f"{p}-OFF-OUTDOOR-TEMP", page, "OKRUH", "number",
                  f"{cs} vypnout při venkovní teplotě", f"{en} off at outdoor temperature", "°C", -10, 35, 0.5),
        TecoField(regs["enabled"], f"{p}-ENABLED", page, "OKRUH", "switch",
                  f"{cs} zapnut", f"{en} on"),
        TecoField(regs["active"], f"{p}-ACTIVE", page, "OKRUH", "binary_sensor",
                  f"{cs} aktivní", f"{en} active"),
        TecoField(regs["setback_active"], f"{p}-SETBACK-ACTIVE", page, "OKRUH", "binary_sensor",
                  f"{cs} útlum aktivní", f"{en} setback active"),
        TecoField(regs["control_mode"], f"{p}-CONTROL-MODE", page, "OKRUH", "sensor",
                  f"{cs} regulace", f"{en} control mode", options=_CONTROL_MODE),
        TecoField(regs["operating_mode"], f"{p}-OPERATING-MODE", page, "OKRUH", "sensor",
                  f"{cs} režim", f"{en} operating mode", options=_OPERATING_MODE),
        TecoField(regs["setback_mode"], f"{p}-SETBACK-MODE", eco_page, "OKRUH", "select",
                  f"{cs} režim útlumu", f"{en} setback mode", options=_SETBACK),
    ]


TECO_FIELDS: tuple[TecoField, ...] = (
    # Heat pump unit (N_JEDNOT: outdoor unit 1) and system temperatures.
    TecoField("__R59529_REAL_.1f", "TECO-OUTDOOR-TEMP", "BIVALENC.XML", "BIV", "sensor",
              "Venkovní teplota", "Outdoor temperature", "°C"),
    TecoField("__R59767_REAL_.1f", "TECO-WATER-TARGET-TEMP", "BIVALENC.XML", "BIV", "sensor",
              "Požadovaná teplota vody", "Target water temperature", "°C"),
    TecoField("__R59489_REAL_.1f", "TECO-WATER-TEMP", "BIVALENC.XML", "BIV", "sensor",
              "Teplota vody", "Water temperature", "°C"),
    TecoField("__R58219_REAL_.1f", "TECO-HP-POWER-INPUT", "N_JEDNOT.XML", "BIV", "sensor",
              "Příkon TČ", "Heat pump power input", "kW"),
    TecoField("__R58223_REAL_.1f", "TECO-HP-CURRENT", "N_JEDNOT.XML", "BIV", "sensor",
              "Odebíraný proud TČ", "Heat pump current", "A"),
    TecoField("__R58211_REAL_.1f", "TECO-HP-CONDENSATE-TEMP", "N_JEDNOT.XML", "BIV", "sensor",
              "Teplota kondenzátu", "Condensate temperature", "°C"),
    TecoField("__R58199_REAL_.1f", "TECO-HP-SUCTION-TEMP", "N_JEDNOT.XML", "BIV", "sensor",
              "Teplota na sání kompresoru", "Compressor suction temperature", "°C"),
    TecoField("__R58203_REAL_.1f", "TECO-HP-DISCHARGE-TEMP", "N_JEDNOT.XML", "BIV", "sensor",
              "Teplota na výtlaku kompresoru", "Compressor discharge temperature", "°C"),
    TecoField("__R58191_REAL_.1f", "TECO-HP-EVAPORATOR-TEMP", "N_JEDNOT.XML", "BIV", "sensor",
              "Teplota výparníku", "Evaporator temperature", "°C"),
    TecoField("__R58215_INT_d", "TECO-HP-PUMP-POWER", "N_JEDNOT.XML", "BIV", "sensor",
              "Výkon čerpadla", "Pump power", "%"),
    TecoField("__R58229_INT_d", "TECO-HP-FAN-UPPER", "N_JEDNOT.XML", "BIV", "sensor",
              "Otáčky horního ventilátoru", "Upper fan speed", "rpm"),
    TecoField("__R58227_INT_d", "TECO-HP-FAN-LOWER", "N_JEDNOT.XML", "BIV", "sensor",
              "Otáčky dolního ventilátoru", "Lower fan speed", "rpm"),
    # Bivalence (backup heater).
    TecoField("__R14450.1_BOOL_i", "TECO-BIV-ENABLED", "BIVALENC.XML", "BIV", "switch",
              "Bivalence povolena", "Bivalence enabled"),
    TecoField("__R14450.2_BOOL_i", "TECO-BIV-MANUAL", "BIVALENC.XML", "BIV", "switch",
              "Bivalence ruční režim", "Bivalence manual mode"),
    TecoField("__R14450.3_BOOL_i", "TECO-BIV-MANUAL-ON", "BIVALENC.XML", "BIV", "switch",
              "Bivalence ručně zapnuta", "Bivalence manually on"),
    TecoField("__R59759.1_BOOL_i", "TECO-BIV-ACTIVE", "BIVALENC.XML", "BIV", "binary_sensor",
              "Bivalence aktivní", "Bivalence active"),
    TecoField("__R59759.2_BOOL_i", "TECO-BIV-BLOCKED", "BIVALENC.XML", "BIV", "binary_sensor",
              "Bivalence blokována", "Bivalence blocked"),
    TecoField("__R14463_REAL_.1f", "TECO-BIV-HYSTERESIS", "BIVALENC.XML", "BIV", "number",
              "Bivalence hystereze spínání", "Bivalence switching hysteresis", "°C", 0.5, 10, 0.1),
    TecoField("__R14467_REAL_.1f", "TECO-BIV-MAX-OUTDOOR-TEMP", "BIVALENC.XML", "BIV", "number",
              "Bivalence maximální venkovní teplota", "Bivalence max outdoor temperature", "°C", -30, 30, 0.5),
    TecoField("__R14471_REAL_.1f", "TECO-BIV-OUTDOOR-HYSTERESIS", "BIVALENC.XML", "BIV", "number",
              "Bivalence hystereze k venkovní teplotě", "Bivalence outdoor hysteresis", "°C", 0, 10, 0.1),
    TecoField("__R764_UINT_u", "TECO-BIV-HOURS", "BIVALENC.XML", "BIV", "sensor",
              "Bivalence motohodiny", "Bivalence operating hours", "h"),
    # Heating circuits. Circuit 2's registers sit at circuit 1's + 2460.
    *_circuit(1, "TOP1.XML", "TOP1ECO.XML", {
        "water_target": "__R63944_REAL_.1f", "water": "__R26509_REAL_.1f",
        "room": "__R26505_REAL_.1f", "room_setpoint": "__R26171_REAL_.1f",
        "summer_off": "__R26167_REAL_.1f", "enabled": "__R26161.0_BOOL_i",
        "active": "__R63948.0_BOOL_i", "setback_active": "__R63948.1_BOOL_i",
        "control_mode": "__R26161.2_BOOL_i", "operating_mode": "__R26469.0_BOOL_i",
        "setback_mode": "__R26600_USINT_u",
    }),
    TecoField("__R26599_USINT_u", "TECO-C1-ROOM-INFLUENCE", "TOP1ADP.XML", "OKRUH", "select",
              "Okruh 1 vliv prostoru", "Circuit 1 room influence", options=_ROOM_INFLUENCE),
    *_circuit(2, "TOP2.XML", "TOP2ECO.XML", {
        "water_target": "__R63976_REAL_.1f", "water": "__R28969_REAL_.1f",
        "room": "__R28965_REAL_.1f", "room_setpoint": "__R28631_REAL_.1f",
        "summer_off": "__R28627_REAL_.1f", "enabled": "__R28621.0_BOOL_i",
        "active": "__R63980.0_BOOL_i", "setback_active": "__R63980.1_BOOL_i",
        "control_mode": "__R28621.2_BOOL_i", "operating_mode": "__R28929.0_BOOL_i",
        "setback_mode": "__R29060_USINT_u",
    }),
    # Hot water.
    TecoField("__R140385_REAL_.1f", "TECO-DHW-TARGET-TEMP", "N_TUVn.XML", "TUV1", "sensor",
              "Požadovaná teplota TUV", "Hot water target temperature", "°C"),
    TecoField("__R59501_REAL_.1f", "TECO-DHW-TEMP", "N_TUVn.XML", "TUV1", "sensor",
              "Teplota TUV", "Hot water temperature", "°C"),
    TecoField("__R14479_REAL_.1f", "TECO-DHW-MAX-TEMP", "N_TUVn.XML", "TUV1", "number",
              "TUV maximální teplota", "Hot water maximum temperature", "°C", 20, 65, 0.5),
    TecoField("__R14483_REAL_.1f", "TECO-DHW-MIN-TEMP", "N_TUVn.XML", "TUV1", "number",
              "TUV minimální teplota", "Hot water minimum temperature", "°C", 20, 65, 0.5),
    TecoField("__R13780.3_BOOL_i", "TECO-DHW-ENABLED", "N_TUVn.XML", "TUV1", "switch",
              "TUV zapnuta", "Hot water on"),
    TecoField("__R63972.0_BOOL_i", "TECO-DHW-ACTIVE", "N_TUVn.XML", "TUV1", "binary_sensor",
              "TUV aktivní", "Hot water active"),
    TecoField("__R63972.1_BOOL_i", "TECO-DHW-SETBACK-ACTIVE", "N_TUVn.XML", "TUV1", "binary_sensor",
              "TUV útlum aktivní", "Hot water setback active"),
    TecoField("__R64602.0_BOOL_i", "TECO-DHW-CIRCULATION-ACTIVE", "N_TUVn.XML", "TUV1", "binary_sensor",
              "Cirkulace aktivní", "Circulation active"),
    TecoField("__R14656.0_BOOL_i", "TECO-DHW-CIRCULATION-ENABLED", "N_TUVn.XML", "TUV1", "binary_sensor",
              "Cirkulace povolena", "Circulation enabled"),
    TecoField("__R64602.2_BOOL_i", "TECO-DHW-SANITATION-ACTIVE", "N_TUVn.XML", "TUV1", "binary_sensor",
              "Sanitace aktivní", "Sanitation active"),
    TecoField("__R37977.0_BOOL_i", "TECO-DHW-SANITATION-ENABLED", "N_TUVn.XML", "TUV1", "binary_sensor",
              "Sanitace povolena", "Sanitation enabled"),
    TecoField("__R28445_USINT_u", "TECO-DHW-SETBACK-MODE", "TUV_UTLN.XML", "TUV1", "select",
              "TUV režim útlumu", "Hot water setback mode", options=_SETBACK),
    TecoField("__R14487_REAL_.1f", "TECO-DHW-SETBACK-MAX-TEMP", "TUV_UTLN.XML", "TUV1", "number",
              "TUV útlumová maximální teplota", "Hot water setback maximum temperature", "°C", 20, 65, 0.5),
    TecoField("__R14491_REAL_.1f", "TECO-DHW-SETBACK-MIN-TEMP", "TUV_UTLN.XML", "TUV1", "number",
              "TUV útlumová minimální teplota", "Hot water setback minimum temperature", "°C", 20, 65, 0.5),
)

_BY_PROP: dict[str, TecoField] = {f.prop: f for f in TECO_FIELDS}

_WRITABLE = frozenset({"switch", "number", "select"})
_DEVICE_CLASS = {"°C": "temperature", "kW": "power", "A": "current"}


def pages_to_poll(now: float, last_slow_poll: float | None, dirty: set[str]) -> list[str]:
    """Pages for this poll: the fast set, plus the slow set when it is due,
    plus any slow page written since its last fetch."""
    if last_slow_poll is None or now - last_slow_poll >= TECO_SLOW_INTERVAL:
        return [*TECO_FAST_PAGES, *TECO_SLOW_PAGES]
    return [*TECO_FAST_PAGES, *(p for p in TECO_SLOW_PAGES if p in dirty)]


def write_page(prop: str) -> str | None:
    """Page a TECO prop is written to, or None for a non-TECO prop."""
    field = _BY_PROP.get(prop.upper())
    return field.page if field else None


def _data_type(field: TecoField) -> str:
    if field.options and field.platform == "sensor":
        return "string"
    if "_BOOL_" in field.register:
        return "boolean"
    return "numeric"


def entity_configs() -> dict[str, dict[str, Any]]:
    """Descriptor-style configs keyed by prop, as the platforms expect."""
    configs: dict[str, dict[str, Any]] = {}
    for f in TECO_FIELDS:
        config: dict[str, Any] = {
            "prop": f.prop,
            "friendly_name": f.name_cs,
            "friendly_name_en": f.name_en,
            "entity_type": f.platform,
            "writable": f.platform in _WRITABLE,
            "data_type": _data_type(f),
            "page": f.page,
        }
        if f.unit:
            config["unit"] = f.unit
            if f.unit in _DEVICE_CLASS:
                config["device_class"] = _DEVICE_CLASS[f.unit]
        if f.platform == "number":
            config.update(min=f.min, max=f.max, step=f.step)
        if f.platform == "select":
            config["options"] = [
                {"value": v, "text": cs, "text_en": en} for v, cs, en in f.options
            ]
        configs[f.prop] = config
    return configs


def build_entities(pages: dict[str, str], language: str) -> list[dict[str, Any]]:
    """Turn fetched page contents into raw entities (``parse_xml_entities`` shape).

    A field is emitted only when its own page was fetched and carries its
    register, so a value never comes from the wrong page.
    """
    values = {page: parse_values(content) for page, content in pages.items()}
    english = language == "english"
    entities: list[dict[str, Any]] = []
    for f in TECO_FIELDS:
        value = values.get(f.page, {}).get(f.register)
        if value is None:
            continue
        state = value
        if f.platform == "sensor" and f.options:
            for v, cs, en in f.options:
                if v == value:
                    state = en if english else cs
                    break
        elif f.platform in ("switch", "binary_sensor"):
            state = "1" if value == "1" else "0"
        entities.append({
            "entity_id": f"xcc_{f.prop.lower().replace('-', '_')}",
            "entity_type": f.platform,
            "state": state,
            "attributes": {
                "page": f.page,
                "field_name": f.prop,
                "prop": f.prop,
                "friendly_name": f.name_en if english else f.name_cs,
                "internal_name": f.register,
                "data_type": _data_type(f),
                "device_key": f.device,
                "value": state,
                **({"unit": f.unit} if f.unit else {}),
            },
        })
    return entities
