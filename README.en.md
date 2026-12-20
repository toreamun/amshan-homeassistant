<img src="https://raw.githubusercontent.com/toreamun/amshan-homeassistant/master/custom_components/amshan/brand/icon.png" width="128" alt="logo">

[![GitHub Release](https://img.shields.io/github/release/toreamun/amshan-homeassistant?style=for-the-badge)](https://github.com/toreamun/amshan-homeassistant/releases)
[![License](https://img.shields.io/github/license/toreamun/amshan-homeassistant?style=for-the-badge)](LICENSE)

![Project Maintenance](https://img.shields.io/badge/maintainer-Tore%20Amundsen%20%40toreamun-blue.svg?style=for-the-badge)
[![buy me a coffee](https://img.shields.io/badge/If%20you%20like%20it-Buy%20me%20a%20coffee-orange.svg?style=for-the-badge)](https://www.buymeacoffee.com/toreamun)

[Norsk](README.md)

# AMS HAN Home Assistant integration

Home Assistant integration for Norwegian and Swedish electricity meters. Both the DLMS and the P1 format are supported. The integration should work with any reader that forwards the data stream from the meter directly ([serial port/TCP-IP](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk)) or split into [MQTT messages](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT). Some readers are:

| Reader | stream/MQTT | DLMS/P1 | Country |
| ------------------------------------------------------------------------------------------------- | ----------- | ---------- |--|
| [Tibber Pulse](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#tibber-pulse) | MQTT | DLMS and P1 | NO, SE|
| [energyintelligence.se P1 elmätaravläsare](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#energyintelligencese-p1-elm%C3%A4taravl%C3%A4sare) | MQTT | P1 | SE |
| [AmsToMqttBridge og amsleser.no](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#amstomqttbridge-og-amsleserno) [ver 2.1](https://github.com/gskjold/AmsToMqttBridge/milestone/22) | MQTT | DLMS | NO, SE? |
| [M-BUS slave](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk#m-bus-enhet) | stream | DLMS | NO, SE |
| [Oss brikken](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk#oss-brikken) | stream | DLMS | NO |

The meters and countries the integration has been tested with are listed on the wiki page [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters).

The integration uses [local push](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/), so Home Assistant is updated as soon as the meter has sent new data (every 2 seconds, every 10 seconds, or once an hour, depending on the data element and the meter type). Several meters can be connected to the same Home Assistant installation.

The integration requires Home Assistant 2026.11 or newer.

A Tibber Pulse can pack several meter messages into one MQTT message. Such messages are read from version 2026.12.1 for the HAN model and from version 2026.12.2 for the P1 model, whose telegrams are also compressed.

**See the [wiki](https://github.com/toreamun/amshan-homeassistant/wiki/) (Norwegian) for readers and tips.**

## Setup

<!-- ha-marketplace:exclude-start -->
[![Open Home Assistant and show the integration, ready to install.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)

Install the integration from the Marketplace, as an administrator: Settings → Marketplace, search for "amshan", open the integration and choose "Install". Confirm the version with "Install" again. The setup opens when it is installed. See the [wiki](https://github.com/toreamun/amshan-homeassistant/wiki/Nedlasting-av-integrasjonen) (Norwegian) to install without the Marketplace.
<!-- ha-marketplace:exclude-end -->

[![Open Home Assistant and start setting up AMS HAN meter.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=amshan)

Add "AMS HAN meter" with the button above, or under Settings → Devices & services. Choose "USB adapter or serial port", "Network (TCP)" or "MQTT". An ESPHome device with a serial proxy is in the list of ports under "USB adapter or serial port".

Setup waits for a message from the meter to find its manufacturer, type, and ID. Some meters, such as Kaifa, first send a short list without the meter ID; setup then waits up to 12 seconds more for a list with it. While the meter is read, setup shows what it is doing. If no readable data comes, an error is shown, usually within a couple of minutes; see [Feilsøking](https://github.com/toreamun/amshan-homeassistant/wiki/Feils%C3%B8king) on the wiki (in Norwegian). A P1 meter is set up from its first telegram, or from the second when the baud rate or parity is to be found. A meter that does not send its ID gets no unique ID, and can only be added on a serial port, host and port, or set of MQTT topics that no other entry uses, and no other meter can then be added there. Setup then tells which entry uses the connection.

On Linux, use a device name under `/dev/serial/by-id/` for a serial device, as it typically stays the same when the device is plugged in again. The baud rate and parity are found by trying, as meters and adapters vary, and what works is stored. You can also choose them under "Advanced". P1 uses no parity (N).

If the integration has an old device that is no longer in use, such as "Aidon None" from an older version, you can remove it with "Remove device" in the menu of the "Device info" card on the device page. If it is rejected, wait until the sensors of the meter have values, and try again. The device of the meter in use cannot be removed this way; it is removed with its entry.

### Setup fields

| Connection | Field | Value |
|---|---|---|
| Serial port | Serial port | An adapter in the list, or a device name or URL (see [Serial port](#serial-port)) |
| Serial port, Advanced | Baud rate | Auto by default: tries 2400, 115200 and 9600. Another value can be entered |
| Serial port, Advanced | Parity | Auto by default: tries even (E), none (N) and odd (O) |
| Serial port, Advanced | Data bits | 8 by default |
| Serial port, Advanced | Stop bits | 1 by default |
| Serial port, Advanced | Flow control: XON/XOFF, RTS/CTS and DSR/DTR | Off by default |
| Network (TCP) | Host | The name or IP address of the device |
| Network (TCP) | Port | The TCP port set up in the device, for example in ser2net |
| MQTT | MQTT topics | One or more topics that the reader publishes to. The MQTT integration of Home Assistant must be set up first |

For `socket://` and `tcp://`, the fields under "Advanced" are not used: the port is set up in the device at the other end.

### Change the connection

If the meter gets a new port, address or reader, choose "Reconfigure" in the menu (⋮) of the entry under Settings → Devices & services → AMS HAN meter. The form shows the settings in use, and you can also change between serial port, network and MQTT. The sensors, their history and the options are kept.

The meter is read on the new connection before it is stored, and it must be the same meter. If the entry was set up with a meter ID, the meter must send the same ID. If it was set up without, what is known of the meter, such as its manufacturer and type, is compared, and you confirm that it is the same one. A new meter is added as an entry of its own.

The entry is stopped while the meter is read, as it may hold the port or the place on the server. This does not apply when the old or the new connection is MQTT. It starts again when the reading ends, with the old settings if the connection was not changed.

## Options

The options of the integration (Settings → Devices & services → AMS HAN meter → Configure) have:

- **Current transformer ratio (scale factor)** for currents, power, and energy. Some meters are connected through a current transformer, for example with a factor of 50, and the scale factor gives the correct values. It is 1 by default, and must be a number above 0. If the factor is changed after there are energy statistics, the statistics get a large jump for both the hourly reading and the live energy: the register changes scale, and Home Assistant takes a drop as a new register starting at zero. The jump must be corrected under Settings → Tools → Statistics.
- **Interval for the live energy (seconds)**: how often the live energy sensors are written while power is received, 10–300 seconds, 60 by default. The value is also written just before the end of each five minutes and when an hourly reading is used, so the interval changes the energy statistics little. A shorter interval updates the shown value more often, but stores more states.

## When no data comes

The sensors become unavailable when no readable data has come from the meter for a while: six times the longest usual time between the messages, but at least 30 seconds and at most 10 minutes. Until the usual time is known, it is 60 seconds. They are available again from the next message that can be read. A network connection is closed and opened again if nothing at all comes.

## Voltage of phase L2 for some Kaifa meters

The Kaifa meters MA304H3E and MA304T3 are made for IT networks, and do not measure the voltage of phase L2. MA304T3 does not measure the current of L2 either. They always send 0 for these values, and that does not mean that there is a fault on the phase.

The sensors of these values are disabled when the meter is added. If you have them from an older version, you are asked once, under Settings → System → Repairs, whether to disable or keep them. The history is kept, and the sensors can be enabled again in the entity settings.

## Remove the integration

1. Open Settings → Devices & services → AMS HAN meter, and choose "Delete" in the menu (⋮) of the entry. The device and the sensors are removed with it. Do this for each meter.
2. If the integration was installed from the Marketplace, Home Assistant asks, when you delete the last entry, whether to uninstall it too. Choose "Uninstall" if you do not want to use the integration any more. You can also do it later under Settings → Marketplace: open the integration (AMS HAN meter, before version 2026.12.5 AmsHan), choose "Uninstall" in the menu (⋮), and confirm. If it was installed without the Marketplace, delete the folder `custom_components/amshan` in the configuration folder. If Home Assistant asks for a restart under Settings → System → Repairs, restart it there.

If the sensors are used in the energy dashboard, in automations or in other dashboards, they must be removed there too. A reader that sends to MQTT goes on sending until it is changed.

## Live energy (estimated)

Norwegian meters send the energy register once an hour, a few seconds after each whole hour. The sensors with the hourly reading ("Cumulative hourly active import energy") therefore change only when the reading comes, and the Home Assistant energy dashboard puts all the energy of an hour in the hour after it.

The sensors "Cumulative active import energy (live, estimated)" and "Cumulative active export energy (live, estimated)" show the energy as it is used. The value is the last hourly reading plus the power measured since. When the meter sends the hourly reading of its energy register, the value is adjusted to lie between the reading and 10 Wh above it (see below). The value does not go down, except when the meter has been replaced or reset and a reading from a later hour has confirmed it. The attributes `last_reading` and `last_reading_time` show the last reading used, and the time it is valid for: the whole hour, or when it came for a meter that sends it in every message. After installation, the value is unknown until the first hourly reading comes.

Home Assistant stores what is needed to go on after a restart every 15 minutes and when Home Assistant stops. If Home Assistant stops without shutting down, for example in a power cut, the value after the restart can be lower than the last one shown. If the decrease is below 10 %, as it is for a meter that has been in use for a while, the energy dashboard shows negative usage in one period, which is made up afterwards. For a new meter with a register below about ten times the usage of a quarter of an hour, the decrease can be 10 % or more, and Home Assistant then takes it as a reset register. The built-in integral sensor of Home Assistant has the same limitation.

### Which sensor in the energy dashboard?

Choose one of them for consumption, and the same for return:

| | Live, estimated (recommended for Norwegian meters) | Hourly reading |
|---|---|---|
| Sensor | `sensor.<manufacturer>_active_energy_import_estimated` | `sensor.<manufacturer>_active_power_import_total` |
| Hour the energy lands in | The hour it was used, spread over five-minute periods | The hour after, because the reading comes after the hour |
| Cost with an hourly price | Priced about when the power was used | Priced with the price of the hour after |
| Updated | While power is used (by default at least every minute) | Once an hour |
| Based on | The last reading plus the measured power, adjusted at each reading | The meter's own register, unchanged |
| Difference from the meter per hour | Small; in our measurements on two Norwegian meters, 0.2–1 % of the energy landed in the wrong hour when the data came steadily | None in amount, but the whole hour is shifted by one hour |
| When data is missing | The energy of that time comes with the next reading | The same |
| Stored states | Up to about 1,750 a day with the default interval | 24 a day |
| Swedish meters and P1 | Not needed, disabled by default (see below) | Right hour, because the register comes in every message |

Choose the hourly reading if you want the meter's own numbers without any calculation and can live with the energy being shown an hour late, or if the meter sends the register in every message.

### Connect to the energy dashboard

Open the Energy panel and choose "Energy configuration" (or go to `/config/energy`). On the Electricity tab, in the Electricity grid section, choose "Add grid connection", or edit the grid connection you have, and fill in:

| Field | Live, estimated | Hourly reading |
|---|---|---|
| Energy imported from grid | `sensor.<manufacturer>_active_energy_import_estimated` | `sensor.<manufacturer>_active_power_import_total` |
| Energy exported to grid (if you produce power) | `sensor.<manufacturer>_active_energy_export_estimated` | `sensor.<manufacturer>_active_power_export_total` |

`<manufacturer>` is the meter manufacturer in lower case, for example `sensor.aidon_active_energy_import_estimated`, `sensor.kaifa_…` or `sensor.kamstrup_…`. If you have more meters from the same manufacturer, or have changed the entity ID, the entity settings show the right ID. Do not use both at once, as the energy would then be counted twice. Set the price in the energy dashboard; the integration does not calculate cost.

To see the power in real time in the energy dashboard, choose «Two sensors» under «Power measurement» in the same dialog, and fill in:

| Field | Sensor |
|---|---|
| Power imported from grid | `sensor.<manufacturer>_active_power_import` |
| Power exported to grid | `sensor.<manufacturer>_active_power_export` |

Home Assistant then creates a helper sensor with the net power (import minus export). The power is only shown; the energy is still taken from the energy sensor, so this works with both choices above.

- If you change the sensor in the energy dashboard, the dashboard no longer shows the energy from before the change. The data is still in the database.
- If data is missing for a while, for example while Home Assistant restarts, the energy of that time comes with the next hourly reading.
- If a reading rises much more than the measured power allows, it is used only when a reading from a later hour confirms it. If no reading has been used for three hours, the integration logs a warning. The hourly sensor then shows the meter's figures.
- Swedish meters and P1 meters send the register in every message. Their hourly sensor is already right. The live sensors are made disabled by default when the first three full lists after the meter is added all have the register, as from Swedish meters and P1. A Norwegian meter added just as the hourly list comes gets them enabled from the next list. The sensors can be enabled in the entity settings.

### Why from the reading to 10 Wh above it, and not equal to the reading

- The reading comes a few seconds after the hour. By then the energy dashboard already has the energy of the hour from the calculated value, so an adjustment lands in the new hour. If the value were always set to the reading, every small difference would be moved to the next hour.
- The reading is not exact either. An Aidon meter sends the register in steps of 10 Wh. If it shows 100.00 kWh, the register may be anywhere from 100.000 to 100.009 kWh, if the meter truncates rather than rounds (we have assumed so, not confirmed it).
- So only values that cannot agree with the reading are adjusted, and only to the nearest limit. With a reading of 100.00 kWh:
  - 100.006 kWh agrees and is kept.
  - 99.995 kWh is too low and is raised to 100.000. The 5 Wh land in the new hour.
  - 100.025 kWh is too high. The calculated value is set down to 100.010, but since the value shown never goes down, it stays at 100.025 until the energy used has caught up the 15 Wh. The new hour then gets 15 Wh less.
- For meters that send the register in whole Wh, like Kaifa, the band is wider than the resolution. There it takes up small errors in the measured power.
- In our measurements on two meters, the band put less energy in the wrong hour than setting the value to the reading. A wider band put slightly less, but 10 Wh covers the resolution and keeps the value closer to the register.

## Serial port

The integration locks the serial port for as long as it is connected. On Linux and macOS this is an advisory lock (`flock`): other programs that also lock the port cannot open it at the same time, but programs that do not lock the port are not stopped. On Windows, a serial port can only be opened by one program at a time.

Only one program should read from the port. When two programs read from the same serial port, each of them gets only parts of the data stream. If the reader is connected to another computer, [ser2net](https://github.com/cminyard/ser2net), for example, can make the port available over the network, and the integration connects over TCP/IP. With the network connection type, ser2net must use raw TCP (`accepter: tcp,PORT`).

The integration opens serial ports with [serialx](https://github.com/puddly/serialx). The serial device name can also be a URL: `rfc2217://HOST:PORT` for a port shared with RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT` in ser2net), and `socket://HOST:PORT` or `tcp://HOST:PORT` for raw TCP. With RFC 2217, the baud rate, data bits, parity and stop bits are set in Home Assistant; with raw TCP, they are set in ser2net. The URL type must match the setup of ser2net: `rfc2217://` to raw TCP gives "Could not connect", and `socket://` or `tcp://` to RFC 2217 gives "No readable data came from the meter".

The URL types of pyserial that serialx does not have, such as `hwgrep://` and `spy://`, are no longer supported. **When upgrading:** an entry set up with such a URL no longer connects. Choose "Reconfigure" for the entry and give the device name, on Linux the one under `/dev/serial/by-id/`.

When Home Assistant starts or the entry is loaded, the port or the connection to the host is opened first. If that fails, for example because the adapter is not plugged in, the entry is shown as not ready with the reason, and Home Assistant tries again at increasing intervals, up to 10 minutes apart. If Home Assistant starts before a ser2net host or an ESP bridge is up, for example after a power cut, it can therefore take up to 10 minutes from when it is up until data comes. Choose "Reload" on the entry to try at once. When Home Assistant sees a USB adapter plugged in, an entry waiting for the port is loaded within seconds, without waiting for the next try. This is when the port is stored as its link under `/dev/serial/by-id/` or as the device the adapter gets, such as `/dev/ttyUSB0`. A URL type or setting that cannot work is shown as an error and is not tried again. If the integration loses the connection later, it tries to connect again itself, at increasing intervals up to one minute, also if another program has locked the port by then. When you add a serial port, you choose it in the list, which also has ESPHome devices with a serial proxy, or enter it. No port is opened until you submit the form. A port entered as `/dev/ttyUSB0` is stored as its link under `/dev/serial/by-id/` when the adapter has one, as the number can change when the adapter is plugged in again. A plain `socket://HOST:PORT` with nothing more is stored as a network (TCP/IP) connection.

## Remote serial device

If your device is connected to a Linux host, [ser2net](https://github.com/cminyard/ser2net) can make it available over TCP/IP. This ser2net YAML configuration (`/etc/ser2net.yaml`) makes a serial M-Bus device with 2400 baud, 8 data bits, even parity, and 1 stop bit (8E1) available on TCP port 3001. With `kickolduser`, a new connection replaces the old one:

```yaml
connection: &han
  accepter: tcp,3001
  enable: on
  options:
    kickolduser: true
  connector: serialdev,/dev/ttyUSB0,2400e81,local
```

Then choose the network connection type in the setup and enter the host and port.
