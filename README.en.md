<img src="https://github.com/home-assistant/brands/blob/master/custom_integrations/amshan/icon.png" width="128" alt="logo">

[![GitHub Release](https://img.shields.io/github/release/toreamun/amshan-homeassistant?style=for-the-badge)](https://github.com/toreamun/amshan-homeassistant/releases)
[![License](https://img.shields.io/github/license/toreamun/amshan-homeassistant?style=for-the-badge)](LICENSE)

[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg?style=for-the-badge)](https://github.com/hacs/integration)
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

The integration uses [local push](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/), so Home Assistant is updated as soon as the meter has sent new data (every 2 seconds, every 10 seconds, or once an hour, depending on the data element and the meter type). Several meters can be connected to the same Home Assistant installation.

The integration requires Home Assistant 2026.11 or newer.

A Tibber Pulse with current firmware packs several meter messages into one MQTT message. Such messages are read from version 2026.12.1 for the HAN model and from version 2026.12.2 for the P1 model, whose telegrams are also compressed.

**See the [wiki](https://github.com/toreamun/amshan-homeassistant/wiki/) (Norwegian) for installation and tips.**

## Setup

Install the integration with [HACS](https://hacs.xyz/), restart Home Assistant, and add "AMS HAN meter" under Settings → Devices & services. Choose a serial port, a network (TCP/IP) connection, or MQTT topics.

Setup waits for a message from the meter to find its manufacturer, type, and id. Some meters, such as Kaifa, first send a short list without the meter id; setup then waits up to 12 seconds more for a list with it. A P1 meter is set up from its first telegram. A meter that does not send its id gets no unique id, so take care not to add it twice.

On Linux, use a device name under `/dev/serial/by-id/` for a serial device, as it typically stays the same when the device is plugged in again. Note that some M-BUS devices use even parity.

## Options

The options have a scale factor for currents, power, and energy. Some meters are connected through a current transformer, for example with a factor of 50, and the scale factor gives the correct values.

## Serial port

The integration locks the serial port for as long as it is connected. On Linux and macOS this is an advisory lock (`flock`): other programs that also lock the port cannot open it at the same time, but programs that do not lock the port are not stopped. On Windows, a serial port can only be opened by one program at a time.

Only one program should read from the port. When two programs read from the same serial port, each of them gets only parts of the data stream. If the reader is connected to another computer, [ser2net](https://github.com/cminyard/ser2net), for example, can make the port available over the network, and the integration connects over TCP/IP. Use raw TCP in ser2net (`accepter: tcp,PORT`); the integration does not support RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT`).

If another program has locked the port, the integration tries to connect again, at increasing intervals, until the port is free. When you add a serial port, the integration suggests the first port under `/dev/serial/by-id` that it can open and lock. Ports locked by another program are not suggested, and the search does not change their settings.

## Remote serial device

If your device is connected to a Linux host, [ser2net](https://github.com/cminyard/ser2net) can make it available over TCP/IP. This ser2net YAML configuration (`/etc/ser2net.yaml`) makes a serial M-BUS device with 2400 baud, 8 data bits, even parity, and 1 stop bit (8E1) available on TCP port 3001. With `kickolduser`, a new connection replaces the old one:

```yaml
connection: &han
  accepter: tcp,3001
  enable: on
  options:
    kickolduser: true
  connector: serialdev,/dev/ttyUSB0,2400e81,local
```

Then choose the network connection type in the setup and enter the host and port.
