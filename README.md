# Growatt SPH batteristyring

En lille web-app til at styre en **Growatt SPH 6000TL3 BH-UP** (og formentlig andre SPH
TL3 BH-UP-modeller) over lokal Modbus:

- **start og stop ladning af batteriet fra elnettet**
- **bestem hvornår batteriet må aflade**
- faste tidsvinduer, automatik efter **spotpris** (Energi Data Service), **SOC-grænser**
- live status: SOC, solceller, husforbrug, net-import/eksport

Ingen cloud. Appen taler direkte med inverteren gennem RS485.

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
USB-RS485 ──► mbusd (container) ──► Modbus-TCP 127.0.0.1:5020
                                     ├── dit eksisterende læse-script
                                     └── growatt-control  ──► http://<pi>:8080
```

**Hvorfor mbusd?** Modbus RTU er *single-master*, og en seriel port kan kun ejes af én proces.
To programmer på `/dev/ttyUSB0` samtidig ødelægger hinandens beskeder. mbusd ejer porten og
lader flere programmer bruge den via Modbus-TCP, én forespørgsel ad gangen.

## Forudsætninger

Gør dette **før** appen må skrive:

1. **Slå "AI Schedule" / smart-planlægning FRA i ShinePhone.** Den overskriver registrene.
2. **Slet tidsperioder oprettet i ShinePhone-appen.** De kan ikke ses over Modbus, men virker
   alligevel og giver uforklarlige konflikter.
3. **Sæt "AC charge stop SOC" (register 1091) i ShinePhone** til fx 95–100 %. Det er inverterens
   egen sikring, hvis appen skulle gå ned midt i en ladning.
4. Docker og Docker Compose på din server/Pi (amd64, arm64 og arm/v7 understøttes).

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
Tjek at `speed` i `mbusd/mbusd.conf` er den samme baudrate, som dit nuværende script bruger
(Growatt-default er 9600).

### 2. Flyt dit eksisterende script over på mbusd

Stop dit script, så det slipper den serielle port. Ret det, så det taler Modbus-TCP i stedet for
seriel – med pymodbus er det typisk én linje:

```python
# før
client = ModbusSerialClient(port="/dev/ttyUSB0", baudrate=9600)
# efter
client = ModbusTcpClient("127.0.0.1", port=5020)
```

Slave-id og registeradresser er uændrede. (Bruger scriptet `minimalmodbus`, som kun kan seriel,
skal det skiftes til pymodbus.) Start så mbusd:

```bash
docker compose up -d mbusd
```

Start dit script igen og tjek, at det læser som før.

### 3. Registerscan (læser kun)

```bash
docker compose run --rm --no-deps growatt-control python tools/scan_registers.py --host mbusd
```

Scannet bekræfter, at registrene findes og har fornuftige værdier på **din** inverter, og advarer om:

- **Battery-First slot 1 dækker ikke hele døgnet.** Hold og Lad virker kun inden for det vindue.
  Brug knappen i appen eller sæt 00:00–23:59 på inverterens display.
- **Grid-First slot 1 er aktiv.** Overlappende vinduer får inverteren til at afvise skrivninger
  (Modbus exception 4).
- **SOC ser forkert ud.** Så vil automatikken ikke lade fra nettet.

Gem gerne et fuldt dump med `--json /data/scan.json`.

### 4. Soak-test: to programmer på samme bus

Med dit eget script kørende:

```bash
docker compose run --rm --no-deps growatt-control python tools/scan_registers.py --host mbusd --soak 10
```

Den læser i 10 minutter og tæller fejl. **0 fejl i begge programmer** betyder, at deling virker.
Får du fejl: se [Fejlfinding](#fejlfinding).

### 5. Start appen i dry run

```bash
docker compose up -d --build
```

Åbn `http://<din-pi>:8080`. Klik dig gennem Normal, Hold og Lad, og slå gerne automatikken til.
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

### 7. Spotpris-automatik

Slå automatikken til med **"Foreslå kun"** i et døgn. Loggen viser forslagene, og grafen viser
planen. Ser de fornuftige ud, så fjern fluebenet.

## Hvordan appen beslutter

Hvert minut (og straks efter et klik) vælges tilstanden efter denne prioritet:

1. **Manuelt valg** fra siden, evt. med varighed
2. **Spotpris-automatik** (hvis slået til og ikke "foreslå kun")
3. **Faste tidsvinduer** (første aktive vinder)
4. ellers **Normal**

Ovenpå kommer SOC-vagterne:

- **Ladegrænse:** aldrig netladning ved SOC ≥ grænsen – gælder også manuelt valg.
- **Reserve:** automatikken tillader aldrig afladning ved SOC ≤ reserven. Manuelt valg kan.
- **Ukendt SOC:** automatikken starter aldrig netladning, hvis SOC ikke kan læses.
- Begge grænser har **hysterese** (standard 5 %-point), så tilstanden ikke flimrer.

### Spotpris-strategien

Priserne hentes fra Energi Data Service (`DayAheadPrices`, gratis, ingen nøgle). De kommer i
kvarterer og midles pr. time. For hvert døgn:

- den **billigste sammenhængende blok** på N timer → **Lad fra net**
  (valgfrit kun hvis blokken er under en prisgrænse)
- **"Afladning tilladt resten af døgnet"** → alle andre timer **Normal**
- **"Kun i de dyreste timer"** → de M dyreste timer **Normal**, resten **Hold**,
  så batteriet gemmes til de timer, hvor strømmen er dyrest

Ladeblokken er sammenhængende med vilje. De billigste kvarterer ligger ofte spredt, og at
følge dem slavisk ville give mange skift og slide på inverterens flash.
Bemærk at spotprisen er **ekskl.** afgifter, nettarif og moms.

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
| "Kan ikke forbinde til Modbus-TCP" | `docker compose logs mbusd`. Er adapteren mappet rigtigt (`SERIAL_DEVICE`)? Har dit gamle script stadig porten åben? |
| CRC-fejl/timeouts i soak-testen | Hæv `wait` til 1000 og `pause` til 200 i `mbusd/mbusd.conf`. Hjælper det ikke, så sæt [modbus-proxy](https://github.com/tiagocoutinho/modbus-proxy) foran mbusd, og lad begge programmer bruge den. |
| SOC vises som "–" | Input 1014 giver ikke 0–100 på din firmware. Se scannet og ret `read_live()` i `app/inverter.py`. |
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
- [3cky/mbusd](https://github.com/3cky/mbusd)
- [Energi Data Service – DayAheadPrices](https://www.energidataservice.dk/guides/api-guides)
