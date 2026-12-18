"""Older TECO-firmware controllers (positional INPUT pages, no descriptors).

Fixtures in ``sample_data/teco`` are raw captures (windows-1250) from a
controller reporting "TECO Web Server (v11.4)".
"""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from tests.sample_io import read_sample_xml

XCC = Path(__file__).parent.parent / "custom_components" / "xcc"
SAMPLES = Path(__file__).parent / "sample_data"
TECO_SAMPLES = SAMPLES / "teco"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, XCC / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


teco = _load("teco", "teco.py")
EH = _load("xcc_entity_helpers_teco", "entity_helpers.py")


def _pages(names=None):
    names = names or [*teco.TECO_FAST_PAGES, *teco.TECO_SLOW_PAGES]
    return {n: read_sample_xml(TECO_SAMPLES / n) for n in names}


def _by_prop(entities):
    return {e["attributes"]["field_name"]: e for e in entities}


# ---- detection ---------------------------------------------------------------

def test_teco_main_page_detected():
    assert teco.is_teco_page(read_sample_xml(TECO_SAMPLES / "MAIN.XML"))


@pytest.mark.parametrize("sample", ["STAVJED1.XML", "TUV11.XML", "LOGIN.XML", "main.xml"])
def test_current_firmware_pages_not_detected(sample):
    assert not teco.is_teco_page(read_sample_xml(SAMPLES / sample))


def test_empty_and_html_not_detected():
    assert not teco.is_teco_page("")
    assert not teco.is_teco_page(read_sample_xml(SAMPLES / "login-modern.html"))


# ---- catalog -----------------------------------------------------------------

def test_catalog_props_and_registers_unique():
    props = [f.prop for f in teco.TECO_FIELDS]
    regs = [(f.page, f.register) for f in teco.TECO_FIELDS]
    assert len(props) == len(set(props))
    assert len(regs) == len(set(regs))


def test_every_catalog_register_is_on_its_page():
    pages = _pages()
    for f in teco.TECO_FIELDS:
        assert f.register in teco.parse_values(pages[f.page]), (f.prop, f.page)


def test_catalog_pages_are_polled():
    polled = {*teco.TECO_FAST_PAGES, *teco.TECO_SLOW_PAGES}
    assert {f.page for f in teco.TECO_FIELDS} <= polled


def test_catalog_devices_are_kept_by_process_entities():
    # A device key missing from _DEVICE_PRIORITY silently drops its entities.
    assert {f.device for f in teco.TECO_FIELDS} <= set(EH._DEVICE_PRIORITY)


def test_numbers_have_bounds_and_selects_have_options():
    for f in teco.TECO_FIELDS:
        if f.platform == "number":
            assert f.min is not None and f.max is not None and f.step, f.prop
            assert "_REAL_" in f.register, f.prop
        if f.platform == "select":
            assert f.options, f.prop
        if f.platform in ("switch", "binary_sensor"):
            assert "_BOOL_" in f.register, f.prop


# ---- parsing -----------------------------------------------------------------

def test_values_from_captured_pages():
    entities = _by_prop(teco.build_entities(_pages(), "english"))
    assert entities["TECO-C1-ROOM-SETPOINT"]["state"] == "22.5"
    assert entities["TECO-C2-ROOM-SETPOINT"]["state"] == "22.0"
    assert entities["TECO-DHW-MAX-TEMP"]["state"] == "50.0"
    assert entities["TECO-DHW-ENABLED"]["state"] == "1"
    assert entities["TECO-C1-SETBACK-MODE"]["state"] == "1"
    assert entities["TECO-C1-ROOM-INFLUENCE"]["state"] == "2"
    assert entities["TECO-C1-CONTROL-MODE"]["state"] == "Weather curve"
    assert entities["TECO-BIV-HOURS"]["state"] == "66"
    assert len(entities) == len(teco.TECO_FIELDS)


def test_sensor_option_text_follows_language():
    entities = _by_prop(teco.build_entities(_pages(), "czech"))
    assert entities["TECO-C1-CONTROL-MODE"]["state"] == "Ekviterma"
    assert entities["TECO-C1-ROOM-SETPOINT"][
        "attributes"]["friendly_name"] == "Okruh 1 požadovaná teplota v místnosti"


