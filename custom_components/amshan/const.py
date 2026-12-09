"""Constants for the AMS HAN meter integration."""

from homeassistant import const as ha_const

DOMAIN = "amshan"

# For a meter that sends neither manufacturer nor type
DEFAULT_METER_NAME = "AMS HAN meter"

ICON_POWER_IMPORT = "mdi:flash"
ICON_POWER_EXPORT = "mdi:flash-outline"
ICON_CURRENT = "mdi:current-ac"
ICON_VOLTAGE = "mdi:alpha-v-box-outline"
ICON_COUNTER = "mdi:counter"

# Configuration and options

CONF_CONNECTION_TYPE = "connection_type"
CONF_CONNECTION_CONFIG = "connection"
# The meter info read when the entry was set up (MeterInfo.as_dict)
CONF_METER_INFO = "meter_info"

CONF_SERIAL_PORT = ha_const.CONF_PORT
CONF_SERIAL_BAUDRATE = "baudrate"
CONF_SERIAL_PARITY = "parity"
CONF_SERIAL_BYTESIZE = "bytesize"
CONF_SERIAL_STOPBITS = "stopbits"
CONF_SERIAL_XONXOFF = "xonxoff"
CONF_SERIAL_RTSCTS = "rtscts"
CONF_SERIAL_DSRDTR = "dsrdtr"

CONF_TCP_HOST = ha_const.CONF_HOST
CONF_TCP_PORT = ha_const.CONF_PORT

CONF_MQTT_TOPICS = "mqtt_topics"

CONF_OPTIONS_SCALE_FACTOR = "scale_factor"
