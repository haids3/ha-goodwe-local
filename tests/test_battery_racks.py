"""Test the GoodWe battery rack devices."""

from datetime import timedelta
from itertools import cycle
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from goodwe import BatteryCluster, BatteryClusterInfo, InverterError
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.goodwe_local.const import (
    BATTERY_RACK_HELD_READS,
    BATTERY_RACK_SCAN_INTERVAL,
    DOMAIN,
)

from .conftest import TEST_SERIAL, setup_integration

INFO = [
    BatteryClusterInfo(
        index=1,
        serial_number="SYNTHRACK0001",
        master_version=7,
        slave_version=8,
        cells_in_series=26,
        soh=100.0,
        cycles=0,
    ),
    BatteryClusterInfo(
        index=2,
        serial_number="SYNTHRACK0002",
        master_version=7,
        slave_version=8,
        cells_in_series=26,
        soh=98.5,
        cycles=0,
    ),
]


def _rack(index: int, current: float, status: int = 3) -> BatteryCluster:
    return BatteryCluster(
        index=index,
        status=status,
        fault=0,
        soc=88.1,
        current=current,
        voltage=88.0,
        charge_current_limit=93.0,
        discharge_current_limit=107.0,
        charged_total=1234.5,
        discharged_total=678.9,
        max_temperature=27.0,
        min_temperature=25.0,
        max_cell_voltage=3.383,
        min_cell_voltage=3.379,
    )


@pytest.fixture
def rack_inverter(mock_inverter: MagicMock) -> MagicMock:
    """Give the inverter two racks, both charging."""
    mock_inverter.read_battery_cluster_info.return_value = INFO
    mock_inverter.read_battery_clusters.return_value = [
        _rack(1, -13.72),
        _rack(2, -13.5),
    ]
    return mock_inverter


@pytest.mark.usefixtures("rack_inverter")
async def test_racks(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test each rack is a device under the battery with its readings."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])

    battery = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{TEST_SERIAL}-battery"), config_entry.entry_id
    )
    racks = {}
    for index in (1, 2):
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{TEST_SERIAL}-battery_rack_{index}"), config_entry.entry_id
        )
        assert device.via_device_id == battery.id
        sensors = {}
        for entry in er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        ):
            state = hass.states.get(entry.entity_id)
            sensors[entry.entity_id] = (
                state.state if state else None,
                entry.unit_of_measurement,
                entry.entity_category,
                entry.disabled_by is None,
            )
        racks[device.name] = (
            device.model,
            device.serial_number,
            device.sw_version,
            sensors,
        )
    assert racks == snapshot


@pytest.mark.parametrize(
    ("code", "state"),
    [
        (0, "initializing"),
        (1, "available"),
        (2, "standby"),
        (3, "running"),
        (4, "sleeping"),
        (5, "powered_off"),
        (6, "fault"),
        (7, "upgrading"),
        pytest.param(99, "unknown", id="undocumented"),
    ],
)
async def test_rack_status(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    code: int,
    state: str,
) -> None:
    """Test the rack status code shows as the GoodWe app labels it."""
    rack_inverter.read_battery_clusters.return_value = [_rack(1, -13.72, status=code)]

    await setup_integration(hass, config_entry, [Platform.SENSOR])

    assert hass.states.get("sensor.mock_title_battery_rack_1_status").state == state


