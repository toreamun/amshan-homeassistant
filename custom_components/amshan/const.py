"""Constants for the AMS HAN meter integration."""

from enum import Enum

from homeassistant import const as ha_const

DOMAIN = "amshan"

# The version of the data of config entries
CONFIG_VERSION = 3

# For a meter that sends neither manufacturer nor type
DEFAULT_METER_NAME = "AMS HAN meter"

# Configuration and options

CONF_CONNECTION_TYPE = "connection_type"
CONF_CONNECTION_CONFIG = "connection"
# The meter info read when the entry was set up (MeterInfo.as_dict)
CONF_METER_INFO = "meter_info"

# Set when there is no more to ask about the sensors of values that are always 0: they
# are disabled, or the user has answered
CONF_ALWAYS_ZERO_HANDLED = "always_zero_handled"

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

# The keys of an encrypted meter, as hex digits, beside the connection in the data of
# the entry: {CONF_ENCRYPTION_KEY: hex, CONF_AUTHENTICATION_KEY: hex}, without the
# authentication key when there is none
CONF_SECURITY_KEYS = "security_keys"
CONF_ENCRYPTION_KEY = "encryption_key"
CONF_AUTHENTICATION_KEY = "authentication_key"

CONF_OPTIONS_SCALE_FACTOR = "scale_factor"

# The resolution of the energy registers of a Kamstrup meter, in Wh: 10 as Kamstrup's
# Norwegian specification says, or 1 when the display has three decimals. Not set
# means 10.
CONF_OPTIONS_ENERGY_RESOLUTION = "energy_resolution"

# How often the live energy is written while the power comes, in seconds
CONF_OPTIONS_LIVE_ENERGY_INTERVAL = "live_energy_interval"
LIVE_ENERGY_INTERVAL_DEFAULT = 60
LIVE_ENERGY_INTERVAL_MIN = 10
LIVE_ENERGY_INTERVAL_MAX = 300


class ConnectionType(Enum):
    """How the meter is connected, as stored in the config entry."""

    SERIAL = "serial"
    NETWORK = "network_tcpip"
    MQTT = "hass_mqtt"