def test_missing_page_yields_no_entities_for_it():
    entities = _by_prop(teco.build_entities(_pages(["TOP1.XML"]), "english"))
    assert "TECO-C1-ROOM-SETPOINT" in entities
    assert "TECO-DHW-MAX-TEMP" not in entities
    # A shared register is only read from its owning page.
    assert "TECO-OUTDOOR-TEMP" not in entities


def test_process_entities_buckets_and_devices():
    configs = teco.entity_configs()
    processed, meta = EH.process_entities(
        teco.build_entities(_pages(), "english"), configs, "english"
    )
    assert "xcc_teco_c1_room_setpoint" in processed["numbers"]
    assert "xcc_teco_dhw_enabled" in processed["switches"]
    assert "xcc_teco_c1_setback_mode" in processed["selects"]
    assert "xcc_teco_dhw_active" in processed["binary_sensors"]
    assert "xcc_teco_outdoor_temp" in processed["sensors"]
    assert meta["xcc_teco_dhw_max_temp"]["device"] == "TUV1"
    assert meta["xcc_teco_c2_room_temp"]["device"] == "OKRUH"
    assert len(processed["entities"]) == len(teco.TECO_FIELDS)


def test_entity_configs_shape():
    configs = teco.entity_configs()
    sp = configs["TECO-C1-ROOM-SETPOINT"]
    assert (sp["min"], sp["max"], sp["step"], sp["unit"]) == (10, 30, 0.5, "°C")
    assert sp["writable"] and sp["entity_type"] == "number"
    mode = configs["TECO-C1-SETBACK-MODE"]
    assert [o["value"] for o in mode["options"]] == ["0", "1", "2"]
    assert not configs["TECO-OUTDOOR-TEMP"]["writable"]


# ---- polling -----------------------------------------------------------------

def test_first_poll_includes_slow_pages():
    pages = teco.pages_to_poll(100.0, None, set())
    assert pages == [*teco.TECO_FAST_PAGES, *teco.TECO_SLOW_PAGES]


def test_slow_pages_wait_for_interval():
    assert teco.pages_to_poll(100.0, 50.0, set()) == list(teco.TECO_FAST_PAGES)
    due = 50.0 + teco.TECO_SLOW_INTERVAL
    assert teco.pages_to_poll(due, 50.0, set())[-len(teco.TECO_SLOW_PAGES):] == list(
        teco.TECO_SLOW_PAGES
    )


def test_written_slow_page_is_refetched_next_poll():
    pages = teco.pages_to_poll(100.0, 50.0, {"TOP1ECO.XML"})
    assert pages == [*teco.TECO_FAST_PAGES, "TOP1ECO.XML"]


def test_main_page_is_never_polled():
    # MAIN.XML is only the setup probe; its labels can't be trusted.
    assert teco.TECO_PROBE_PAGE not in teco.TECO_FAST_PAGES + teco.TECO_SLOW_PAGES


# ---- writes ------------------------------------------------------------------

def test_write_page_routes_to_owning_page():
    assert teco.write_page("TECO-C1-SETBACK-MODE") == "TOP1ECO.XML"
    assert teco.write_page("teco-dhw-max-temp") == "N_TUVn.XML"
    assert teco.write_page("TUVMINIMALNI") is None


def test_client_set_value_posts_to_owning_page():
    pytest.importorskip("aiohttp")
    _load("descriptor_parser", "descriptor_parser.py")
    client_mod = _load("_xcc_client_teco", "xcc_client.py")
    client = client_mod.XCCClient("192.168.1.100", "xcc", "xcc")
    posted = []

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Session:
        def post(self, url, data):
            posted.append((url, data))
            return _Resp()

    client.session = _Session()
    ok = asyncio.run(
        client.set_value("TECO-C1-ROOM-SETPOINT", "21.5", internal_name="__R26171_REAL_.1f")
    )
    assert ok
    assert posted == [("http://192.168.1.100/TOP1.XML", {"__R26171_REAL_.1f": "21.5"})]

