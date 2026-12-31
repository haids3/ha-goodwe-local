"""The Goodwe inverter component."""

from datetime import datetime, timedelta
import logging

from goodwe import Inverter, InverterError, connect
from goodwe.const import GOODWE_UDP_PORT

from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey

from .config_flow import GoodweFlowHandler
from .const import (
    BATTERY_RACK_SCAN_INTERVAL,
    CONF_ALLOW_CONTROL,
    CONF_CHECK_FIRMWARE,
    CONF_MODEL_FAMILY,
    CONF_SHOW_SETTINGS,
    DOMAIN,
    MAX_RACK_WAIT,
    PLATFORMS,
)
from .coordinator import (
    GoodweBatteryRackCoordinator,
    GoodweConfigEntry,
    GoodweFirmwareCoordinator,
    GoodweRuntimeData,
    GoodweSettingsCoordinator,
    GoodweUpdateCoordinator,
)
from .entity import GoodweDevice, build_devices
from .firmware import InstalledFirmware

_LOGGER = logging.getLogger(__name__)

# The next wait for racks that did not answer, by config entry
_RACK_WAITS: HassKey[dict[str, timedelta]] = HassKey(f"{DOMAIN}_rack_waits")


async def async_setup_entry(hass: HomeAssistant, entry: GoodweConfigEntry) -> bool:
    """Set up the Goodwe components from a config entry."""
    host = entry.data[CONF_HOST]
    port = entry.data.get(CONF_PORT, GOODWE_UDP_PORT)
    model_family = entry.data[CONF_MODEL_FAMILY]

    # Connect to Goodwe inverter
    try:
        inverter = await connect(
            host=host,
            port=port,
            family=model_family,
            retries=3,
        )
    except InverterError as err:
        try:
            inverter = await async_check_port(hass, entry, host)
        except InverterError:
            raise ConfigEntryNotReady from err

    # Also when setup fails from here on: the inverter allows few connections
    entry.async_on_unload(inverter._protocol.close)

    # Create update coordinator
    coordinator = GoodweUpdateCoordinator(hass, entry, inverter)

    # Fetch initial data so we have data when entities subscribe
    await coordinator.async_config_entry_first_refresh()
    # Controls are opt-in because they write to real hardware; settings
    # because they lag the inverter and the GoodWe cloud
    allow_control = entry.options.get(CONF_ALLOW_CONTROL, False)
    show_settings = entry.options.get(CONF_SHOW_SETTINGS, False)
    settings: GoodweSettingsCoordinator | None = None
    if allow_control or show_settings:
        settings = GoodweSettingsCoordinator(hass, entry, inverter)
        await settings.async_config_entry_first_refresh()
    racks = await _async_setup_battery_racks(hass, entry, inverter)
    firmware = _setup_firmware_check(hass, entry, inverter)

    entry.runtime_data = GoodweRuntimeData(
        inverter=inverter,
        coordinator=coordinator,
        settings=settings,
        devices=build_devices(hass, entry, inverter),
        racks=racks,
        firmware=firmware,
        allow_control=allow_control,
        show_settings=show_settings,
    )
    _async_remove_hidden_entities(hass, entry)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if firmware is not None:
        # The check reaches GoodWe's servers, so it mustn't hold up setup
        entry.async_create_background_task(
            hass, firmware.async_refresh(), "goodwe_local firmware check"
        )

    return True


def _setup_firmware_check(
    hass: HomeAssistant, entry: GoodweConfigEntry, inverter: Inverter
) -> GoodweFirmwareCoordinator | None:
    """Check for firmware updates, unless turned off or the versions are unknown."""
    if not entry.options.get(CONF_CHECK_FIRMWARE, True):
        return None
    if (installed := InstalledFirmware.from_inverter(inverter)) is None:
        _LOGGER.debug(
            "Firmware %s / %s has no known version form; not checking for updates",
            inverter.firmware,
            inverter.arm_firmware,
        )
        return None
    return GoodweFirmwareCoordinator(hass, entry, inverter, installed)


