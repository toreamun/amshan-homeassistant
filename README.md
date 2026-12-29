![AMS HAN meter: see your electricity use as it happens.](docs/images/banner.svg)

**[Norsk](README.no.md)**

<!-- ha-marketplace:exclude-start -->
[![GitHub stars](https://img.shields.io/github/stars/toreamun/amshan-homeassistant?style=flat&label=stars&labelColor=1A1557&color=5142DB)](https://github.com/toreamun/amshan-homeassistant/stargazers)
[![Latest release](https://img.shields.io/github/v/release/toreamun/amshan-homeassistant?style=flat&labelColor=1A1557&color=5142DB)](https://github.com/toreamun/amshan-homeassistant/releases)
[![Home Assistant](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Ftoreamun%2Famshan-homeassistant%2Fmaster%2Fhacs.json&query=%24.homeassistant&label=Home%20Assistant&suffix=%2B&color=5142DB&labelColor=1A1557&style=flat)](https://www.home-assistant.io/)
[![Marketplace: Default](https://img.shields.io/badge/Marketplace-Default-5142DB?style=flat&labelColor=1A1557)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)
<!-- ha-marketplace:exclude-end -->

A reader in the customer port of your smart meter passes the data of the meter on to Home Assistant: the [HAN port](https://blogg.sintef.no/energi/han-porten-smarte-strommalere-ams) (Norwegian) on Norwegian meters, and the HAN or P1 port in other countries. Home Assistant gets power, current, voltage and energy every few seconds, also from meters that encrypt their data. Everything stays on your own network, without a cloud service. The integration came out in 2020. It builds on the [amshan](https://github.com/toreamun/amshan) library from 2019, the year Norwegian grid companies had to let customers read their meters locally.

> **Recently added**, on top of the meters listed under What you need below. These are tested, but we have no reports yet from users with their own meters:
>
> - **P1 meters that send the energy of each tariff** and no total, as in the Netherlands, Belgium and Switzerland: a sensor for each tariff (see Energy dashboard), and the average power of the current period from Belgian and Swiss meters. 2026.12.10.
> - **Older Dutch P1 meters (DSMR 4.0)** that send no voltage now get sensors. 2026.12.10.
> - **Encrypted P1 telegrams from Stoen meters in Poland**, with the keys from the grid company. 2026.12.10.
> - **Danish Kamstrup meters** that send the list DLMS push 1, with power factor and energy per phase, and setup, options and sensor names in Danish. 2026.12.8.
> - **Encrypted DLMS** (general-glo-ciphering with AES-GCM-128), as Danish Kamstrup meters send it, with the keys from the grid company. 2026.12.8.
>
> **Tell us how it works for you**, also when it works, and also if your meter is from a country not named here: [open an issue](https://github.com/toreamun/amshan-homeassistant/issues/new) with the meter model, the grid company, the reader and how it is connected, and whether the data is encrypted. Never post your keys or the meter ID, and check logs before you share them.

With the integration you can:

- follow your use hour by hour, with cost, in the energy dashboard;
- see how much power you use right now, and how the load is spread over the phases;
- get a warning before an hour gets expensive, when your grid tariff depends on your highest hours.

![A history graph in Home Assistant with the power used in a home through one day.](docs/images/power-en.png)

## What you need

1. **A smart meter with the port open.** These work:
   - **HAN port:** Norwegian AMS meters from Aidon, Kaifa and Kamstrup that follow the HAN standard, Swedish meters from the same makers, Kamstrup meters with the Norwegian list in other countries, and Danish Kamstrup meters that send the list DLMS push 1.
   - **P1 port, in any country:** meters that send P1 telegrams (DSMR and the like). Tested with telegrams from the Netherlands, Belgium, Luxembourg, Sweden, Denmark, Finland and Switzerland, and encrypted ones from Stoen meters in Poland.
   - **Languages:** setup, options and sensor names are in English, Norwegian (Bokmål and Nynorsk), Swedish and Danish.

   The meters tested are listed in [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters). In Norway the port is closed until you ask your grid company to open it. The grid company must make it possible to connect equipment to the meter to read it locally ([§ 4-4 of the settlement regulation](https://lovdata.no/dokument/SF/forskrift/1999-03-11-301/KAPITTEL_4#%C2%A74-4), Norwegian), and many let you open the port yourself on their website. NVE has said that the grid company covers any cost of opening it ([letter of 29 September 2016, page 3](https://www.nve.no/Media/4748/201603500-6-om-informasjon-til-kunden-via-han-porten-p%C3%A5-str%C3%B8mm%C3%A5leren-obis-koder-1840798_2_0.pdf), Norwegian).
2. **A reader in the port** that passes on the raw data of the meter, unchanged. **The simplest is a cable on USB** to the machine with Home Assistant. No setup on the reader, and nothing that can stop working with new firmware:

   - **HAN port (Norwegian meters):** an [M-Bus adapter on USB](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-serial-port-and-network#m-bus-device), with a network cable whose other end is cut off: pins 1 and 2 to the adapter. The HAN port is M-Bus, so the adapter is needed.
   - **P1 port, also the Swedish HAN port:** a P1 cable on USB, such as those listed in the [DSMR documentation of Home Assistant](https://www.home-assistant.io/integrations/dsmr/). Landis+Gyr E360 needs a cable made for it. P1 is a plain serial line at 115200 baud, not M-Bus. This should work, but we have not tested a particular cable.

   Other readers, if you want it wireless, or Home Assistant runs far from the meter:

   | Reader | Connection | Effort |
   |---|---|---|
   | [Tibber Pulse](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-MQTT#tibber-pulse) (HAN and P1) | MQTT | Low: ready-made, but first set it up for your own MQTT server: reset it, connect to its own Wi-Fi and fill in a form (steps in the wiki). The Tibber app then no longer gets the data |
   | [energyintelligence.se](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-MQTT#energyintelligencese-p1-meter-readers) P1 readers | MQTT | Low: ready-made, also as a kit |
   | M-Bus adapter on another machine, through [ser2net or ESPHome](https://github.com/toreamun/amshan-homeassistant/wiki/Remote-M-Bus-device) | Network | Medium: a small computer with the adapter, or instead an ESP32 with an M-Bus to TTL board, near the meter, that you set up yourself |

   You can also make your own reader: anything that passes on the raw messages of the meter, over a serial port, TCP or MQTT, works. Readers that only send processed data, such as values in JSON, cannot be used.
3. **Home Assistant 2026.11 or newer.** If your reader uses MQTT, you need an MQTT server, such as the Mosquitto broker app, and the MQTT integration set up first: see [Setting up a broker](https://www.home-assistant.io/integrations/mqtt/#setting-up-a-broker) in the Home Assistant documentation.

A few meters cannot be read yet: see Known limitations further down. **Have a DSMR P1 meter** (the Netherlands, Belgium, Luxembourg, Sweden)? You can also use the built-in [DSMR](https://www.home-assistant.io/integrations/dsmr/) integration.

## What you get

One device per meter, with sensors for the values the meter sends:

![The device page of a meter in Home Assistant, with power, current, voltage and energy.](docs/images/device-en.png)

Which sensors you get, and how often they update, depend on the meter and the country. The most common:

| Sensors | Unit | Updated |
|---|---|---|
| Power import and export, total | W | Every few seconds. Norwegian meters: import every 2.5 or 10 seconds, export every 10 seconds |
| Power per phase | W | Only meters that send it, such as some P1 meters |
| Current and voltage per phase | A, V | Norwegian meters every 10 seconds, for the phases the meter sends |
| Energy import and export, live (estimated) | kWh | Once a minute by default, can be changed under Options. Disabled by default when the meter sends its counter with every message |
| Energy import and export, hourly: the counter of the meter | kWh | Norwegian meters once an hour, a few seconds past the hour; Swedish meters, Danish Kamstrup meters and P1 meters with every message |
| Reactive power and energy | var, kvarh | From meters that send it. Norwegian meters: power every 10 seconds, energy once an hour |
| Power factor, total and per phase | | From meters that send it, such as Danish Kamstrup meters and some P1 meters. Per phase disabled by default |
| Energy import and export per phase | kWh | From meters that send it, such as Danish Kamstrup meters, with every message. Disabled by default |
| Energy import and export per tariff | kWh | From P1 meters that send it, with every message. Enabled by default only when the meter sends no total, as in the Netherlands, Belgium and Switzerland |
| Average power import of the current period | W | From P1 meters that send it, such as in Belgium and Switzerland |
| Meter ID, manufacturer, type and list version | | Diagnostic, disabled by default |
| Frequency, active tariff, power failures, voltage sags and swells | | From P1 meters that send them. Diagnostic, disabled by default |

How often depends on the meter: the integration gets the data when the meter sends it, and does not ask for it. Reactive power per phase and per quadrant, reactive energy per tariff and quadrant, apparent power and the sum of import and export (|A|) are disabled by default. "(Q1+Q4)" and the like in the sensor names are the meter's own labels; you can ignore them.

The sensors become unavailable when no data has come for a while (six times the usual interval, at least 30 seconds), and available again with the next message. When a choice is needed, such as the decimals of some Kamstrup meters, the integration asks under Settings → System → Repairs.

<!-- ha-marketplace:exclude-start -->
## Install

[![Open Home Assistant and show the integration, ready to install.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)

As an administrator: Settings → Marketplace, search for "amshan", open the integration and select "Install". To install without the Marketplace, see the [wiki](https://github.com/toreamun/amshan-homeassistant/wiki/Installation).

[![Open Home Assistant and start setting up AMS HAN meter.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=amshan)
<!-- ha-marketplace:exclude-end -->

## Set up

Setup opens when the integration is installed. Later, add a meter under Settings → Devices & services → "Add integration" → "AMS HAN meter". Choose how the meter is connected:

- **"USB adapter or serial port"**: choose the port in the list. It also shows ESPHome serial proxies. The integration finds the baud rate and parity itself.
- **"Network (TCP)"**: the host and port of a device that shares the HAN port, such as ser2net or ESPHome.
- **"MQTT"**: the topic the reader publishes to. Enter one topic in each field.

Setup waits for a message from the meter to find its manufacturer, type and meter ID. This usually takes a few seconds, and can take a couple of minutes. If the meter encrypts its data, you are then asked for its keys, which you get from your grid company. Kamstrup meters that send the Norwegian list or the Danish list (DLMS push 1) do not tell the resolution of the energy, so you are asked how many decimals the display shows; the text for Denmark is shown when the country of Home Assistant is Denmark. Danish Kamstrup meters do not send a meter ID: setup then takes some seconds longer, and "Reconfigure" asks you to confirm the meter. **No data?** See Troubleshooting further down.

Got a new port, address or reader for the same meter, or new keys from the grid company? Select "Reconfigure" in the menu (⋮) of the entry for the meter; sensors and history are kept. A meter with keys is then read again, and setup asks for new keys if the stored ones no longer work. For a second meter, add the integration once more.

<details>
<summary>All fields of the setup</summary>

| Connection | Field | What to enter |
|---|---|---|
| Serial port | Serial port | An adapter in the list, a device name such as `/dev/serial/by-id/…`, or a URL (see "Serial ports, also over the network" at the end) |
| Serial port, "Advanced" | Baud rate | "Auto" tries 2400, 115200 and 9600. You can also enter another value, from 50 to 4000000 |
| Serial port, "Advanced" | Parity | "Auto" tries even (E), none (N) and odd (O) |
| Serial port, "Advanced" | Data bits, stop bits | 8 and 1 by default |
| Serial port, "Advanced" | Flow control (XON/XOFF, RTS/CTS, DSR/DTR) | Off by default |
| Network (TCP) | Host, port | The host name or IP address of the network device, and the TCP port set up in it, such as in ser2net |
| MQTT | MQTT topics | The topics the reader publishes to |
| All, a meter that encrypts its data | Encryption key (GUEK) | 32 hex digits, from the grid company. Stored in Home Assistant, and not shown in the log or the diagnostics |
| All, a meter that also authenticates its data | Authentication key (GAK) | 32 hex digits, if the grid company gave it. With it every message is checked by its tag; without it the messages are read without that check, and a wrong encryption key can only be suspected |
| All, Kamstrup with the Norwegian list or the Danish list (DLMS push 1) | Decimals of the energy on the display | What the display of the meter shows: two decimals (the standard) or three. Can be changed later under Options |

With `socket://`, `tcp://` and "Network (TCP)", the "Advanced" fields are not used: the network device sets them.

</details>

## Energy dashboard

**Use the live energy sensor when it is enabled, else the hourly one.** The live sensors are for meters that send the counter only once an hour, as Norwegian meters do. For meters that send it with every message, as Swedish meters, Danish Kamstrup meters and P1 meters that send the total do, the integration disables the live sensors, and the hourly one is just as good.

**Meters that send the energy of each tariff and no total**, as Dutch, Belgian and Swiss P1 meters do, get a sensor for each tariff instead, and the live sensors are disabled. Add each tariff, such as "Cumulative active import energy (A+) tariff 1" and "… tariff 2", as "Grid consumption", and the export tariffs as "Return to grid": together they are the counter of the meter. If you set up the meter with an older version, the live sensors are still enabled and show nothing: disable them, and remove them from the energy dashboard.

1. Go to Settings → Energy. Home Assistant lists the energy sensors of the meter that are not in the dashboard yet.
2. On "Cumulative active import energy (live, estimated)", choose "Grid consumption" and select "Add". Without live sensors, add "Cumulative hourly active import energy" instead, or the tariff sensors above for a meter that sends no total.
3. If you produce power, add the export sensor of the same kind as "Return to grid".
4. Select "Dismiss" on the others. **Never add both the live and the hourly sensor for the same direction**, or your use is counted twice.

![The energy suggestions of Home Assistant, with the live import energy sensor chosen as grid consumption.](docs/images/energy-en.png)

The energy dashboard then shows your use hour by hour:

![The energy dashboard of Home Assistant, with bars for the energy used each hour through one day, from the live sensor.](docs/images/energy-hours-en.png)

**Why live?** A Norwegian meter sends the counter a few seconds past the hour. With the hourly sensor, what you used between 17 and 18 shows up in the hour 18–19, and is priced with that hour. The live sensor adds up the power as it is measured, so nearly all your use lands in the hour it was used. It is an estimate: see Known limitations. You do not need an Integral helper: the live sensor works out the energy from the power over time, and adjusts it when the next reading of the meter comes.

The entity IDs, where `<manufacturer>` is the manufacturer of the meter, such as `aidon`, `kaifa` or `kamstrup`:

| Sensor | Entity ID |
|---|---|
| Live energy | `sensor.<manufacturer>_active_energy_import_estimated` |
| Hourly energy | `sensor.<manufacturer>_active_power_import_total` |

For export, replace `import` with `export`. The ID of the hourly sensor says `power` for historical reasons, but the sensor is energy.

If you switch from the hourly to the live sensor, the dashboard no longer shows the use before the switch. The data is still in the database.

For live power in the dashboard, edit the grid connection and use `…_active_power_import` for "Power imported from grid" and `…_active_power_export` for "Power exported to grid".

## Automation examples

Make a new automation, choose "Edit in YAML" in the menu (⋮), and paste one of these. The examples use an Aidon 6525 meter: replace the entity IDs with yours, which you find under Settings → Devices & services → Entities.

**Warn about high power.** Notify when import power has been over 8 kW for five minutes:

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.aidon_active_power_import
    above: 8000
    for: "00:05:00"
actions:
  - action: notify.persistent_notification
    data:
      message: "Power use is {{ states('sensor.aidon_active_power_import') }} W"
```

**Energy used so far this hour.** Useful when your grid tariff depends on your highest hours, as in Norway.

1. Settings → Devices & services → Helpers → "Create helper" → "Utility Meter".
2. Name: "Energy this hour". Input sensor: the live import energy sensor (without live sensors, the hourly one). Meter reset cycle: "Hourly".
3. Find the entity ID of the helper. It gets the device name in front of its own, such as `sensor.aidon_6525_energy_this_hour`.
4. Warn before a limit:

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.aidon_6525_energy_this_hour
    above: 4.5  # just under a step of the grid tariff at 5 kWh
actions:
  - action: notify.persistent_notification
    data:
      message: "{{ states('sensor.aidon_6525_energy_this_hour') }} kWh used this hour"
```

The warning comes only when that much has already been used this hour, so set the limit well below the step. To get it on your phone, use `notify.mobile_app_<your phone>` instead.

## Options

Select "Configure" on the entry. Most meters need none of these.

| Option | What it is for |
|---|---|
| Current transformer ratio (scale factor) | Only for meters connected through a current transformer that send the values without the ratio applied. Enter the ratio on the transformer, such as 40 for 200/5 A |
| Interval for the live energy (seconds) | How often the live energy sensors are updated, 10–300 seconds, default 60 |
| Decimals of the energy on the display (Kamstrup) | Only for Kamstrup meters with the Norwegian list or the Danish list (DLMS push 1). Choose what the display of the meter shows |

If you change the scale factor or the decimals later, the energy statistics get a jump. Correct it under Settings → Tools → Statistics.

## Troubleshooting

- **"No readable data came from the meter"**: check that the reader sits in the port and that the port is open. For MQTT, check the topic and that the reader sends raw data, not JSON.
- **"Data came, but could not be read"**: for a serial port, usually the wrong baud rate or parity: choose them under "Advanced". For network, set them in the network device, such as ser2net. For MQTT, check that the reader sends raw data.
- **"The messages could not be decrypted with these keys"**: check the keys against what the grid company sent: GUEK is the encryption key, GAK the authentication key. If you got only the encryption key (GUEK), leave the authentication key empty.
- **"The messages were decrypted, but could not be read"**: the encryption key is probably wrong. Check it, and enter the authentication key too if the grid company gave one: the messages are then checked, and setup tells you if they do not match the keys.
- **"…the list they hold is not one the integration knows"**: the keys are right, but the meter sends a list the integration does not read yet. [Open an issue](https://github.com/toreamun/amshan-homeassistant/issues/new) with the type of meter and the country.
- **"Serial port not found", or Home Assistant has no access to it**: see [The USB adapter in Linux](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-serial-port-and-network#the-usb-adapter-in-linux), also for Docker and virtual machines.
- **Energy 10 times too high, or values far too low**: see the decimals and the current transformer ratio under Options above.
- **Sensors unavailable**: no data has come for a while. The integration connects again by itself; if the sensors do not come back, check the reader, and see [Troubleshooting in the wiki](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting#sensors-become-unavailable).

All the messages of the setup, and what to do, are on the [troubleshooting page](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting) of the wiki.

When you [open an issue](https://github.com/toreamun/amshan-homeassistant/issues), attach the diagnostics: menu (⋮) of the entry → "Download diagnostics". They hide the meter ID.

A [debug log](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting#log-and-diagnostics) is different: it contains your meter ID and your energy use. Do not post it publicly unless you are fine with sharing that.

## Known limitations

- **Reads only.** The integration cannot change anything in the meter.
- **Not all meters.** DLMS over HAN from Iskraemeco, Landis+Gyr and Elgama, some Kamstrup lists, and old Dutch P1 meters (DSMR 2.2) cannot be read yet. Some OSS chips change the data on the way, so it cannot be read ([issue 48](https://github.com/toreamun/amshan-homeassistant/issues/48)).
- **Danish Kamstrup meters through a current transformer.** The Danish list does not tell the type of meter, so the current of such meters is shown ten times too high.
- **Encryption.** Encrypted data is read when it is sent as DLMS general-glo-ciphering with AES-GCM-128 (security suites 0 and 1), as Kamstrup meters in Denmark send it, and as encrypted P1 telegrams from Stoen meters in Poland. Other protection, such as AES-GCM-256 or compressed messages, is not read yet: setup tells you so.
- **The live energy is an estimate** between the hourly readings. In our measurements on two Norwegian meters, 0.2–1 % of the energy ended up in the wrong hour.
- **Kaifa MA304H3E and MA304T3** always send 0 for the voltage of phase L2 (MA304T3 also for the current), as they are made for the IT earthing system (230 V without neutral). These sensors are disabled when the meter is added. If you have them from an older version, you are asked once under Settings → System → Repairs.
- **AmsToMqttBridge and amsleser.no** do not pass on the meter messages over MQTT from firmware 2.5.0. Older firmware (2.3.0–2.4.11) with "HEX dump" may work, but is not tested.
- **One program per serial port.** Two programs reading the same serial port each get parts of the data. Use ser2net to share it.
- **Sensors for what the meter sends.** A meter that does not send a value, such as power per phase, gets no sensor for it.

## Remove a meter, or the integration

1. Remove the sensors of the meter from the energy dashboard, and from automations and helpers that use them.
2. Under Settings → Devices & services → AMS HAN meter, open the menu (⋮) of the entry for the meter and select "Delete".
3. To remove the integration, delete every entry. Home Assistant then offers to uninstall it. If you installed it without the Marketplace, delete the folder `custom_components/amshan` and restart Home Assistant.

> **AMS HAN meter is not part of the Home Assistant project.** It is a community integration, not made, endorsed or supported by the Home Assistant project, and it comes as is, without warranty.

## Like it?

A ⭐ on [GitHub](https://github.com/toreamun/amshan-homeassistant) helps others find the integration. If you want to support the work, you can [buy me a coffee](https://www.buymeacoffee.com/toreamun).

## More

<details>
<summary>How the live energy is calculated</summary>

The live sensors show the last hourly reading plus the power measured since. When the next reading comes, the value is adjusted so that it lies between the reading and 10 Wh above it. The reading itself can be up to 10 Wh below what the meter has really counted, as Aidon sends it in steps of 10 Wh. If the value were set equal to the reading, every small difference would move into the next hour. In our measurements on two Norwegian meters, 0.2–1 % of the energy ended up in the wrong hour when the data came evenly. While Home Assistant runs, the value never goes down, except when a later reading has confirmed that the meter was replaced or reset.

The attributes `last_reading` and `last_reading_time` show the last reading used. After installation the value is unknown until the first hourly reading. Every 15 minutes, and when it stops, Home Assistant saves what it needs to continue. After a power cut the value can be a little lower than the last one shown, and the energy dashboard then shows negative use in one period, which is made up for afterwards.

</details>

<details>
<summary>Serial ports, also over the network</summary>

Only one program should read from the port. The integration locks the port while it is connected. Use a name under `/dev/serial/by-id/` on Linux, as it stays the same when the adapter is plugged in again; a port entered as `/dev/ttyUSB0` is stored with its `/dev/serial/by-id/` name when the adapter has one.

The serial port field also takes a URL:

| You enter | Used for | Baud rate and parity are set in |
|---|---|---|
| `rfc2217://HOST:PORT` | A port shared with RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT` in ser2net) | Home Assistant |
| `socket://HOST:PORT` or `tcp://HOST:PORT` | Raw TCP (`accepter: tcp,PORT`), like "Network (TCP)" | The network device, such as ser2net |

The URL type must match the setup of ser2net: `rfc2217://` to raw TCP gives "Could not connect", and `socket://` or `tcp://` to RFC 2217 gives "No readable data came from the meter". `hwgrep://` and `spy://` are not supported; for an entry from an older version that uses them, select "Reconfigure" and give the device name.

If the port or host cannot be opened when Home Assistant starts, Home Assistant tries again, up to 10 minutes apart; select "Reload" on the entry to try at once. A USB adapter that is plugged in is picked up after a few seconds. See [Remote M-Bus device](https://github.com/toreamun/amshan-homeassistant/wiki/Remote-M-Bus-device) for ser2net and ESPHome.

</details>

- [Wiki](https://github.com/toreamun/amshan-homeassistant/wiki): readers, configuration and troubleshooting
- [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters)
- [Releases](https://github.com/toreamun/amshan-homeassistant/releases)
- The meter data is decoded by the [amshan](https://github.com/toreamun/amshan) library.
- License: [MIT](https://github.com/toreamun/amshan-homeassistant/blob/master/LICENSE)
