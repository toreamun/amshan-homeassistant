<img src="https://raw.githubusercontent.com/toreamun/amshan-homeassistant/master/custom_components/amshan/brand/icon.png" width="128" alt="logo">

[![GitHub Release](https://img.shields.io/github/release/toreamun/amshan-homeassistant?style=for-the-badge)](https://github.com/toreamun/amshan-homeassistant/releases)
[![License](https://img.shields.io/github/license/toreamun/amshan-homeassistant?style=for-the-badge)](LICENSE)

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

Målerne og landene integrasjonen er testet med, står på wikisiden [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters) (engelsk).

Integrasjonen benytter [local push](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/), og Home Assistant blir derfor oppdatert umiddelbart etter at måleren har sendt ut nye data på porten (2 sekund, 10 sekund, og hver hele time, avhengig av informasjonselement og målertype). Flere målere kan være tilknyttet samme Home Assistant-installasjon.

Integrasjonen krever Home Assistant 2026.11 eller nyere.

Tibber Pulse kan pakke flere målermeldinger i én MQTT-melding. Slike meldinger leses fra versjon 2026.12.1 for HAN-varianten og fra versjon 2026.12.2 for P1-varianten, der telegrammene også er komprimert.

**Se [wikien](https://github.com/toreamun/amshan-homeassistant/wiki/) for lesere og tips.**

## Oppsett

<!-- ha-marketplace:exclude-start -->
[![Åpne Home Assistant og vis integrasjonen, klar til å installeres.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)

Installer integrasjonen fra markedsplassen, som administrator: Innstillinger → Marketplace, søk etter «amshan», åpne integrasjonen og velg «Installer». Bekreft versjonen med «Installer» igjen. Oppsettet åpnes når den er installert. Se [wikien](https://github.com/toreamun/amshan-homeassistant/wiki/Nedlasting-av-integrasjonen) for installering uten markedsplassen.
<!-- ha-marketplace:exclude-end -->

[![Åpne Home Assistant og start oppsettet av AMS HAN meter.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=amshan)

Legg til «AMS HAN meter» med knappen over, eller under Innstillinger → Enheter og tjenester. Velg «USB-adapter eller serieport», «Nettverk (TCP)» eller «MQTT». En ESPHome-enhet med serieproxy står i listen over porter under «USB-adapter eller serieport».

Oppsettet venter på en melding fra måleren for å finne produsent, type og ID. Noen målere, som Kaifa, sender først en kort liste uten måler-ID; oppsettet venter da opptil 12 sekunder til på en liste med den. Mens måleren leses, viser oppsettet hva det gjør. Kommer det ingen data som kan leses, vises en feil, som regel innen et par minutter; se [Feilsøking](https://github.com/toreamun/amshan-homeassistant/wiki/Feils%C3%B8king) i wikien. En P1-måler settes opp fra det første telegrammet, eller fra det andre når baudrate eller paritet skal finnes. En måler som ikke sender ID-en sin, får ingen unik ID, og kan bare legges til på en serieport, vert og port eller et sett med MQTT-emner som ingen annen oppføring bruker, og ingen annen måler kan da legges til der. Oppsettet sier da hvilken oppføring som bruker tilkoblingen.

På Linux bør du bruke et enhetsnavn under `/dev/serial/by-id/` for en serieenhet, siden det som regel er det samme når enheten kobles til på nytt. Baudrate og paritet finnes ved å prøve, siden målere og adaptere varierer, og det som virker, lagres. Du kan også velge dem selv under «Avansert». P1 bruker ingen paritet (N).

Har integrasjonen en gammel enhet som ikke lenger er i bruk, for eksempel «Aidon None» fra en eldre versjon, kan du fjerne den med «Remove device» i menyen på kortet «Enhetsinformasjon» på enhetssiden. Blir det avvist, vent til sensorene for måleren har fått verdier, og prøv igjen. Enheten for måleren i bruk kan ikke fjernes slik; den fjernes sammen med oppføringen.

### Feltene i oppsettet

| Tilkobling | Felt | Verdi |
|---|---|---|
| Serieport | Serieport | En adapter i lista, eller et enhetsnavn eller en URL (se [Serieport](#serieport)) |
| Serieport, Avansert | Baudrate | Auto som standard: prøver 2400, 115200 og 9600. Du kan også skrive inn en annen verdi |
| Serieport, Avansert | Paritet | Auto som standard: prøver partall (E), ingen (N) og oddetall (O) |
| Serieport, Avansert | Databiter | 8 som standard |
| Serieport, Avansert | Stoppbiter | 1 som standard |
| Serieport, Avansert | Flytkontroll: XON/XOFF, RTS/CTS og DSR/DTR | Av som standard |
| Nettverk (TCP) | Vert | Navnet eller IP-adressen til enheten |
| Nettverk (TCP) | Port | TCP-porten som er satt opp i enheten, for eksempel i ser2net |
| MQTT | MQTT-emner | Ett eller flere emner som leseren sender på. MQTT-integrasjonen i Home Assistant må være satt opp først |

For `socket://` og `tcp://` brukes ikke feltene under «Avansert»: Porten stilles inn i enheten i andre enden.

### Endre tilkoblingen

Får måleren en ny port, adresse eller leser, velger du «Rekonfigurer» i menyen (⋮) til oppføringen under Innstillinger → Enheter og tjenester → AMS HAN meter. Skjemaet viser innstillingene som er i bruk, og du kan også bytte mellom serieport, nettverk og MQTT. Sensorene, historikken og valgene beholdes.

Måleren leses på den nye tilkoblingen før den lagres, og det må være samme måler. Er oppføringen satt opp med måler-ID, må måleren sende den samme ID-en. Er den satt opp uten, sammenlignes det som er kjent om måleren, som produsent og type, og du må bekrefte at det er den samme. En ny måler legges til som en egen oppføring.

Oppføringen stoppes mens måleren leses, siden den kan holde porten eller plassen på serveren. Det gjelder ikke når den gamle eller den nye tilkoblingen er MQTT. Den starter igjen når lesingen er ferdig, med de gamle innstillingene hvis tilkoblingen ikke ble endret.

## Valg

Under valgene for integrasjonen (Innstillinger → Enheter og tjenester → AMS HAN meter → Konfigurer) finnes:

- **Forhold for strømtransformator (skaleringsfaktor)** for strøm, effekt og energi. Noen målere er koblet via strømtransformator, for eksempel med faktor 50, og skaleringsfaktoren gir da riktige verdier. Den er 1 som standard, og må være et tall over 0. Endres faktoren etter at energistatistikk finnes, får statistikken et stort sprang for både timesavlesningen og den løpende energien: telleren endrer skala, og Home Assistant tar et fall som en ny teller som starter på null. Spranget må rettes under Innstillinger → Verktøy → Statistikk.
- **Intervall for løpende energi (sekunder)**: hvor ofte de løpende energisensorene skrives mens effekt mottas, 10–300 sekunder, standard 60. Verdien skrives også rett før hvert femte minutt og når en timesavlesning blir brukt, så intervallet endrer energistatistikken lite. Et kortere intervall oppdaterer verdien som vises oftere, men lagrer flere tilstander.

## Når det ikke kommer data

Sensorene blir utilgjengelige når det ikke har kommet data som kan leses fra måleren på en stund: seks ganger den lengste vanlige tiden mellom meldingene, men minst 30 sekunder og høyst 10 minutter. Til den vanlige tiden er kjent, er det 60 sekunder. De blir tilgjengelige igjen fra neste melding som kan leses. En nettverkstilkobling lukkes og åpnes på nytt hvis det ikke kommer noe i det hele tatt.

## Spenning på fase L2 for noen Kaifa-målere

Kaifa-målerne MA304H3E og MA304T3 er laget for IT-nett og måler ikke spenningen på fase L2. MA304T3 måler heller ikke strømmen på L2. De sender alltid 0 for disse verdiene, og det betyr ikke at det er feil på fasen.

Sensorene for disse verdiene er deaktivert når måleren legges til. Har du dem fra en eldre versjon, får du én gang spørsmål under Innstillinger → System → Reparasjoner om du vil deaktivere eller beholde dem. Historikken beholdes, og sensorene kan aktiveres igjen i innstillingene for entiteten.

## Fjerne integrasjonen

1. Åpne Innstillinger → Enheter og tjenester → AMS HAN meter, og velg «Slett» i menyen (⋮) til oppføringen. Enheten og sensorene fjernes sammen med den. Gjør dette for hver måler.
2. Er integrasjonen installert fra markedsplassen, spør Home Assistant når du sletter den siste oppføringen, om du vil avinstallere den også. Velg «Avinstaller» hvis du ikke vil bruke integrasjonen lenger. Du kan også gjøre det senere under Innstillinger → Marketplace: åpne integrasjonen (AMS HAN meter, før versjon 2026.12.5 AmsHan), velg «Avinstaller» i menyen (⋮) og bekreft. Er den installert uten markedsplassen, sletter du mappen `custom_components/amshan` i konfigurasjonsmappen. Ber Home Assistant om omstart under Innstillinger → System → Reparasjoner, starter du den på nytt der.

Brukes sensorene i energipanelet, i automasjoner eller i andre dashbord, må de fjernes der også. En leser som sender til MQTT, fortsetter å sende til den blir endret.

## Løpende energi (estimert)

Norske målere sender energitelleren én gang i timen, noen sekunder etter hver hele time. Sensorene med timesavlesningen («Akkumulert aktiv importenergi (timesavlesning)») endrer seg derfor først når avlesningen kommer, og energipanelet i Home Assistant legger hele timens forbruk i timen etter.

Sensorene «Akkumulert aktiv importenergi (løpende, estimert)» og «Akkumulert aktiv eksportenergi (løpende, estimert)» viser energien mens den brukes. Verdien er siste timesavlesning pluss effekten som er målt siden. Når måleren sender timesavlesningen av energitelleren, justeres verdien slik at den ligger mellom avlesningen og 10 Wh over den (se under). Verdien går ikke ned, bortsett fra når måleren er byttet eller nullstilt og en avlesning fra en senere time har bekreftet det. Attributtene `last_reading` og `last_reading_time` viser den siste avlesningen som er brukt, og tiden den gjelder for: hele timen, eller når den kom for målere som sender den i hver melding. Etter installasjon er verdien ukjent til første timesavlesning kommer.

Home Assistant lagrer det som trengs for å fortsette etter en omstart hvert 15. minutt og når Home Assistant stopper. Stopper Home Assistant uten å avslutte, for eksempel ved strømbrudd, kan verdien etter omstarten være lavere enn den siste som ble vist. Er nedgangen under 10 %, slik den blir for en måler som har vært i bruk en stund, viser energipanelet negativt forbruk i én periode, som tas igjen etterpå. For en ny måler med en telleverdi under ca. ti ganger forbruket i et kvarter, kan nedgangen bli 10 % eller mer, og da tolker Home Assistant den som en nullstilt teller. Den innebygde integralsensoren i Home Assistant har samme begrensning.

### Hvilken sensor i energipanelet?

Velg én av dem for forbruk, og tilsvarende for retur:

| | Løpende, estimert (anbefalt for norske målere) | Timesavlesning |
|---|---|---|
| Sensor | `sensor.<produsent>_active_energy_import_estimated` | `sensor.<produsent>_active_power_import_total` |
| Time forbruket havner i | Timen det ble brukt, fordelt på femminutters perioder | Timen etter, fordi avlesningen kommer etter timen |
| Kostnad med timespris | Priset omtrent når strømmen ble brukt | Priset med prisen i timen etter |
| Oppdateres | Mens strøm brukes (standard minst hvert minutt) | Én gang i timen |
| Grunnlag | Siste avlesning pluss målt effekt, justert ved hver avlesning | Målerens egen teller, uendret |
| Avvik fra måleren per time | Små; i våre målinger på to norske målere havnet 0,2–1 % av energien i feil time når dataene kom jevnt | Ingen i mengde, men hele timen er forskjøvet én time |
| Når data mangler | Energien fra perioden kommer med neste avlesning | Det samme |
| Lagrede tilstander | Opptil ca. 1 750 i døgnet med standard intervall | 24 i døgnet |
| Svenske målere og P1 | Ikke nødvendig, av som standard (se under) | Riktig time, fordi telleren kommer i hver melding |

Velg timesavlesningen hvis du vil ha målerens egne tall uten noen beregning og kan leve med at forbruket vises en time for sent, eller hvis måleren sender telleren i hver melding.

### Koble til energipanelet

Åpne Energi-panelet og velg «Energikonfigurasjon» (eller gå til `/config/energy`). Under fanen Elektrisitet, i delen Strømnett, velger du «Legg til nettilkobling», eller endrer nettilkoblingen du har, og fyller ut:

| Felt | Løpende, estimert | Timesavlesning |
|---|---|---|
| Energi importert fra nettet | `sensor.<produsent>_active_energy_import_estimated` | `sensor.<produsent>_active_power_import_total` |
| Energi eksportert til nettet (hvis du produserer strøm) | `sensor.<produsent>_active_energy_export_estimated` | `sensor.<produsent>_active_power_export_total` |

`<produsent>` er målerprodusenten med små bokstaver, for eksempel `sensor.aidon_active_energy_import_estimated`, `sensor.kaifa_…` eller `sensor.kamstrup_…`. Har du flere målere fra samme produsent, eller har du endret entitets-ID-en, ser du riktig ID i entitetsinnstillingene. Bruk ikke begge samtidig, da telles forbruket to ganger. Pris settes i energipanelet; integrasjonen regner ikke kostnad.

For å se effekten i sanntid i energipanelet velger du i samme dialog «To sensorer» under «Effektmåling», og fyller ut:

| Felt | Sensor |
|---|---|
| Strøm importert fra nettet | `sensor.<produsent>_active_power_import` |
| Strøm eksportert til nettet | `sensor.<produsent>_active_power_export` |

Home Assistant lager da en hjelpesensor med netto effekt (import minus eksport). Effekten vises bare; forbruket regnes fortsatt fra energisensoren, så dette kan brukes sammen med begge valgene over.

- Bytter du sensor i energipanelet, vises ikke lenger forbruket før byttet i panelet. Dataene ligger fortsatt i databasen.
- Mangler data en stund, for eksempel mens Home Assistant starter på nytt, kommer energien fra den perioden med neste timesavlesning.
- Stiger avlesningen mye mer enn den målte effekten tilsier, brukes den først når en avlesning fra en senere time bekrefter den. Er ingen avlesning brukt på tre timer, skriver integrasjonen en advarsel i loggen. Timesensoren viser da målerens tall.
- Svenske målere og P1-målere sender telleren i hver melding. Der er timesensoren allerede riktig. De løpende sensorene lages som av når de tre første fullstendige listene etter at måleren er lagt til, alle har telleren, slik de har fra svenske målere og P1. En norsk måler som legges til akkurat når timeslista kommer, får dem slått på fra neste liste. Sensorene kan slås på i entitetsinnstillingene.

### Hvorfor fra avlesningen til 10 Wh over, og ikke lik avlesningen

- Avlesningen kommer noen sekunder etter timen. Da har energipanelet allerede fått timens forbruk fra det beregnede tallet, så en justering havner i den nye timen. Hvis verdien alltid ble satt lik avlesningen, ville hvert lille avvik bli flyttet til neste time.
- Avlesningen er selv unøyaktig. En Aidon-måler sender telleren i steg på 10 Wh. Viser den 100,00 kWh, kan telleren egentlig stå på alt fra 100,000 til 100,009 kWh, hvis måleren kutter av og ikke runder av (det har vi antatt, ikke bekreftet).
- Derfor justeres bare tall som ikke kan stemme med avlesningen, og bare til nærmeste grense. Med avlesningen 100,00 kWh:
  - 100,006 kWh passer og blir stående.
  - 99,995 kWh er for lavt og heves til 100,000. De 5 Wh havner i den nye timen.
  - 100,025 kWh er for høyt. Det beregnede tallet settes ned til 100,010, men siden verdien som vises aldri går ned, står den stille på 100,025 til forbruket har tatt igjen de 15 Wh. Den nye timen får da 15 Wh mindre.
- For målere som sender telleren i hele Wh, som Kaifa, er båndet bredere enn oppløsningen. Der tar det opp små feil i den målte effekten.
- I våre målinger på to målere ga båndet mindre energi i feil time enn å sette verdien lik avlesningen. Et bredere bånd ga litt mindre, men 10 Wh dekker oppløsningen og holder verdien nærmere telleren.

## Serieport

Integrasjonen låser serieporten så lenge den er koblet til. På Linux og macOS er det en rådgivende lås (`flock`): andre programmer som også låser porten, får ikke åpnet den samtidig, men programmer som ikke låser porten, blir ikke stoppet. På Windows kan en serieport bare åpnes av ett program om gangen.

Bare ett program bør lese fra porten. Når to programmer leser fra samme serieport, får hvert av dem bare deler av datastrømmen. Står leseren på en annen maskin, kan for eksempel [ser2net](https://github.com/cminyard/ser2net) gjøre porten tilgjengelig over nettverket, og integrasjonen kobles til over TCP/IP. Med tilkoblingstypen nettverk (TCP/IP) må ser2net bruke rå TCP (`accepter: tcp,PORT`).

Integrasjonen åpner serieporter med [serialx](https://github.com/puddly/serialx). Feltet for serieport godtar også en URL: `rfc2217://VERT:PORT` for en port som er delt med RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT` i ser2net), og `socket://VERT:PORT` eller `tcp://VERT:PORT` for rå TCP. Med RFC 2217 settes baud, databiter, paritet og stoppbiter i Home Assistant; med rå TCP settes de i ser2net. URL-typen må passe med oppsettet i ser2net: `rfc2217://` mot rå TCP gir «Kunne ikke koble til», og `socket://` eller `tcp://` mot RFC 2217 gir «Fikk ingen data fra måleren som kunne leses».

URL-typene i pyserial som serialx ikke har, som `hwgrep://` og `spy://`, støttes ikke lenger. **Ved oppgradering:** en oppføring som er satt opp med en slik URL, kobler ikke til lenger. Velg «Rekonfigurer» for oppføringen og oppgi enhetsnavnet, på Linux det under `/dev/serial/by-id/`.

Når Home Assistant starter eller oppføringen lastes, åpnes porten eller forbindelsen til verten først. Går ikke det, for eksempel fordi adapteren ikke er satt inn, står oppføringen som ikke klar med grunnen, og Home Assistant prøver igjen med økende mellomrom, opptil 10 minutter mellom hvert forsøk. Starter Home Assistant før en ser2net-maskin eller ESP-bro er oppe, for eksempel etter et strømbrudd, kan det derfor gå opptil 10 minutter fra den er oppe til det kommer data. Velg «Last inn på nytt» på oppføringen for å prøve med en gang. Når Home Assistant ser at en USB-adapter settes inn, lastes en oppføring som venter på porten, etter noen sekunder og uten å vente på neste forsøk. Det gjelder når porten er lagret som lenken under `/dev/serial/by-id/` eller som enheten adapteren får, for eksempel `/dev/ttyUSB0`. En URL-type eller innstilling som ikke kan virke, vises som en feil og prøves ikke igjen. Mister integrasjonen forbindelsen senere, prøver den selv å koble til igjen, med økende mellomrom opp til ett minutt, også om porten da er låst av et annet program. Når du legger til en serieport, velger du den i lista, som også har ESPHome-enheter med serieproxy, eller skriver den inn. Ingen port åpnes før du sender skjemaet. En port som skrives inn som `/dev/ttyUSB0`, lagres som lenken under `/dev/serial/by-id/` når adapteren har en slik lenke, fordi nummeret kan endre seg når adapteren kobles til på nytt. En ren `socket://VERT:PORT` uten noe mer lagres som en nettverkstilkobling (TCP/IP).

## Serieenhet på en annen maskin

Er enheten koblet til en Linux-maskin, kan [ser2net](https://github.com/cminyard/ser2net) gjøre den tilgjengelig over TCP/IP. Denne ser2net-konfigurasjonen i YAML (`/etc/ser2net.yaml`) gjør en M-Bus-serieenhet med 2400 baud, 8 databiter, partall paritet og 1 stoppbit (8E1) tilgjengelig på TCP-port 3001. Med `kickolduser` erstatter en ny tilkobling den gamle:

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

Energisensorene for import og eksport (eksport er aktuelt hvis du produserer strøm) kan kobles til [Home Assistant Energy](https://www.home-assistant.io/blog/2021/08/04/home-energy-management/). Bruk de løpende sensorene for å få forbruket i riktig time (se [Koble til energipanelet](#koble-til-energipanelet)):

![image](https://user-images.githubusercontent.com/12134766/150021268-28f01386-0583-4f76-9b78-b35882d2019e.png)

Sensorene for spenning og forbruk kan man f.eks selv sette opp i Home Assistant som sensor ("speedometer") eller historikk (graf).

![image](https://user-images.githubusercontent.com/12134766/150298075-d21617c5-7e17-44b3-8fc7-196af9f22f08.png)
