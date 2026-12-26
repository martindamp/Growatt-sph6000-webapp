# Growatt SPH batteristyring

En lille web-app til at styre en **Growatt SPH 6000TL3 BH-UP** (og formentlig andre SPH
TL3 BH-UP-modeller) over lokal Modbus:

- **start og stop ladning af batteriet fra elnettet**
- **bestem hvornår batteriet må aflade**
- **automatisk plan efter sol og spotpris**: solstrøm bruges i huset og lades på batteriet,
  før der lades fra nettet, og solstrøm sælges kun når batteriet er fuldt
- faste tidsvinduer, **SOC-grænser** og vagt mod at overbelaste hovedsikringen
- live status: SOC, solceller, husforbrug, net-import/eksport
- **aflæsninger til MQTT med Home Assistant discovery** hvert 5. sekund, med samme topics og
  entiteter som [growatt-sph-rs485-to-mqtt](https://github.com/GavChap/growatt-sph-rs485-to-mqtt),
  som appen erstatter

Ingen cloud. Appen taler direkte med inverteren gennem en USB-RS485-adapter.

> **Starter i DRY RUN.** Intet skrives til inverteren, før du selv slår det til.
> Følg trinene under [Ibrugtagning](#ibrugtagning) i rækkefølge.

## Sådan virker det

Hele styringen sker med kun **to registre**, i en skriverækkefølge der er afprøvet på en
SPH 10000TL3 BH-UP ([crishoj/growatt-peak-shaver](https://github.com/crishoj/growatt-peak-shaver)):

| Tilstand | 1102 (Battery-First slot 1) | 1092 (AC charge) | Betyder |
|---|---|---|---|
| **Normal** | 0 | 0 | Batteriet må aflade til huset |
| **Hold** | 1 | 0 | Afladning blokeret – batteriet gemmes |
| **Lad fra net** | 1 | 1 | Batteriet lades fra elnettet |

AC charge slås altid **fra før** vinduet ændres, og vinduet slås altid **til før** AC charge.
Register 1044 (priority mode) skrives aldrig, fordi en skrivning dertil også slår slot-enable om.

```
USB-RS485 ──► growatt-control ──► http://<server>:8080   (styring og plan)
                     └──────────► Home Assistants MQTT-broker (MQTT_HOST)
                                  inverter/growattmqtt/<navn>
```

Modbus RTU er *single-master*, og en seriel port kan kun ejes af én proces. Derfor laver appen
begge ting på samme forbindelse: styringen og aflæsningen til MQTT skiftes til at bruge bussen,
én forespørgsel ad gangen. Intet andet program må have `/dev/ttyUSB0` åben.

### MQTT og Home Assistant

Appen læser inverteren hvert 2. sekund (`LIVE_SECONDS`), og "Lige nu" på siden viser de tal.
En aflæsning tager cirka et halvt sekund ved 9600 baud, så bussen har god plads til styringen.

Appen publicerer direkte til Home Assistants egen broker. Sæt `MQTT_HOST`, `MQTT_PORT`,
`MQTT_USERNAME` og `MQTT_PASSWORD` i `.env` (filen committes aldrig). Hvert 5. sekund
(`TELEMETRY_SECONDS`) publiceres hver værdi fra input-registrene 0–99 og 1000–1099 på
`inverter/growattmqtt/<navn>`. Ved hver forbindelse til brokeren sendes Home
Assistant discovery (retained) under `homeassistant/sensor/growatt_<navn>/config`.

| Navn | Register | Betyder | Navn | Register | Betyder |
|---|---|---|---|---|---|
| `Ppv` | 1–2 | PV i alt (W) | `SOC` | 1014 | Batteri % |
| `Ppv1` | 5–6 | PV streng 1 (W) | `Pdischarge` | 1009–1010 | Batteri afladning (W) |
| `Ppv2` | 9–10 | PV streng 2 (W) | `Pcharge` | 1011–1012 | Batteri opladning (W) |
| `Pac` | 35–36 | Inverter (W) | `Pactouser` | 1021–1022 | Net-import (W) |
| `Fac` | 37 | Netfrekvens (Hz) | `Pactogrid` | 1029–1030 | Net-eksport (W) |
| `Vac` | 38 | Netspænding (V) | `Plocalload` | 1037–1038 | Husforbrug (W) |
| `EPVTotal` | 91–92 | PV i alt (kWh) | `EImportTotal` | 1046–1047 | Import i alt (kWh) |
| | | | `EExportTotal` | 1050–1051 | Eksport i alt (kWh) |
| | | | `EDischargeTotal` | 1054–1055 | Afladet i alt (kWh) |
| | | | `EChargeTotal` | 1058–1059 | Opladet i alt (kWh) |
| | | | `EtoLocalload` | 1062–1063 | Husforbrug i alt (kWh) |

Elpriserne sendes også til Home Assistant (retained på `inverter/growattmqtt/elpris`):

- `sensor.elpris`: hele prisen for en købt kWh i denne time i kr inkl. moms, samme tal som planen
  bruger. Attributterne `raw_today` og `raw_tomorrow` har alle timepriser, og `tomorrow_valid`
  bliver sand, når morgendagens priser er kommet (ca. kl. 13). Kan vælges som
  "entitet med aktuel pris" i energi-dashboardet.
- `sensor.elpris_spot`: den rene spotpris uden moms, tariffer og afgift.

Navne, `unique_id` (`growatt_<navn>`) og enheder på inverterens værdier er de samme som i det gamle projekt, så Home
Assistant beholder sine entiteter og statistik. Registerkortet står i `app/telemetry.py`.
Status for MQTT ses i `/api/status` under `telemetry`. Sæt `MQTT_HOST=` (tom) i `.env` for at
slå det fra. InfluxDB/Grafana fra det gamle projekt er ikke taget med.

## Forudsætninger

Gør dette **før** appen må skrive:

1. **Slå "AI Schedule" / smart-planlægning FRA i ShinePhone.** Den overskriver registrene.
2. **Slet tidsperioder oprettet i ShinePhone-appen.** De kan ikke ses over Modbus, men virker
   alligevel og giver uforklarlige konflikter.
3. **Sæt "AC charge stop SOC" (register 1091) i ShinePhone** til fx 95–100 %. Det er inverterens
   egen sikring, hvis appen skulle gå ned midt i en ladning.
4. Docker og Docker Compose på din server, fx en gammel laptop med Ubuntu (amd64, arm64 og arm/v7 understøttes).

## Ibrugtagning

### 1. Hent og konfigurér

```bash
git clone https://github.com/martindamp/growatt-sph6000-webapp.git
```

```bash
cd growatt-sph6000-webapp && cp .env.example .env
```

Udfyld `.env`: mindst `APP_PASSWORD` og `PRICE_AREA`. Find din adapter med:

```bash
ls -l /dev/serial/by-id/
```

og sæt `SERIAL_DEVICE` til den sti (et `by-id`-navn skifter ikke ved genstart, det gør `ttyUSB0`).
Baudraten er 9600 (Growatt-default, som det gamle script brugte); ellers sæt `SERIAL_BAUDRATE`.

### 2. Stop growatt-sph-rs485-to-mqtt

Appen overtager USB-porten, så det gamle projekt skal stoppes. I dets mappe:

```bash
docker compose down
```

Mappen og dens data bliver liggende, så du kan starte det igen med `docker compose up -d`, hvis
du vil tilbage. Home Assistant får nu data direkte på sin egen broker (`MQTT_HOST`). Var HA's
MQTT-integration sat op mod det gamle projekts mosquitto, skal den pege på HA's egen broker.

### 3. Registerscan (læser kun)

```bash
docker compose run --rm --no-deps growatt-control python tools/scan_registers.py --serial /dev/ttyUSB0
```

Scannet bekræfter, at registrene findes og har fornuftige værdier på **din** inverter, og advarer om:

- **Battery-First slot 1 dækker ikke hele døgnet.** Hold og Lad virker kun inden for det vindue.
  Brug knappen i appen eller sæt 00:00–23:59 på inverterens display.
- **Grid-First slot 1 er aktiv.** Overlappende vinduer får inverteren til at afvise skrivninger
  (Modbus exception 4).
- **SOC ser forkert ud.** Så vil automatikken ikke lade fra nettet.

Gem gerne et fuldt dump med `--json /data/scan.json`. Får du "Permission denied" på porten,
passer `SERIAL_GID` i `.env` ikke: se `stat -c %g /dev/ttyUSB0` på serveren.

### 4. Soak-test (valgfri)

```bash
docker compose run --rm --no-deps growatt-control python tools/scan_registers.py --serial /dev/ttyUSB0 --soak 10
```

Den læser i 10 minutter og tæller fejl. 0 fejl betyder, at kabel og baudrate er i orden.

### 5. Start appen i dry run

```bash
docker compose up -d --build
```

Åbn `http://<din-server>:8080`. Klik dig gennem Normal, Hold og Lad, og slå gerne automatikken til.
Under **Seneste handlinger** står præcis hvilke registre, der *ville* være skrevet (gule linjer).

### 6. Slå skrivning til

Sæt `DRY_RUN=false` i `.env`, og genstart:

```bash
docker compose up -d
```

1. Vælg **Hold** (sikrest – ingen net-import). Tjek at inverterens display/ShinePhone viser
   Battery First.
2. Vælg **Lad fra net** i 5 minutter. Tjek at net-import stiger og SOC går op.
3. Tilbage til **Normal**.

### 7. Sol- og prisplan

Under **Indstillinger → Solceller og solprognose**: indtast husets bredde- og længdegrad
(højreklik på huset i Google Maps). Tjek panelfladerne, hældning er sat til 35° som gæt.
Positionen gemmes kun i `config.json` på din egen maskine, aldrig i repoet.

Under **Batteri og hus**: tjek at lade-effekten (standard 4 kW) passer til det, du ser ved
første netladning, og at hovedsikrings-grænsen passer til din sikring
(3×20 A ≈ 13,8 kW, 3×25 A ≈ 17 kW).

Slå automatikken til med **"Foreslå kun"** i et døgn. Loggen viser forslagene, og grafen viser
planen. Ser de fornuftige ud, så fjern fluebenet.

## Hvordan appen beslutter

Hvert minut (og straks efter et klik) vælges tilstanden efter denne prioritet:

1. **Manuelt valg** fra siden, evt. med varighed
2. **Sol- og prisplanen** (hvis slået til og ikke "foreslå kun")
3. **Faste tidsvinduer** (første aktive vinder)
4. ellers **Normal**

Ovenpå kommer vagterne:

- **Hovedsikring:** ingen netladning, hvis husets forbrug + batteriets ladeeffekt ville gå over
  grænsen (fx når bilen lader om natten). Pause i 30 min ad gangen. Gælder også manuelt valg.
- **Ladegrænse:** aldrig netladning ved SOC ≥ grænsen – gælder også manuelt valg.
- **Reserve:** automatikken tillader aldrig afladning ved SOC ≤ reserven. Manuelt valg kan.
- **Ukendt SOC:** automatikken starter aldrig netladning, hvis SOC ikke kan læses.
- Begge grænser har **hysterese** (standard 5 %-point), så tilstanden ikke flimrer.

### Sol- og prisplanen

Hver time (og når der kommer nye priser, ny prognose eller nye indstillinger) lægges en plan
for de næste 36 timer. For hver time kender planen:

- **pris**: hvad en købt kWh faktisk koster i den time:
  `(spot + elhandlerens tillæg + nettarif + Energinets tariffer + elafgift) × 1,25`.
  Spotprisen kommer fra Energi Data Service (`DayAheadPrices`), tarifferne og elafgiften fra
  `DatahubPricelist`, begge offentlige uden login. Du vælger blot dit netselskab under
  **Indstillinger → Elpris**; nettariffen er tidsdelt (dyrest kl. 17–21), og det trækker
  batteriets afladning hen i spidslasten. Elhandlerens tillæg står kun i din elaftale, så det
  taster du selv, i øre/kWh inkl. moms præcis som på aftalen. Elhandlerens månedlige
  abonnement er det samme uanset hvornår du bruger strømmen, så det påvirker ikke planen. Er der intet netselskab valgt, bruges et fast tillæg.

  **Mest præcist – dine egne tariffer fra DataHub:** opret en token på
  [eloverblik.dk](https://eloverblik.dk) (*Datadeling → Opret token*; det er ikke dit
  MitID-login) og indsæt den under **Indstillinger → Elpris → Dine egne priser fra DataHub**,
  eller sæt `ELOVERBLIK_TOKEN` i `.env`. Så henter appen hver 6. time de tariffer og afgifter,
  der faktisk er knyttet til dine målepunkter (også børnemålere som elvarme-måleren), og
  bruger dem før netselskabets offentlige prisliste. Tokenen gemmes kun i appens datamappe
  (`/data/eloverblik.token`, kun læsbar for appen), sendes kun til eloverblik.dk og vises
  aldrig på siden. Den udløber efter højst et år; så viser siden en fejl, og du opretter en ny. Timer uden
  offentliggjort spotpris gættes ud fra samme time dagen før, og der lades aldrig fra nettet
  i en gættet time.
- **sol**: prognose fra [Open-Meteo](https://open-meteo.com) for hver panelflade (gratis, ingen
  nøgle), ganget med en sikkerhedsfaktor (standard 70 %), så en gråere dag end lovet ikke
  efterlader batteriet tomt til aftenen. Uden prognose bruges de seneste dages målte sol.
- **forbrug**: medianen af dit målte forbrug i samme time de seneste 14 dage (efter ca. 3 dage).
  Medianen gør, at en enkelt aften med gæster ikke flytter planen. Indtil da et jævnt gæt.

Planen simulerer batteriet time for time, præcis som inverteren prioriterer i de tre tilstande,
og vælger efter disse regler:

1. **En time med solskud er altid Normal**: solen går til huset, så batteriet, og kun resten
   sælges. Der lades aldrig fra nettet i en time med solskud, heller ikke ved negativ pris.
2. **Solstrøm, der skal sælges, er 0 kr værd i planen.** Derfor kan det aldrig betale sig at
   lade fra nettet før en solrig dag, hvor solen selv kan fylde batteriet; strømmen fra nettet
   ville bare skubbe gratis solstrøm ud på nettet.
3. **Batteriets strøm bruges i de dyreste timer først.** Resten af tiden står det på **Hold**,
   så fx billige nattetimer, hvor bilen lader, ikke tømmer batteriet.
4. **Netladning tilføjes time for time, billigste først**, kun hvis hver time gør planen mindst
   *min. besparelse* kr billigere, efter batteriets tab (ca. 10 % frem og tilbage).
5. Enkeltstående skift, der næsten intet sparer, fjernes, så inverteren skrives til sjældnere.

Om vinteren, med varmepumpe og lidt sol, bliver det mest prisarbitrage: lad i de billigste
nattetimer til morgenspidsen, og nogle dage igen midt på dagen til aftenspidsen. Om sommeren
lades batteriet næsten kun af solen.

Grafen viser pris, sol, forbrug og planlagt batteriniveau. Hold musen over en time for at se
hvorfor planen valgte som den gjorde.

## Sikkerhed

- **DRY RUN som standard.**
- **Write-budget** (standard 12 skrivninger pr. døgn) beskytter inverterens flash.
  Undtagelse: at **slå netladning fra** er altid tilladt, så budgettet aldrig kan efterlade
  batteriet ladende fra nettet.
- Hver skrivning **læses tilbage** efter 2 sekunder. Ruller værdien tilbage (typisk cloud-override),
  logges det, og automatikken venter 10 minutter, før den prøver igen.
- Siden kræver **adgangskode**. Sessions-cookien er signeret og HttpOnly.
- Modbus-porten 5020 er kun åben **på maskinen selv**. Modbus har ingen adgangskontrol, så åbn
  den ikke for netværket.
- Appen er bygget til hjemmenettet. Skal den kunne nås udefra, så sæt en reverse proxy med HTTPS
  foran (fx Cloudflare Tunnel eller Tailscale), og eksponér aldrig port 8080 direkte.

## Registerkort

Holding-registre (FC03/FC06/FC16):

| Reg | Betydning | Appen |
|---|---|---|
| 1044 | Priority: 0 Load First, 1 Battery First, 2 Grid First | læser |
| 1070 / 1071 | Discharge power % / stop-SOC | læser |
| 1080–1088 | Grid-First slot 1–3 (start, slut, enable) | læser, advarer ved overlap |
| 1090 / 1091 | AC charge power % / stop-SOC | læser |
| **1092** | **AC charge enable** | **skriver** |
| 1100 / 1101 | Battery-First slot 1 start / slut | skriver kun ved "sæt vindue"-knappen |
| **1102** | **Battery-First slot 1 enable** | **skriver** |

Tidspunkter kodes som `time × 256 + minut` (06:30 = 1566, 23:59 = 5947).

Input-registre (FC04) til live-status, 32-bit værdier i 0,1 W:
`1–2` PV, `1009–1010` batteri afladning, `1011–1012` opladning, `1013` batterispænding (0,1 V),
`1014` SOC %, `1021–1022` net-import, `1029–1030` net-eksport, `1037–1038` husforbrug.
Live-registrene er ikke bekræftet på en 6000TL3 BH-UP. Registerscannet viser dem.

## Fejlfinding

| Symptom | Årsag og løsning |
|---|---|
| "værdien rullede tilbage" | Cloud overskriver. Slå AI Schedule fra i ShinePhone. Sker det især 00–01, er det dongle-synkronisering. |
| Modbus exception 4 ved skrivning | Overlappende tidsvinduer. Deaktivér Grid-First slot 1, eller giv vinduerne forskellige tider. |
| Hold/Lad virker kun om dagen | Battery-First slot 1 dækker ikke 00:00–23:59. Brug knappen på siden eller inverterens display. |
| "Kan ikke forbinde til seriel port" | Er adapteren mappet rigtigt (`SERIAL_DEVICE`)? Kører growatt-sph-rs485-to-mqtt stadig og holder porten? `docker compose logs growatt-control`. |
| "Permission denied" på `/dev/ttyUSB0` | `SERIAL_GID` i `.env` skal være portens gruppe-id: `stat -c %g /dev/ttyUSB0`. |
| Timeouts/CRC-fejl i soak-testen | Tjek A/B-lederne og afslutningen på RS485-kablet, og at baudraten er 9600. |
| Intet i Home Assistant | Se `telemetry` i `/api/status` (`mqtt_connected`, `errors`). Er `MQTT_HOST`, brugernavn og adgangskode rigtige i `.env`? "Not authorized" eller "Bad user name or password" i fejlen betyder forkert login. |
| Andet program skal også bruge bussen | Brug mbusd: `docker compose --profile mbusd up -d`, sæt `MODBUS_HOST=mbusd` i `.env` og fjern `devices:` under growatt-control. Så taler begge Modbus-TCP på 127.0.0.1:5020. |
| SOC vises som "–" | Input 1014 giver ikke 0–100 på din firmware. Se scannet og ret `read_live()` i `app/inverter.py`. |
| "Eloverblik afviste token" | Tokenen er udløbet eller slettet. Opret en ny på eloverblik.dk og indsæt den under Indstillinger → Elpris. Indtil da bruges netselskabets offentlige prisliste. |
| "Kunne ikke hente tariffer" | Energi Data Service svarede ikke. Planen bruger det faste tillæg og prøver igen om 15 min. Tarifferne hentes ellers hver 6. time. |
| Ingen solprognose | Er positionen indtastet? Open-Meteo tillader 10.000 kald/døgn pr. IP; appen henter én gang i timen pr. panelflade. Uden prognose bruges dine målte soltimer. |
| Planen lader ikke, selvom natten er billig | Prisforskellen dækker ikke batteriets tab + *min. besparelse*, eller solen fylder batteriet i morgen. Se grundene i grafens tooltip. |
| "write-budget er brugt" | Hæv grænsen under Indstillinger, eller find ud af hvorfor der skiftes så ofte (loggen). |

## Udvikling

Uden hardware, mod en indbygget simulator:

```bash
pip install -r requirements.txt pytest
```

```bash
python -m pytest
```

```bash
APP_PASSWORD=dev-dev-dev MODBUS_HOST=sim DATA_DIR=./data uvicorn --factory app.main:create_app --reload --port 8080
```

## Kilder

- [crishoj/growatt-peak-shaver](https://github.com/crishoj/growatt-peak-shaver) – den afprøvede skrivesekvens
- [0xAHA Growatt Modbus: Battery & Scheduling](https://0xaha.github.io/Growatt_ModbusTCP/controls/battery-scheduling/)
- [8none1 SPH registers](https://github.com/8none1/growatt_sph_nodered/blob/main/registers.md)
- [GavChap/growatt-sph-rs485-to-mqtt](https://github.com/GavChap/growatt-sph-rs485-to-mqtt) – registerkort og MQTT-topics
- [3cky/mbusd](https://github.com/3cky/mbusd) – valgfri deling af bussen
- [Energi Data Service – DayAheadPrices](https://www.energidataservice.dk/guides/api-guides)
- [Energi Data Service – DatahubPricelist](https://www.energidataservice.dk/tso-electricity/DatahubPricelist) – nettariffer, Energinets tariffer og elafgift
- [Eloverblik Customer API](https://api.eloverblik.dk/customerapi/index.html) – `getchargelinkswithcharges`
- [Open-Meteo Forecast API](https://open-meteo.com/en/docs) – `global_tilted_irradiance` pr. panelflade