@pytest.mark.parametrize(
    ("failure", "entity_id"),
    [
        pytest.param(
            {"side_effect": InverterError},
            "sensor.mock_title_battery_rack_1_power",
            id="read_fails",
        ),
        pytest.param(
            {"return_value": [_rack(1, -13.72)]},
            "sensor.mock_title_battery_rack_2_power",
            id="rack_missing",
        ),
    ],
)
async def test_rack_failures_hold_the_last_readings(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    failure: dict,
    entity_id: str,
) -> None:
    """Test racks keep their readings through brief failures, then go unavailable."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])
    held = hass.states.get(entity_id).state
    rack_inverter.read_battery_clusters.configure_mock(**failure)

    async def read() -> str:
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        return hass.states.get(entity_id).state

    states = [await read() for _ in range(BATTERY_RACK_HELD_READS + 1)]

    assert states == [held] * BATTERY_RACK_HELD_READS + [STATE_UNAVAILABLE]


async def test_rack_read_recovers(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a good read shows new readings and starts the failure count again."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])
    racks = rack_inverter.read_battery_clusters.return_value

    async def read(**result: object) -> str:
        rack_inverter.read_battery_clusters.configure_mock(**result)
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        return hass.states.get("sensor.mock_title_battery_rack_1_power").state

    for _ in range(BATTERY_RACK_HELD_READS):
        assert await read(side_effect=InverterError) == "-1207"
    assert (
        await read(side_effect=None, return_value=[_rack(1, -10.0), *racks[1:]])
        == "-880"
    )
    assert await read(side_effect=InverterError) == "-880"


async def test_known_racks_come_back(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test racks that don't answer at startup are added once they do."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])
    entity_id = "sensor.mock_title_battery_rack_1_power"
    rack_inverter.read_battery_cluster_info.side_effect = InverterError

    async def wait() -> None:
        freezer.tick(BATTERY_RACK_SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    with patch("custom_components.goodwe_local.PLATFORMS", [Platform.SENSOR]):
        await hass.config_entries.async_reload(config_entry.entry_id)
        await wait()
        # The inverter's own entities don't wait for the racks
        assert config_entry.state is ConfigEntryState.LOADED
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

        rack_inverter.read_battery_cluster_info.side_effect = None
        await wait()
        await wait()

    assert hass.states.get(entity_id).state == "-1207"


async def test_racks_that_answer_only_sometimes(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test answers that stop again at each setup don't keep reloading the entry."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])
    # Refused at each setup, answered at each check in between
    rack_inverter.read_battery_cluster_info.side_effect = cycle([InverterError, INFO])
    rack_inverter.read_battery_cluster_info.reset_mock()

    with patch("custom_components.goodwe_local.PLATFORMS", [Platform.SENSOR]):
        await hass.config_entries.async_reload(config_entry.entry_id)
        for _ in range(60):
            freezer.tick(BATTERY_RACK_SCAN_INTERVAL)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    # Setups after 0, 1, 3, 7, 15 and 31 minutes, and the checks before them
    assert rack_inverter.read_battery_cluster_info.await_count == 11


async def test_racks_that_never_answer_are_asked_less_often(
    hass: HomeAssistant,
    rack_inverter: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test racks that are gone cost a read an hour, not one a minute."""
    await setup_integration(hass, config_entry, [Platform.SENSOR])
    rack_inverter.read_battery_cluster_info.side_effect = InverterError
    rack_inverter.read_battery_cluster_info.reset_mock()

    with patch("custom_components.goodwe_local.PLATFORMS", [Platform.SENSOR]):
        await hass.config_entries.async_reload(config_entry.entry_id)
        for _ in range(60):
            freezer.tick(BATTERY_RACK_SCAN_INTERVAL)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    # The setup, then checks after 1, 3, 7, 15 and 31 minutes
    assert rack_inverter.read_battery_cluster_info.await_count == 6


@pytest.mark.parametrize(
    "info",
    [
        pytest.param({"return_value": []}, id="no_racks"),
        pytest.param({"side_effect": InverterError}, id="not_supported"),
    ],
)
async def test_no_racks(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_inverter: MagicMock,
    config_entry: MockConfigEntry,
    info: dict,
) -> None:
    """Test batteries without racks get no rack devices."""
    mock_inverter.read_battery_cluster_info.configure_mock(**info)

    await setup_integration(hass, config_entry, [Platform.SENSOR])

    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{TEST_SERIAL}-battery_rack_1"), config_entry.entry_id
        )
        is None
    )
    mock_inverter.read_battery_clusters.assert_not_awaited()
