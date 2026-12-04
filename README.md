# Growatt SPH batteristyring

En lille web-app til at styre en **Growatt SPH 6000TL3 BH-UP** (og formentlig andre SPH
TL3 BH-UP-modeller) over lokal Modbus:

- **start og stop ladning af batteriet fra elnettet**
- **bestem hvornår batteriet må aflade**
- **automatisk plan efter sol og spotpris**: solstrøm bruges i huset og lades på batteriet,
  før der lades fra nettet, og solstrøm sælges kun når batteriet er fuldt
- faste tidsvinduer, **SOC-grænser** og vagt mod at overbelaste hovedsikringen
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
                                     └── growatt-control  ──► http://<server>:8080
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
| "Kan ikke forbinde til Modbus-TCP" | `docker compose logs mbusd`. Er adapteren mappet rigtigt (`SERIAL_DEVICE`)? Har dit gamle script stadig porten åben? |
| CRC-fejl/timeouts i soak-testen | Hæv `wait` til 1000 og `pause` til 200 i `mbusd/mbusd.conf`. Hjælper det ikke, så sæt [modbus-proxy](https://github.com/tiagocoutinho/modbus-proxy) foran mbusd, og lad begge programmer bruge den. |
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
- [3cky/mbusd](https://github.com/3cky/mbusd)
- [Energi Data Service – DayAheadPrices](https://www.energidataservice.dk/guides/api-guides)
- [Energi Data Service – DatahubPricelist](https://www.energidataservice.dk/tso-electricity/DatahubPricelist) – nettariffer, Energinets tariffer og elafgift
- [Eloverblik Customer API](https://api.eloverblik.dk/customerapi/index.html) – `getchargelinkswithcharges`
- [Open-Meteo Forecast API](https://open-meteo.com/en/docs) – `global_tilted_irradiance` pr. panelflade