def _async_remove_hidden_entities(
    hass: HomeAssistant, entry: GoodweConfigEntry
) -> None:
    """Remove the entities of options turned off, rather than leave them unavailable."""
    runtime_data = entry.runtime_data
    serial = runtime_data.inverter.serial_number
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        key = entity.unique_id.removeprefix(f"{serial}-")
        if (
            (entity.domain == Platform.SWITCH and not runtime_data.allow_control)
            or (entity.domain == Platform.UPDATE and runtime_data.firmware is None)
            or (
                not runtime_data.show_settings
                and _is_setting_entity(entity.domain, key)
            )
        ):
            entity_registry.async_remove(entity.entity_id)
    if runtime_data.allow_control or runtime_data.show_settings:
        return
    device_registry = dr.async_get(hass)
    if device := device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{serial}-{GoodweDevice.WORK_MODE}"), entry.entry_id
    ):
        device_registry.async_remove_device(device.id)


def _is_setting_entity(domain: str, key: str) -> bool:
    """Whether an entity shows a stored inverter setting."""
    return domain == Platform.BINARY_SENSOR or (
        domain == Platform.SENSOR and key.startswith(("setting_", "tou_slot_"))
    )


async def _async_setup_battery_racks(
    hass: HomeAssistant, entry: GoodweConfigEntry, inverter: Inverter
) -> GoodweBatteryRackCoordinator | None:
    """Find the battery racks; most batteries don't report any."""
    try:
        info = await inverter.read_battery_cluster_info()
    except InverterError:
        _LOGGER.debug("Could not read battery racks", exc_info=True)
        if dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, f"{inverter.serial_number}-battery_rack_1"), entry.entry_id
        ):
            _async_wait_for_racks(hass, entry, inverter)
        return None
    if not info:
        return None
    racks = GoodweBatteryRackCoordinator(hass, entry, inverter, info)
    await racks.async_config_entry_first_refresh()
    hass.data.get(_RACK_WAITS, {}).pop(entry.entry_id, None)
    return racks


def _async_wait_for_racks(
    hass: HomeAssistant, entry: GoodweConfigEntry, inverter: Inverter
) -> None:
    """Reload once racks known from before answer; the rest works meanwhile.

    The wait keeps growing across reloads until a setup finds the racks, so
    racks that answer only sometimes don't keep reloading the entry.
    """
    waits = hass.data.setdefault(_RACK_WAITS, {})

    async def _check(_now: datetime) -> None:
        try:
            info = await inverter.read_battery_cluster_info()
        except InverterError:
            _schedule()
            return
        if info:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    def _schedule() -> None:
        wait = waits.get(entry.entry_id, BATTERY_RACK_SCAN_INTERVAL)
        waits[entry.entry_id] = min(wait * 2, MAX_RACK_WAIT)
        entry.async_on_unload(async_call_later(hass, wait, _check))

    _schedule()


async def async_check_port(
    hass: HomeAssistant, entry: GoodweConfigEntry, host: str
) -> Inverter:
    """Check the communication port of the inverter.

    It may have changed after a firmware update.
    """
    inverter, port = await GoodweFlowHandler.async_detect_inverter_port(host=host)
    family = type(inverter).__name__
    hass.config_entries.async_update_entry(
        entry,
        data={
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_MODEL_FAMILY: family,
        },
    )
    return inverter


async def async_unload_entry(
    hass: HomeAssistant, config_entry: GoodweConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)


async def update_listener(hass: HomeAssistant, config_entry: GoodweConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: GoodweConfigEntry
) -> bool:
    """Migrate old config entries."""

    if config_entry.version == 1:
        # Update from version 1 to version 2 adding the PROTOCOL to the config entry
        host = config_entry.data[CONF_HOST]
        try:
            inverter, port = await GoodweFlowHandler.async_detect_inverter_port(
                host=host
            )
        except InverterError as err:
            raise ConfigEntryNotReady from err
        new_data = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_MODEL_FAMILY: type(inverter).__name__,
        }
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=2)

    return True
