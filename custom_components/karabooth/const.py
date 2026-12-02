"""Constants for the KaraBooth integration."""

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "karabooth"
NAME = "KaraBooth"
CONF_ENDPOINT = "endpoint"
CONF_TOKEN = "token"
CONF_ROOM_CODE = "room_code"
CONF_QR_DESTINATION = "qr_destination"

UPDATE_INTERVAL = timedelta(seconds=15)
PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
)
