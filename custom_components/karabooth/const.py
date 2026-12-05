"""Constants for the KaraBooth integration."""

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "karabooth"
NAME = "KaraBooth"
CONF_CONTROL_KEY = "control_key"
CONF_ENDPOINT = "endpoint"
CONF_TOKEN = "token"
CONF_TRANSPORT = "transport"
CONF_DEVICE_ID = "device_id"
CONF_ROOM_CODE = "room_code"
CONF_QR_DESTINATION = "qr_destination"
CONF_SHOW_MEDIA_DETAILS = "show_media_details"
TRANSPORT_HTTPS = "https"
TRANSPORT_MQTT = "mqtt"

UPDATE_INTERVAL = timedelta(seconds=15)
PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
)
