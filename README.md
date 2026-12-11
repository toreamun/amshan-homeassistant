<img src="https://github.com/home-assistant/brands/blob/master/custom_integrations/amshan/icon.png" width="128" alt="logo">

[![GitHub Release](https://img.shields.io/github/release/toreamun/amshan-homeassistant?style=for-the-badge)](https://github.com/toreamun/amshan-homeassistant/releases)
[![License](https://img.shields.io/github/license/toreamun/amshan-homeassistant?style=for-the-badge)](LICENSE)

[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg?style=for-the-badge)](https://github.com/hacs/integration)
![Project Maintenance](https://img.shields.io/badge/maintainer-Tore%20Amundsen%20%40toreamun-blue.svg?style=for-the-badge)
[![buy me a coffee](https://img.shields.io/badge/If%20you%20like%20it-Buy%20me%20a%20coffee-orange.svg?style=for-the-badge)](https://www.buymeacoffee.com/toreamun)

[English](README.en.md)

# AMS HAN Home Assistant integrasjon

Home Assistant-integrasjon for norske og svenske strømmålere. Både DLMS- og P1-format støttes. Integrasjonen skal i prinsippet fungere med alle typer lesere som videresender datastrømmen fra måleren direkte ([serieport/TCP-IP](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk)) eller oppdelt som [meldinger til MQTT](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT). Noen aktuelle lesere er:
| Leser | stream/MQTT | DLMS/P1 |Land|
| ------------------------------------------------------------------------------------------------- | ----------- | ---------- |--|
| [Tibber Pulse](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#tibber-pulse) | MQTT | DLMS og P1 | NO, SE|
| [energyintelligence.se P1 elmätaravläsare](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#energyintelligencese-p1-elm%C3%A4taravl%C3%A4sare) | MQTT | P1 | SE |
| [AmsToMqttBridge og amsleser.no](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-MQTT#amstomqttbridge-og-amsleserno) [ver 2.1](https://github.com/gskjold/AmsToMqttBridge/milestone/22) | MQTT | DLMS | NO, SE? |
| [M-BUS slave](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk#m-bus-enhet) | stream | DLMS | NO, SE |
| [Oss brikken](https://github.com/toreamun/amshan-homeassistant/wiki/Lesere-serieport-og-nettverk#oss-brikken) | stream | DLMS | NO |

Integrasjonen benytter [local push](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/), og Home Assistant blir derfor oppdatert umiddelbart etter at måleren har sendt ut nye data på porten (2 sekund, 10 sekund, og hver hele time, avhengig av informasjonselement og målertype). Flere målere kan være tilknyttet samme Home Assistant-installasjon.

Integrasjonen krever Home Assistant 2026.11 eller nyere.

Tibber Pulse kan pakke flere målermeldinger i én MQTT-melding. Slike meldinger leses fra versjon 2026.12.1 for HAN-varianten og fra versjon 2026.12.2 for P1-varianten, der telegrammene også er komprimert.

**Se [Wiki](https://github.com/toreamun/amshan-homeassistant/wiki/) for installasjon og tips.**

## Oppsett

Installer integrasjonen med [HACS](https://hacs.xyz/), start Home Assistant på nytt, og legg til «AMS HAN meter» under Innstillinger → Enheter og tjenester. Velg en serieport, en nettverkstilkobling (TCP/IP) eller MQTT-emner.

Oppsettet venter på en melding fra måleren for å finne produsent, type og ID. Noen målere, som Kaifa, sender først en kort liste uten måler-ID; oppsettet venter da opptil 12 sekunder til på en liste med den. En P1-måler settes opp fra det første telegrammet. En måler som ikke sender ID-en sin, får ingen unik ID, så pass på at du ikke legger den til to ganger.

På Linux bør du bruke et enhetsnavn under `/dev/serial/by-id/` for en serieenhet, siden det som regel er det samme når enheten kobles til på nytt. Merk at noen M-BUS-enheter bruker partall paritet (even parity).

## Valg

Valgene har en skaleringsfaktor for strøm, effekt og energi. Noen målere er koblet via en strømtransformator, for eksempel med faktor 50, og skaleringsfaktoren gir da riktige verdier.

## Serieport

Integrasjonen låser serieporten så lenge den er koblet til. På Linux og macOS er det en rådgivende lås (`flock`): andre programmer som også låser porten, får ikke åpnet den samtidig, men programmer som ikke låser porten, blir ikke stoppet. På Windows kan en serieport bare åpnes av ett program om gangen.

Bare ett program bør lese fra porten. Når to programmer leser fra samme serieport, får hvert av dem bare deler av datastrømmen. Står leseren på en annen maskin, kan for eksempel [ser2net](https://github.com/cminyard/ser2net) gjøre porten tilgjengelig over nettverket, og integrasjonen kobles til over TCP/IP. Bruk rå TCP i ser2net (`accepter: tcp,PORT`); integrasjonen støtter ikke RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT`).

Hvis porten er låst av et annet program, prøver integrasjonen å koble til igjen, med økende mellomrom, til porten er ledig. Når du legger til en serieport, foreslår integrasjonen den første porten under `/dev/serial/by-id` som den kan åpne og låse. Porter som er låst av et annet program, blir ikke foreslått, og innstillingene deres blir ikke endret av søket.

## Serieenhet på en annen maskin

Er enheten koblet til en Linux-maskin, kan [ser2net](https://github.com/cminyard/ser2net) gjøre den tilgjengelig over TCP/IP. Denne ser2net-konfigurasjonen i YAML (`/etc/ser2net.yaml`) gjør en M-BUS-serieenhet med 2400 baud, 8 databiter, partall paritet og 1 stoppbit (8E1) tilgjengelig på TCP-port 3001. Med `kickolduser` erstatter en ny tilkobling den gamle:

```yaml
connection: &han
  accepter: tcp,3001
  enable: on
  options:
    kickolduser: true
  connector: serialdev,/dev/ttyUSB0,2400e81,local
```

Velg så nettverkstilkobling i oppsettet, og skriv inn vertsnavn og port.

# Muligheter i Home Assistant

![image](https://user-images.githubusercontent.com/12134766/150297088-535246b1-bd95-406c-8f52-6007a6220e6d.png)

Totalmålingene for import og eksport (aktuelt hvis du produserer strøm) kan kobles til [Home Assistant Energy](https://www.home-assistant.io/blog/2021/08/04/home-energy-management/):

![image](https://user-images.githubusercontent.com/12134766/150021268-28f01386-0583-4f76-9b78-b35882d2019e.png)

Sensorene for spenning og forbruk kan man f.eks selv sette opp i Home Assistant som sensor ("speedometer") eller historikk (graf).

![image](https://user-images.githubusercontent.com/12134766/150298075-d21617c5-7e17-44b3-8fc7-196af9f22f08.png)
