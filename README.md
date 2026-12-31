# Energikalender

Energikalendern kan köras som webbapp. Webbgränssnittet låter dig ändra
`MAX_ANTAL_LADD_KVARTAR`, `ANTAL_KVARTAR_I_KALENDER`, minsta SOC, mål-SOC vid
periodens slut, baslast, batteriverkningsgrad, rörlig nätavgift och slitagekostnad.
Kalenderplaneringen använder en MILP-optimerare för att minimera den beräknade
rörliga elkostnaden över hela planeringsperioden. Sidan **Kommande bokningar**
listar starttid, pris och kalenderhändelsens rubrik för de kommande 30 dagarna.
Sidan **Pris och SOC** visar tillgängliga elpriser och en beräknad SOC-prognos
med dubbla Y-axlar. Inställningarna sparas i `/data/settings.json` i containern.

Optimeraren använder aktuell SOC som startenergi, en konstant last baserad på
NIBE-dygnsmedel plus baslast, 12 kW som maximal totaleffekt och det angivna
mål-SOC:t som lägsta tillåtna SOC efter sista kvarten. Rundverkningsgraden
fördelas symmetriskt på laddning och urladdning. Nätavgift läggs på importerad
energi; slitagekostnaden appliceras på urladdad batterienergi. Fasta avgifter
ingår inte. Standardvärdet för rörlig nätavgift är 0,455 kr/kWh. Kalenderns
första händelse planeras vid nästa kvartgräns efter att genereringen startar.
Appen använder alltid tidszonen `Europe/Stockholm` för prisdata, planering och
kalenderhändelser, oberoende av TrueNAS-systemets tidszon.

Minsta SOC begränsas till 10–95 %, eftersom generatorns batterimodell använder
10 % som lägsta modellerade laddnivå. Generatorn planerar batteridrift bara när
den beräknade energin inte underskrider denna reserv. Med **Alla tillgängliga
kvartar** planeras alla pris-kvartar som pris-API:t returnerar för idag och
imorgon; om nästa dags priser ännu inte publicerats används bara dagens data.
## Driftsätt på TrueNAS SCALE

Bygg och starta appen från katalogen som innehåller projektet med Docker Compose
(eller skapa motsvarande Custom App med samma image, miljövariabler, port och
beständiga lagring):

1. Ange variablerna nedan i TrueNAS/Compose. `APP_API_TOKEN` ska vara en lång,
   slumpmässig nyckel som inte används någon annanstans.
2. Välj en ledig värdport i `APP_PORT` (standard `8000`) och exponera den mot
   containerns port `8000`.
3. Montera en beständig katalog/volym på `/data`.
4. Öppna `http://<TrueNAS-IP>:<APP_PORT>` och anslut med `APP_API_TOKEN`.

Med Docker Compose körs appen med `docker compose up -d --build` från
projektkatalogen efter att variablerna har konfigurerats. Begränsa åtkomsten
till betrodda nätverk; exponera inte appen direkt mot internet utan HTTPS och
ytterligare åtkomstskydd.

Obligatoriska miljövariabler:

| Variabel | Beskrivning |
| --- | --- |
| `APP_API_TOKEN` | Skyddar appens API, inklusive start av kalendergenerering |
| `HA_URL` | Home Assistant-adress, exempelvis `http://homeassistant.local:8123` |
| `HA_TOKEN` | Home Assistant långlivad åtkomsttoken |
| `CALENDAR_ID` | Kalenderns entity_id, exempelvis `calendar.energikalender` |

Valfria variabler: `APP_PORT` (standard `8000`) och `PRISOMRADE` (standard
`SE2`). För direkt körning av generatorn stöds även
`MAX_ANTAL_LADD_KVARTAR`, `ANTAL_KVARTAR_I_KALENDER`, `MIN_SOC`,
`SLUT_SOC`, `BASLAST_KW`, `BATTERI_VERKNINGSGRAD`,
`RORLIG_NATAVGIFT_KR_PER_KWH`, `BATTERISLITAGE_KR_PER_KWH` och `DRY_RUN`.

## Home Assistant-styrning

Appens API använder samma `APP_API_TOKEN` som webbgränssnittet. Lägg nyckeln i
Home Assistants `secrets.yaml`:

```yaml
energikalender_api_token: "byt-till-din-appnyckel"
```

Lägg sedan till detta under `rest_command:` i `configuration.yaml`:

```yaml
rest_command:
  energikalender_generera:
    url: "http://<TrueNAS-IP>:8000/api/generate"
    method: POST
    headers:
      X-API-Key: !secret energikalender_api_token
```

Anropa `rest_command.energikalender_generera` från ett skript eller en
automation. Byt porten i URL:en om `APP_PORT` inte är `8000`. Genereringen körs
i bakgrunden och förhindrar att flera körningar startas samtidigt. Status och
logg kan hämtas från `GET /api/status`, och aktuella parametrar från
`GET /api/config`; båda kräver samma `X-API-Key`-header.

## API

| Metod | Sökväg | Funktion |
| --- | --- | --- |
| `GET` | `/api/config` | Läs planeringsparametrar |
| `PUT` | `/api/config` | Spara planeringsparametrar |
| `POST` | `/api/generate` | Starta generering |
| `GET` | `/api/status` | Läs körstatus, fel och logg |
| `GET` | `/api/events` | Lista kalenderhändelser för kommande 30 dagar |
| `GET` | `/api/chart` | Hämta pris- och SOC-prognos för tillgängliga kvartar |

Alla API-anrop kräver headern `X-API-Key`. Kalendergenerering kräver fungerande
åtkomst till Home Assistant och dess sensorer.
