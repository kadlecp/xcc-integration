"""TECO-firmware coordinator polling and setup detection (needs Home Assistant).

The pure catalog/parsing side is covered by ``test_teco_firmware.py``.
"""

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.xcc import teco
from tests.sample_io import read_sample_xml

TECO_SAMPLES = Path(__file__).parent / "sample_data" / "teco"


class _FetchError(Exception):
    pass


class _FakeClient:
    """Serves captured pages; ``fail`` names pages that raise."""

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.fetched = []

    async def fetch_page(self, page):
        self.fetched.append(page)
        if page in self.fail:
            raise _FetchError(f"Failed to fetch {page}: 500")
        path = TECO_SAMPLES / page
        if not path.exists():
            raise _FetchError(f"Failed to fetch {page}: 404")
        return read_sample_xml(path)


def _teco_coordinator(monkeypatch, client):
    """A real coordinator on a stub hass; Repairs issues land in ``issues``."""
    from datetime import timedelta
    from types import SimpleNamespace

    from custom_components.xcc import coordinator as coord_mod

    entry = SimpleNamespace(
        data={"ip_address": "192.168.1.100", "username": "xcc", "password": "xcc",
              "scan_interval": 120, "firmware": "teco"},
        options={"scan_interval": 60},
        entry_id="teco-test",
    )
    issues = {}
    monkeypatch.setattr(coord_mod.ir, "async_create_issue",
                        lambda hass, domain, issue_id, **kw: issues.__setitem__(issue_id, kw))
    monkeypatch.setattr(coord_mod.ir, "async_delete_issue",
                        lambda hass, domain, issue_id: issues.pop(issue_id, None))
    retries = []

    def fake_init(self, hass, logger, *, config_entry, name, update_interval):
        self.hass, self.update_interval, self.data = hass, update_interval, None

    monkeypatch.setattr(coord_mod.DataUpdateCoordinator, "__init__", fake_init)
    coordinator = coord_mod.XCCDataUpdateCoordinator(SimpleNamespace(), entry)
    monkeypatch.setattr(coordinator, "_schedule_teco_retry", retries.append)
    coordinator._client = client
    assert coordinator.update_interval == timedelta(seconds=60)  # options win
    return coordinator, issues, retries


@pytest.fixture
def no_gap(monkeypatch):
    monkeypatch.setattr(teco, "TECO_REQUEST_GAP", 0)


@pytest.mark.asyncio
async def test_coordinator_polls_teco_pages(monkeypatch, no_gap):
    client = _FakeClient()
    coordinator, _, _ = _teco_coordinator(monkeypatch, client)

    data = await coordinator._async_update_data()

    assert client.fetched == [*teco.TECO_FAST_PAGES, *teco.TECO_SLOW_PAGES]
    assert data["numbers"]["xcc_teco_c1_room_setpoint"]["state"] == "22.5"
    assert coordinator.get_entity_type("TECO-DHW-ENABLED") == "switch"
    assert coordinator.is_writable("TECO-C1-SETBACK-MODE")

    client.fetched.clear()
    coordinator._last_update_time = 0
    data = await coordinator._async_update_data()
    assert client.fetched == list(teco.TECO_FAST_PAGES)
    # Slow-page values survive the polls that skip them.
    assert data["selects"]["xcc_teco_c1_setback_mode"]["state"] == "1"


@pytest.mark.asyncio
async def test_coordinator_stops_at_first_failure_and_alerts(monkeypatch, no_gap):
    client = _FakeClient()
    coordinator, issues, retries = _teco_coordinator(monkeypatch, client)
    coordinator.data = await coordinator._async_update_data()
    issue = "teco_unresponsive_192.168.1.100"

    client.fail = {"TOP1.XML"}
    client.fetched.clear()
    coordinator._last_update_time = 0
    data = await coordinator._async_update_data()
    assert client.fetched == ["N_JEDNOT.XML", "TOP1.XML"]  # stopped at the failure
    assert data["numbers"]["xcc_teco_c1_room_setpoint"]["state"] == "22.5"
    assert issue not in issues  # one failure: no alert
    assert retries == [teco.TECO_BACKOFF]  # retry exactly one back-off later

    # During the back-off nothing is requested.
    client.fetched.clear()
    coordinator._last_update_time = 0
    await coordinator._async_update_data()
    assert client.fetched == []

    # The retry after the back-off fails too: ask for a power cycle.
    coordinator._teco_backoff_until = 0
    coordinator._last_update_time = 0
    await coordinator._async_update_data()
    assert issues[issue]["translation_key"] == "teco_unresponsive"

    # Recovery clears it.
    client.fail = set()
    coordinator._teco_backoff_until = 0
    coordinator._last_update_time = 0
    await coordinator._async_update_data()
    assert issue not in issues


@pytest.mark.asyncio
async def test_config_flow_detects_teco(monkeypatch):
    from custom_components.xcc import config_flow

    class _Client(_FakeClient):
        def __init__(self, **kwargs):
            super().__init__()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("custom_components.xcc.xcc_client.XCCClient", _Client)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(config_flow.asyncio, "sleep", lambda *_: real_sleep(0))
    info = await config_flow.validate_input(None, {
        "ip_address": "192.168.1.100", "username": "xcc", "password": "xcc",
        "scan_interval": 120,
    })
    assert info["firmware"] == "teco"


@pytest.mark.asyncio
async def test_config_flow_current_firmware_unchanged(monkeypatch):
    """stavjed.xml answers: no MAIN.XML probe, no firmware key."""
    from custom_components.xcc import config_flow

    fetched = []

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def fetch_page(self, page):
            fetched.append(page)
            return "<PAGE/>"

    monkeypatch.setattr("custom_components.xcc.xcc_client.XCCClient", _Client)
    info = await config_flow.validate_input(None, {
        "ip_address": "192.168.1.100", "username": "xcc", "password": "xcc",
        "scan_interval": 120,
    })
    assert info["firmware"] is None
    assert fetched == ["stavjed.xml"]
