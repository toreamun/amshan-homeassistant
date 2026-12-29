![AMS HAN meter: see your electricity use as it happens.](docs/images/banner.svg)

**[English](README.md)**

**Se strømforbruket ditt i sanntid.**

<!-- ha-marketplace:exclude-start -->
[![GitHub stars](https://img.shields.io/github/stars/toreamun/amshan-homeassistant?style=flat&label=stars&labelColor=1A1557&color=5142DB)](https://github.com/toreamun/amshan-homeassistant/stargazers)
[![Latest release](https://img.shields.io/github/v/release/toreamun/amshan-homeassistant?style=flat&labelColor=1A1557&color=5142DB)](https://github.com/toreamun/amshan-homeassistant/releases)
[![Home Assistant](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Ftoreamun%2Famshan-homeassistant%2Fmaster%2Fhacs.json&query=%24.homeassistant&label=Home%20Assistant&suffix=%2B&color=5142DB&labelColor=1A1557&style=flat)](https://www.home-assistant.io/)
[![Marketplace: Default](https://img.shields.io/badge/Marketplace-Default-5142DB?style=flat&labelColor=1A1557)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)
<!-- ha-marketplace:exclude-end -->

En leser i kundeporten på strømmåleren sender dataene fra måleren videre til Home Assistant: [HAN-porten](https://blogg.sintef.no/energi/han-porten-smarte-strommalere-ams) på norske målere, og HAN- eller P1-porten i andre land. Home Assistant får effekt, strøm, spenning og energi med noen sekunders mellomrom, også fra målere som krypterer dataene. Alt skjer lokalt hos deg, uten skytjeneste. Integrasjonen kom i 2020. Den bygger på biblioteket [amshan](https://github.com/toreamun/amshan) fra 2019, året nettselskapene i Norge måtte la kundene lese av måleren lokalt.

> **Nylig lagt til**, i tillegg til målerne under Dette trenger du nedenfor. Dette er testet, men vi har ennå ingen rapporter fra brukere med egne målere:
>
> - **P1-målere som sender energien per tariff** og ingen total, slik som i Nederland, Belgia og Sveits: en sensor for hver tariff (se Energipanelet), og snitteffekten i inneværende periode fra belgiske og sveitsiske målere. 2026.12.10.
> - **Eldre nederlandske P1-målere (DSMR 4.0)** som ikke sender spenning, får nå sensorer. 2026.12.10.
> - **Krypterte P1-telegrammer fra Stoen-målere i Polen**, med nøklene fra nettselskapet. 2026.12.10.
> - **Danske Kamstrup-målere** som sender lista DLMS push 1, med effektfaktor og energi per fase, og oppsett, alternativer og sensornavn på dansk. 2026.12.8.
> - **Kryptert DLMS** (general-glo-ciphering med AES-GCM-128), slik danske Kamstrup-målere sender det, med nøklene fra nettselskapet. 2026.12.8.
>
> **Fortell oss hvordan det virker for deg**, også når det virker, og også om måleren din er fra et land som ikke er nevnt her: [opprett en issue](https://github.com/toreamun/amshan-homeassistant/issues/new) med målermodell, nettselskap, leser og hvordan den er koblet til, og om dataene er krypterte. Legg aldri ut nøklene eller måler-ID-en, og sjekk logger før du deler dem.

Med integrasjonen kan du:

- følge forbruket time for time, med kostnad, i energipanelet;
- se hvor mye strøm du bruker akkurat nå, og hvordan belastningen fordeler seg på fasene;
- få varsel før en time blir dyr, når nettleien avhenger av timene med høyest forbruk.

![En historikkgraf i Home Assistant med effekten i et hjem gjennom et døgn.](docs/images/power-nb.png)

## Dette trenger du

1. **En strømmåler med åpen port.** Disse virker:
   - **HAN-porten:** norske AMS-målere fra Aidon, Kaifa og Kamstrup som følger HAN-standarden, svenske målere fra de samme produsentene, Kamstrup-målere med den norske lista i andre land, og danske Kamstrup-målere som sender lista DLMS push 1.
   - **P1-porten, i alle land:** målere som sender P1-telegrammer (DSMR og lignende). Testet med telegrammer fra Nederland, Belgia, Luxembourg, Sverige, Danmark, Finland og Sveits, og krypterte fra Stoen-målere i Polen.
   - **Språk:** oppsett, alternativer og sensornavn finnes på engelsk, norsk (bokmål og nynorsk), svensk og dansk.

   Målerne som er testet, står i [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters) (engelsk). I Norge er porten stengt til du ber nettselskapet åpne den. Nettselskapet skal legge til rette for at du kan koble utstyr til måleren for å lese den av lokalt ([avregningsforskriften § 4-4](https://lovdata.no/dokument/SF/forskrift/1999-03-11-301/KAPITTEL_4#%C2%A74-4)), og mange lar deg åpne porten selv på nettsidene sine. NVE har sagt at nettselskapet dekker eventuelle kostnader ved å åpne den ([brev av 29. september 2016, side 3](https://www.nve.no/Media/4748/201603500-6-om-informasjon-til-kunden-via-han-porten-p%C3%A5-str%C3%B8mm%C3%A5leren-obis-koder-1840798_2_0.pdf)).
2. **En leser i porten** som sender rådataene fra måleren videre, uendret. **Det enkleste er en kabel på USB** til maskinen med Home Assistant. Ingenting å sette opp på leseren, og ingenting som kan slutte å virke med ny fastvare:

   - **HAN-porten (norske målere):** en [M-Bus-adapter på USB](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-serial-port-and-network#m-bus-device), med en nettverkskabel der den andre enden er klippet av: pinne 1 og 2 til adapteren. HAN-porten er M-Bus, så adapteren trengs.
   - **P1-porten, også den svenske HAN-porten:** en P1-kabel på USB, for eksempel de som står i [DSMR-dokumentasjonen til Home Assistant](https://www.home-assistant.io/integrations/dsmr/) (engelsk). Landis+Gyr E360 trenger en kabel laget for den. P1 er en vanlig seriell linje på 115200 baud, ikke M-Bus. Dette skal virke, men vi har ikke testet en bestemt kabel.

   Andre lesere, hvis du vil ha det trådløst, eller Home Assistant står langt fra måleren:

   | Leser | Tilkobling | Innsats |
   |---|---|---|
   | [Tibber Pulse](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-MQTT#tibber-pulse) (HAN og P1) | MQTT | Lav: ferdig leser, men sett den først opp for din egen MQTT-server: nullstill den, koble til dens eget Wi-Fi og fyll ut et skjema (stegene står i wikien). Tibber-appen får da ikke lenger dataene |
   | P1-lesere fra [energyintelligence.se](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-MQTT#energyintelligencese-p1-meter-readers) | MQTT | Lav: ferdig leser, også som byggesett |
   | M-Bus-adapter på en annen maskin, via [ser2net eller ESPHome](https://github.com/toreamun/amshan-homeassistant/wiki/Remote-M-Bus-device) | Nettverk | Middels: en liten datamaskin med adapteren, eller i stedet en ESP32 med et M-Bus-til-TTL-kort, ved måleren, som du setter opp selv |

   Du kan også lage leseren selv: alt som sender råmeldingene fra måleren videre, over serieport, TCP eller MQTT, virker. Lesere som bare sender bearbeidede data, som verdier i JSON, kan ikke brukes.
3. **Home Assistant 2026.11 eller nyere.** Bruker leseren MQTT, trenger du en MQTT-server, for eksempel appen Mosquitto broker, og MQTT-integrasjonen må være satt opp først: se [Setting up a broker](https://www.home-assistant.io/integrations/mqtt/#setting-up-a-broker) i dokumentasjonen til Home Assistant (engelsk).

Noen få målere kan ikke leses ennå: se Kjente begrensninger lenger ned. **Har du en DSMR P1-måler** (Nederland, Belgia, Luxembourg, Sverige)? Da kan du også bruke den innebygde [DSMR](https://www.home-assistant.io/integrations/dsmr/)-integrasjonen.

## Dette får du

Én enhet per måler, med sensorer for verdiene måleren sender:

![Enhetssiden for en måler i Home Assistant, med effekt, strøm, spenning og energi.](docs/images/device-nb.png)

Hvilke sensorer du får, og hvor ofte de oppdateres, avhenger av måleren og landet. De vanligste:

| Sensorer | Måleenhet | Oppdateres |
|---|---|---|
| Effekt import og eksport, totalt | W | Med noen sekunders mellomrom. Norske målere: import hvert 2,5. eller 10. sekund, eksport hvert 10. sekund |
| Effekt per fase | W | Bare fra målere som sender det, som noen P1-målere |
| Strøm og spenning per fase | A, V | Norske målere hvert 10. sekund, for fasene måleren sender |
| Energi import og eksport, løpende (estimert) | kWh | Én gang i minuttet som standard, kan endres under Alternativer. Deaktivert som standard når måleren sender telleren i hver melding |
| Energi import og eksport, timesavlesning: telleren i måleren | kWh | Norske målere én gang i timen, noen sekunder over hel time; svenske målere, danske Kamstrup-målere og P1 i hver melding |
| Reaktiv effekt og energi | var, kvarh | Fra målere som sender det. Norske målere: effekt hvert 10. sekund, energi én gang i timen |
| Effektfaktor, totalt og per fase | | Fra målere som sender det, som danske Kamstrup-målere og noen P1-målere. Per fase deaktivert som standard |
| Energi import og eksport per fase | kWh | Fra målere som sender det, som danske Kamstrup-målere, i hver melding. Deaktivert som standard |
| Energi import og eksport per tariff | kWh | Fra P1-målere som sender det, i hver melding. Aktivert som standard bare når måleren ikke sender totalen, som i Nederland, Belgia og Sveits |
| Snitteffekt import i inneværende periode | W | Fra P1-målere som sender det, som i Belgia og Sveits |
| Måler-ID, produsent, type og listeversjon | | Diagnostikk, deaktivert som standard |
| Frekvens, aktiv tariff, strømbrudd, spenningsfall og spenningstopper | | Fra P1-målere som sender dem. Diagnostikk, deaktivert som standard |

Hvor ofte avhenger av måleren: integrasjonen får dataene når måleren sender dem, og spør ikke etter dem. Reaktiv effekt per fase og per kvadrant, reaktiv energi per tariff og kvadrant, tilsynelatende effekt og summen av import og eksport (|A|) er også deaktivert som standard. «(Q1+Q4)» og lignende i sensornavnene er målerens egne betegnelser. Du trenger ikke bry deg om dem.

Sensorene blir utilgjengelige når det ikke har kommet data på en stund (seks ganger det vanlige intervallet, minst 30 sekunder), og tilgjengelige igjen med neste melding. Når du må velge noe, for eksempel desimalene på noen Kamstrup-målere, spør integrasjonen under Innstillinger → System → Reparasjoner.

<!-- ha-marketplace:exclude-start -->
## Installering

[![Åpne Home Assistant og vis integrasjonen, klar til å installeres.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=toreamun&repository=amshan-homeassistant&category=integration)

Som administrator: Innstillinger → Marketplace, søk etter «amshan», åpne integrasjonen og velg «Installer». For installering uten Marketplace, se [wikien](https://github.com/toreamun/amshan-homeassistant/wiki/Installation) (engelsk).

[![Åpne Home Assistant og start oppsettet av AMS HAN meter.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=amshan)
<!-- ha-marketplace:exclude-end -->

## Oppsett

Oppsettet åpnes når integrasjonen er installert. Senere legger du til en måler under Innstillinger → Enheter og tjenester → «Legg til integrasjon» → «AMS HAN meter». Velg hvordan måleren er koblet til:

- **«USB-adapter eller serieport»**: velg porten i lista. Den viser også ESPHome-serieproxyer. Integrasjonen prøver seg fram til riktig baudrate og paritet.
- **«Nettverk (TCP)»**: vert og port til en enhet som deler HAN-porten, som ser2net eller ESPHome.
- **«MQTT»**: emnet leseren publiserer til. Skriv ett emne i hvert felt.

Oppsettet venter på en melding fra måleren for å finne produsent, type og måler-ID. Det tar som regel noen sekunder, og kan ta et par minutter. Krypterer måleren dataene, blir du så spurt om nøklene, som du får fra nettselskapet. Kamstrup-målere som sender den norske eller den danske lista (DLMS push 1), sier ikke oppløsningen på energien, så du blir spurt hvor mange desimaler displayet viser; teksten for Danmark vises når landet i Home Assistant er Danmark. Danske Kamstrup-målere sender ikke måler-ID: oppsettet tar da noen sekunder lenger, og «Rekonfigurer» ber deg bekrefte måleren. **Ingen data?** Se Feilsøking lenger ned.

Har du fått ny port, adresse eller leser til samme måler, eller nye nøkler fra nettselskapet? Velg «Rekonfigurer» i menyen (⋮) til oppføringen for måleren. Sensorene og historikken beholdes. En måler med nøkler blir da lest på nytt, og oppsettet spør om nye nøkler hvis de lagrede ikke virker lenger. Har du flere målere, legger du til integrasjonen én gang per måler.

<details>
<summary>Alle feltene i oppsettet</summary>

| Tilkobling | Felt | Hva du skriver inn |
|---|---|---|
| Serieport | Serieport | En adapter i lista, et enhetsnavn som `/dev/serial/by-id/…`, eller en URL (se «Serieporter, også over nettverk» helt til slutt) |
| Serieport, «Avansert» | Baudrate | «Auto» prøver 2400, 115200 og 9600. Du kan også skrive inn en annen verdi, fra 50 til 4000000 |
| Serieport, «Avansert» | Paritet | «Auto» prøver partall (E), ingen (N) og oddetall (O) |
| Serieport, «Avansert» | Databiter, stoppbiter | 8 og 1 som standard |
| Serieport, «Avansert» | Flytkontroll (XON/XOFF, RTS/CTS, DSR/DTR) | Av som standard |
| Nettverk (TCP) | Vert, port | Vertsnavnet eller IP-adressen til nettverksenheten, og TCP-porten som er satt opp i den, for eksempel i ser2net |
| MQTT | MQTT-emner | Emnene leseren publiserer til |
| Alle, en måler som krypterer dataene | Krypteringsnøkkel (GUEK) | 32 heksadesimale sifre, fra nettselskapet. Lagres i Home Assistant, og vises ikke i loggen eller diagnostikken |
| Alle, en måler som også autentiserer dataene | Autentiseringsnøkkel (GAK) | 32 heksadesimale sifre, hvis nettselskapet ga den. Med den blir hver melding kontrollert mot taggen sin; uten den leses meldingene uten den kontrollen, og en feil krypteringsnøkkel kan bare mistenkes |
| Alle, Kamstrup med den norske eller den danske lista (DLMS push 1) | Desimaler for energien på displayet | Det displayet på måleren viser: to desimaler (standard) eller tre. Kan endres senere under Alternativer |

Med `socket://`, `tcp://` og «Nettverk (TCP)» brukes ikke feltene under «Avansert»: dem stiller du inn i nettverksenheten.

</details>

## Energipanelet

**Bruk den løpende energisensoren når den er aktivert, ellers timesavlesningen.** De løpende sensorene er for målere som sender telleren bare én gang i timen, slik norske målere gjør. For målere som sender den i hver melding, slik svenske målere, danske Kamstrup-målere og P1-målere med totalen gjør, deaktiverer integrasjonen de løpende sensorene, og timesavlesningen er like god.

**Målere som sender energien per tariff og ingen total**, slik nederlandske, belgiske og sveitsiske P1-målere gjør, får i stedet en sensor for hver tariff, og de løpende sensorene er deaktivert. Legg til hver tariff, for eksempel «Akkumulert aktiv importenergi (A+) tariff 1» og «… tariff 2», som «Grid consumption», og eksporttariffene som «Return to grid»: til sammen er de telleren i måleren. Satte du opp måleren med en eldre versjon, er de løpende sensorene fortsatt aktivert og viser ingenting: deaktiver dem, og ta dem ut av energipanelet.

1. Gå til Innstillinger → Energi. Home Assistant lister opp energisensorene til måleren som ikke er i panelet ennå (boksen er på engelsk i Home Assistant 2026.12).
2. På «Akkumulert aktiv importenergi (løpende, estimert)» velger du «Grid consumption» og så «Add». Uten løpende sensorer legger du til «Akkumulert aktiv importenergi (timesavlesning)» i stedet, eller tariffsensorene over for en måler som ikke sender totalen.
3. Produserer du strøm selv, legger du til eksportsensoren av samme slag som «Return to grid».
4. Velg «Dismiss» på de andre. **Legg aldri inn både den løpende sensoren og timesavlesningen for samme retning.** Da telles forbruket to ganger.

![Forslagene til energisensorer i Home Assistant, med den løpende importsensoren valgt som forbruk fra nettet.](docs/images/energy-nb.png)

Energipanelet viser da forbruket time for time:

![Energipanelet i Home Assistant, med søyler for energien brukt hver time gjennom et døgn, fra den løpende sensoren.](docs/images/energy-hours-nb.png)

**Hvorfor løpende?** En norsk måler sender telleren noen sekunder over hel time. Med timesavlesningen havner det du brukte mellom 17 og 18, i timen 18–19, og får prisen for den timen. Den løpende sensoren legger sammen effekten etter hvert som den måles, så nesten alt forbruket havner i timen det ble brukt. Det er et estimat: se Kjente begrensninger. Du trenger ingen integralhjelper: den løpende sensoren regner ut energien fra effekten over tid, og justerer den når neste avlesning fra måleren kommer.

Entitets-ID-ene, der `<produsent>` er produsenten av måleren, for eksempel `aidon`, `kaifa` eller `kamstrup`:

| Sensor | Entitets-ID |
|---|---|
| Løpende energi | `sensor.<produsent>_active_energy_import_estimated` |
| Timesavlesning | `sensor.<produsent>_active_power_import_total` |

For eksport bytter du `import` med `export`. ID-en til timesavlesningen inneholder `power` av historiske grunner, men sensoren måler energi.

Bytter du fra timesavlesningen til den løpende sensoren, viser ikke panelet lenger forbruket fra før byttet. Dataene ligger fortsatt i databasen.

Vil du se effekten i sanntid i panelet, redigerer du nettilkoblingen og velger `…_active_power_import` i feltet «Strøm importert fra nettet» og `…_active_power_export` i «Strøm eksportert til nettet».

## Eksempler på automasjoner

Lag en ny automasjon, velg «Rediger i YAML» i menyen (⋮), og lim inn ett av eksemplene under. Eksemplene bruker en Aidon 6525-måler: bytt ut entitets-ID-ene med dine egne, som du finner under Innstillinger → Enheter og tjenester → Entiteter.

**Varsel ved høy effekt.** Varsle når importeffekten har vært over 8 kW i fem minutter:

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.aidon_active_power_import
    above: 8000
    for: "00:05:00"
actions:
  - action: notify.persistent_notification
    data:
      message: "Effekten er {{ states('sensor.aidon_active_power_import') }} W"
```

**Forbruk så langt denne timen.** Nyttig når nettleien avhenger av timene med høyest forbruk, som i Norge.

1. Innstillinger → Enheter og tjenester → Hjelpere → «Opprett hjelper» → «Måler» (Utility Meter).
2. Navn: «Forbruk denne timen». Inngangssensor: den løpende importenergien (uten løpende sensorer: timesavlesningen). Syklus for tilbakestilling av måler: «Hver time».
3. Finn entitets-ID-en til hjelperen. Den får enhetsnavnet foran sitt eget, for eksempel `sensor.aidon_6525_forbruk_denne_timen`.
4. Varsle før du når en grense:

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.aidon_6525_forbruk_denne_timen
    above: 4.5  # like under et trinn i nettleien på 5 kWh
actions:
  - action: notify.persistent_notification
    data:
      message: "{{ states('sensor.aidon_6525_forbruk_denne_timen') }} kWh brukt denne timen"
```

Varselet kommer først når du allerede har brukt så mye denne timen, så sett grensen godt under trinnet. Vil du ha varselet på telefonen, bruker du `notify.mobile_app_<telefonen din>` i stedet.

## Alternativer

Velg «Konfigurer» på oppføringen. De fleste målere trenger ingen av disse.

| Alternativ | Hva det brukes til |
|---|---|
| Forhold for strømtransformator (skaleringsfaktor) | Bare for målere som er koblet via strømtransformator og sender verdiene uten at forholdet er regnet inn. Skriv inn forholdet på transformatoren, for eksempel 40 for 200/5 A |
| Intervall for løpende energi (sekunder) | Hvor ofte de løpende energisensorene oppdateres, 10–300 sekunder, standard 60 |
| Desimaler for energien på displayet (Kamstrup) | Bare for Kamstrup-målere med den norske eller den danske lista (DLMS push 1). Velg det displayet på måleren viser |

Endrer du skaleringsfaktoren eller desimalene senere, får energistatistikken et hopp. Det retter du under Innstillinger → Verktøy → Statistikk.

## Feilsøking

- **«Fikk ingen data fra måleren som kunne leses»**: sjekk at leseren sitter i porten, og at porten er åpnet. For MQTT: sjekk emnet, og at leseren sender rådata, ikke JSON.
- **«Det kom data, men de kunne ikke leses»**: for serieport som regel feil baudrate eller paritet; velg dem under «Avansert». For nettverk stiller du dem inn i nettverksenheten, for eksempel ser2net. For MQTT: sjekk at leseren sender rådata.
- **«Meldingene kunne ikke dekrypteres med disse nøklene»**: sjekk nøklene mot det nettselskapet sendte: GUEK er krypteringsnøkkelen, GAK autentiseringsnøkkelen. Har du bare fått krypteringsnøkkelen (GUEK), lar du autentiseringsnøkkelen stå tom.
- **«Meldingene ble dekryptert, men kunne ikke leses»**: krypteringsnøkkelen er trolig feil. Sjekk den, og skriv også inn autentiseringsnøkkelen hvis nettselskapet ga en: da blir meldingene kontrollert, og oppsettet sier fra hvis de ikke stemmer med nøklene.
- **«…lista i dem er ikke en integrasjonen kjenner»**: nøklene er riktige, men måleren sender en liste integrasjonen ikke leser ennå. [Opprett en issue](https://github.com/toreamun/amshan-homeassistant/issues/new) med målertype og land.
- **«Fant ikke serieporten», eller Home Assistant har ikke tilgang til den**: se [The USB adapter in Linux](https://github.com/toreamun/amshan-homeassistant/wiki/Readers-serial-port-and-network#the-usb-adapter-in-linux) (engelsk), også for Docker og virtuelle maskiner.
- **Energien er 10 ganger for høy, eller verdiene altfor lave**: se desimalene og forholdet for strømtransformator under Alternativer over.
- **Sensorene er utilgjengelige**: det har ikke kommet data på en stund. Integrasjonen kobler til igjen av seg selv. Kommer ikke sensorene tilbake, sjekk leseren, og se [feilsøkingssiden i wikien](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting#sensors-become-unavailable) (engelsk).

Alle meldingene i oppsettet, og hva du kan gjøre, står på [feilsøkingssiden](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting) i wikien (engelsk).

Når du [melder en feil](https://github.com/toreamun/amshan-homeassistant/issues), legg ved diagnostikken: menyen (⋮) til oppføringen → «Last ned diagnostikk». Den skjuler måler-ID-en.

En [feilsøkingslogg](https://github.com/toreamun/amshan-homeassistant/wiki/Troubleshooting#log-and-diagnostics) inneholder derimot måler-ID-en og strømforbruket ditt. Ikke legg den ut offentlig hvis du ikke vil dele de opplysningene.

## Kjente begrensninger

- **Bare lesing.** Integrasjonen kan ikke endre noe i måleren.
- **Ikke alle målere.** DLMS over HAN fra Iskraemeco, Landis+Gyr og Elgama, noen Kamstrup-lister og gamle nederlandske P1-målere (DSMR 2.2) kan ikke leses ennå. Noen OSS-brikker endrer dataene underveis, så de ikke kan leses ([issue 48](https://github.com/toreamun/amshan-homeassistant/issues/48)).
- **Danske Kamstrup-målere gjennom strømtransformator.** Den danske lista sier ikke målertypen, så strømmen fra slike målere vises ti ganger for høy.
- **Kryptering.** Krypterte data leses når de sendes som DLMS general-glo-ciphering med AES-GCM-128 (sikkerhetssuite 0 og 1), slik Kamstrup-målere i Danmark sender dem, og som krypterte P1-telegrammer fra Stoen-målere i Polen. Annen beskyttelse, for eksempel AES-GCM-256 eller komprimerte meldinger, kan ikke leses ennå: oppsettet sier fra om det.
- **Den løpende energien er et estimat** mellom timesavlesningene. I våre målinger på to norske målere havnet 0,2–1 % av energien i feil time.
- **Kaifa MA304H3E og MA304T3** sender alltid 0 for spenningen på fase L2 (MA304T3 også for strømmen), siden de er laget for IT-nett (230 V uten nulleder). Sensorene er deaktivert når måleren legges til. Har du dem fra en eldre versjon, får du ett spørsmål under Innstillinger → System → Reparasjoner.
- **AmsToMqttBridge og amsleser.no** sender ikke målermeldingene videre over MQTT fra fastvare 2.5.0. Eldre fastvare (2.3.0–2.4.11) med «HEX dump» kan virke, men er ikke testet.
- **Ett program per serieport.** To programmer som leser samme serieport, får hver sin del av dataene. Bruk ser2net for å dele den.
- **Sensorer for det måleren sender.** Sender ikke måleren en verdi, for eksempel effekt per fase, blir det ingen sensor for den.

## Fjerne en måler eller integrasjonen

1. Fjern sensorene til måleren fra energipanelet, og fra automasjoner og hjelpere som bruker dem.
2. Under Innstillinger → Enheter og tjenester → AMS HAN meter åpner du menyen (⋮) til oppføringen for måleren og velger «Slett».
3. For å fjerne integrasjonen sletter du alle oppføringene. Home Assistant tilbyr da å avinstallere den. Er den installert uten Marketplace, sletter du mappa `custom_components/amshan` og starter Home Assistant på nytt.

> **AMS HAN meter er ikke en del av Home Assistant-prosjektet.** Den er laget utenfor prosjektet, som verken står bak eller støtter den. Den leveres som den er, uten garanti.

## Liker du den?

En ⭐ på [GitHub](https://github.com/toreamun/amshan-homeassistant) gjør det lettere for andre å finne integrasjonen. Vil du støtte arbeidet, kan du [spandere en kaffe](https://www.buymeacoffee.com/toreamun).

## Mer

<details>
<summary>Hvordan den løpende energien regnes ut</summary>

De løpende sensorene viser siste timesavlesning pluss effekten som er målt siden. Når neste avlesning kommer, justeres verdien slik at den ligger mellom avlesningen og 10 Wh over den. Avlesningen kan selv være opptil 10 Wh under det måleren egentlig har talt, siden Aidon sender den i steg på 10 Wh. Hvis verdien ble satt lik avlesningen, ville hvert lille avvik blitt flyttet til neste time. I våre målinger på to norske målere havnet 0,2–1 % av energien i feil time når dataene kom jevnt. Så lenge Home Assistant kjører, går verdien aldri ned, bortsett fra når en senere avlesning har bekreftet at måleren er byttet eller nullstilt.

Attributtene `last_reading` og `last_reading_time` viser siste avlesning som er brukt. Etter installering er verdien ukjent til første timesavlesning kommer. Hvert 15. minutt, og når det stopper, lagrer Home Assistant det som trengs for å fortsette. Etter et strømbrudd kan verdien bli litt lavere enn den siste som ble vist, og energipanelet viser da negativt forbruk i én periode, som tas igjen etterpå.

</details>

<details>
<summary>Serieporter, også over nettverk</summary>

Bare ett program bør lese fra porten. Integrasjonen låser porten så lenge den er koblet til. Bruk et navn under `/dev/serial/by-id/` på Linux, siden det er det samme når adapteren kobles til på nytt. En port som skrives inn som `/dev/ttyUSB0`, lagres med `/dev/serial/by-id/`-navnet sitt når adapteren har et slikt.

Feltet for serieport godtar også en URL:

| Du skriver | Brukes til | Baudrate og paritet stilles inn i |
|---|---|---|
| `rfc2217://VERT:PORT` | En port som er delt med RFC 2217 (`accepter: telnet(rfc2217),tcp,PORT` i ser2net) | Home Assistant |
| `socket://VERT:PORT` eller `tcp://VERT:PORT` | Rå TCP (`accepter: tcp,PORT`), som «Nettverk (TCP)» | Nettverksenheten, for eksempel ser2net |

URL-typen må passe med oppsettet i ser2net: `rfc2217://` mot rå TCP gir «Kunne ikke koble til», og `socket://` eller `tcp://` mot RFC 2217 gir «Fikk ingen data fra måleren som kunne leses». `hwgrep://` og `spy://` støttes ikke; har du en oppføring fra en eldre versjon som bruker dem, velger du «Rekonfigurer» og oppgir enhetsnavnet.

Kan ikke porten eller verten åpnes når Home Assistant starter, prøver Home Assistant igjen, med opptil 10 minutter mellom forsøkene. Velg «Last inn på nytt» på oppføringen for å prøve med en gang. En USB-adapter som kobles til, blir funnet etter noen sekunder. Se [Remote M-Bus device](https://github.com/toreamun/amshan-homeassistant/wiki/Remote-M-Bus-device) (engelsk) for ser2net og ESPHome.

</details>

- [Wiki](https://github.com/toreamun/amshan-homeassistant/wiki) (engelsk): lesere, oppsett og feilsøking
- [Tested meters](https://github.com/toreamun/amshan-homeassistant/wiki/Tested-meters) (engelsk)
- [Utgivelser](https://github.com/toreamun/amshan-homeassistant/releases)
- Målerdataene dekodes av biblioteket [amshan](https://github.com/toreamun/amshan).
- Lisens: [MIT](https://github.com/toreamun/amshan-homeassistant/blob/master/LICENSE)
