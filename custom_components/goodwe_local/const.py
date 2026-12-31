"""Constants for the Goodwe component."""

from datetime import timedelta

from goodwe import OperationMode

from homeassistant.const import Platform

DOMAIN = "goodwe_local"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

DEFAULT_NAME = "GoodWe"
MANUFACTURER = "GoodWe"
SCAN_INTERVAL = timedelta(seconds=10)
# Isolated failed reads are normal, whether the inverter does not answer or
# refuses; entities keep the last readings through this many in a row
HELD_READS = 2
# Picks up changes made in the GoodWe apps without adding much Modbus traffic
SETTINGS_SCAN_INTERVAL = timedelta(minutes=5)
# Six racks are six requests, so they are read less often than the runtime data
BATTERY_RACK_SCAN_INTERVAL = timedelta(seconds=60)
# The racks stop answering for a minute most nights; their entities keep the
# last readings through this many failed reads in a row
BATTERY_RACK_HELD_READS = 4
# Racks that did not answer at startup are asked for again after a rack scan
# interval, then after twice as long each time, up to this
MAX_RACK_WAIT = timedelta(hours=1)
FIRMWARE_CHECK_INTERVAL = timedelta(days=1)

CONF_MODEL_FAMILY = "model_family"
CONF_ALLOW_CONTROL = "allow_control"
CONF_SHOW_SETTINGS = "show_settings"
CONF_CHECK_FIRMWARE = "check_firmware"

MODE_TO_OPTION: dict[OperationMode, str] = {
    OperationMode.GENERAL: "general",
    OperationMode.OFF_GRID: "off_grid",
    OperationMode.BACKUP: "backup",
    OperationMode.ECO: "eco",
    OperationMode.PEAK_SHAVING: "peak_shaving",
    OperationMode.ECO_CHARGE: "eco_charge",
    OperationMode.ECO_DISCHARGE: "eco_discharge",
}
