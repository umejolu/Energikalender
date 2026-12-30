import json
import os
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import requests
import websocket
from dotenv import load_dotenv

load_dotenv()

PRISOMRADE = os.getenv("PRISOMRADE", "SE2")
SOC_SENSOR_ID = "sensor.ferroamp_energy_hub_state_of_charge"
DYGNSMEDEL_NIBE_SENSOR_ID = "sensor.dygnsmedel_nibe"

ANVANDBAR_ENERGIRANG_KWH = 18.0
MIN_SOC = 10.0
MAX_SOC = 100.0
LADD_EFFEKT_KW = 12.0
BASLAST_KW = 0.5

@dataclass(frozen=True)
class GeneratorConfig:
    ha_url: str
    ha_token: str
    calendar_id: str
    max_antal_ladd_kvartar: int = 40
    antal_kvartar_i_kalender: int = 108
    min_soc: float = MIN_SOC
    alla_tillgangliga_kvartar: bool = False
    dry_run: bool = False

    @property
    def headers(self):
        return {
            "Authorization": f"Bearer {self.ha_token}",
            "Content-Type": "application/json",
        }


def config_fran_miljo():
    """Skapar konfiguration från miljövariabler för direkt körning."""
    ha_url = os.getenv("HA_URL")
    ha_token = os.getenv("HA_TOKEN")
    calendar_id = os.getenv("CALENDAR_ID")
    saknade = [
        namn
        for namn, varde in (
            ("HA_URL", ha_url),
            ("HA_TOKEN", ha_token),
            ("CALENDAR_ID", calendar_id),
        )
        if not varde
    ]
    if saknade:
        raise RuntimeError(f"Saknar obligatoriska miljövariabler: {', '.join(saknade)}")
    return GeneratorConfig(
        ha_url=ha_url.rstrip("/"),
        ha_token=ha_token,
        calendar_id=calendar_id,
        max_antal_ladd_kvartar=int(os.getenv("MAX_ANTAL_LADD_KVARTAR", "40")),
        antal_kvartar_i_kalender=int(os.getenv("ANTAL_KVARTAR_I_KALENDER", "108")),
        min_soc=float(os.getenv("MIN_SOC", str(MIN_SOC))),
        dry_run=os.getenv("DRY_RUN", "false").lower() == "true",
    )


def ar_handel_skapad_av_skriptet(event):
    """Kontrollerar om en kalenderhändelse har skapats av detta skript."""
    summary = event.get("summary", "")
    if summary.startswith(("⚡ LADDA ", "🛑 Kapa ", "🔋 DRIFT ")):
        return True

    description = event.get("description")
    if not isinstance(description, str):
        return False
    try:
        beskrivning = json.loads(description)
    except (json.JSONDecodeError, TypeError):
        return False
    return (
        isinstance(beskrivning, dict)
        and beskrivning.get("Source") == "Energikalender"
    )


def radera_skapade_kalenderhandelser(config, planering_start, planering_slut):
    """Raderar tidigare skripthändelser i planeringsfönstret."""
    kalender_url = f"{config.ha_url}/api/calendars/{config.calendar_id}"
    try:
        res = requests.get(
            kalender_url,
            headers=config.headers,
            params={
                "start": planering_start.isoformat(),
                "end": planering_slut.isoformat(),
            },
            timeout=20,
        )
        if res.status_code != 200:
            raise RuntimeError(
                "Kunde inte hämta befintliga kalenderhändelser "
                f"({res.status_code}): {res.text}"
            )
        befintliga_handelser = res.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f"Nätverksfel vid hämtning av kalenderhändelser: {e}") from e

    skript_handelser = []
    for event in befintliga_handelser:
        if ar_handel_skapad_av_skriptet(event):
            uid = event.get("uid") or event.get("event_id")
            if uid:
                skript_handelser.append((event, uid))
            else:
                raise RuntimeError(
                    f"Kunde inte säkert ersätta '{event.get('summary', 'Okänd händelse')}': "
                    "händelse-ID saknas."
                )

    if not skript_handelser:
        print("🗑 Raderade 0 tidigare skripthändelser.")
        return

    websocket_url = config.ha_url.replace("https://", "wss://", 1).replace(
        "http://", "ws://", 1
    )
    websocket_url = f"{websocket_url.rstrip('/')}/api/websocket"
    ws = None
    try:
        ws = websocket.create_connection(websocket_url, timeout=10)
        auth_required = json.loads(ws.recv())
        if (
            not isinstance(auth_required, dict)
            or auth_required.get("type") != "auth_required"
        ):
            raise RuntimeError(f"Oväntat svar från Home Assistant: {auth_required}")

        ws.send(json.dumps({"type": "auth", "access_token": config.ha_token}))
        auth_result = json.loads(ws.recv())
        if not isinstance(auth_result, dict) or auth_result.get("type") != "auth_ok":
            raise RuntimeError(
                f"Home Assistant WebSocket-autentisering misslyckades: {auth_result}"
            )

        raderade = 0
        for request_id, (event, uid) in enumerate(skript_handelser, start=1):
            ws.send(
                json.dumps(
                    {
                        "id": request_id,
                        "type": "calendar/event/delete",
                        "entity_id": config.calendar_id,
                        "uid": uid,
                    }
                )
            )
            while True:
                result = json.loads(ws.recv())
                if isinstance(result, dict) and result.get("id") == request_id:
                    break

            if result.get("type") == "result" and result.get("success") is True:
                raderade += 1
                print(f"🗑 Raderat tidigare händelse: {event.get('summary', '')}")
            else:
                fel = result.get("error", {})
                raise RuntimeError(
                    f"Kunde inte radera '{event.get('summary', 'Okänd händelse')}': "
                    f"{fel.get('message', result)}"
                )

        print(f"🗑 Raderade {raderade} tidigare skripthändelser.")
    except (websocket.WebSocketException, OSError, ValueError, TypeError) as e:
        raise RuntimeError(f"Fel vid kalenderborttagning via WebSocket: {e}") from e
    finally:
        if ws is not None:
            ws.close()


def hamta_priser_for_datum(datum):
    aar = datum.strftime("%Y")
    manad_dag = datum.strftime("%m-%d")
    url = f"https://elprisetjustnu.se/api/v1/prices/{aar}/{manad_dag}_{PRISOMRADE}.json"
    try:
        res = requests.get(url, timeout=20)
        if res.status_code == 200:
            return res.json()
        if res.status_code != 404:
            res.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"Kunde inte hämta priser för {manad_dag}: {e}") from e
    return None


def hamta_batteri_soc(config):
    """Hämtar aktuellt SOC-värde från Home Assistant"""
    url = f"{config.ha_url}/api/states/{SOC_SENSOR_ID}"
    try:
        res = requests.get(url, headers=config.headers, timeout=20)
        if res.status_code == 200:
            data = res.json()
            # Tillståndet (state) returneras alltid som en sträng i HA, gör om till float
            soc = float(data["state"])
            print(f"🔋 Aktuell batteriladdning (SOC): {soc}%")
            return soc
        res.raise_for_status()
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"Kunde inte hämta batteriets SOC från Home Assistant: {e}") from e


def hamta_sensor_varde(config, sensor_id, namn):
    """Hämtar ett numeriskt sensorvärde från Home Assistant."""
    url = f"{config.ha_url}/api/states/{sensor_id}"
    try:
        res = requests.get(url, headers=config.headers, timeout=20)
        if res.status_code == 200:
            varde = float(res.json()["state"])
            print(f"📊 {namn}: {varde:.2f}")
            return varde
        res.raise_for_status()
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"Kunde inte läsa {namn} från Home Assistant: {e}") from e


def _soc_till_total_energi(soc):
    begransad_soc = max(MIN_SOC, min(MAX_SOC, float(soc)))
    if begransad_soc <= 50.0:
        andel_till_50_procent = (begransad_soc - MIN_SOC) / 40.0
        return andel_till_50_procent * 9.0

    andel_over_50_procent = (begransad_soc - 50.0) / 50.0
    return 9.0 + andel_over_50_procent * 9.0


def _total_energi_till_soc(energi_kwh):
    begransad_energi = max(0.0, min(ANVANDBAR_ENERGIRANG_KWH, float(energi_kwh)))
    if begransad_energi <= 9.0:
        return MIN_SOC + (begransad_energi / 9.0) * 40.0
    return 50.0 + ((begransad_energi - 9.0) / 9.0) * 50.0


def soc_till_anvandbar_energi(soc, min_soc=MIN_SOC):
    """Beräknar energi ovanför vald SOC-reserv."""
    soc = max(min_soc, min(MAX_SOC, float(soc)))
    return max(0.0, _soc_till_total_energi(soc) - _soc_till_total_energi(min_soc))


def anvandbar_energi_till_soc(energi_kwh, min_soc=MIN_SOC):
    """Omvandlar användbar energi ovanför SOC-reserven till SOC."""
    energi_vid_min_soc = _soc_till_total_energi(min_soc)
    return _total_energi_till_soc(energi_kwh + energi_vid_min_soc)


def energibehov_och_laddkvartar(
    nuvarande_soc, dygnsmedel_nibe_kw, max_antal_ladd_kvartar, min_soc=MIN_SOC
):
    """Beräknar batteribehov och antal nödvändiga laddkvartar."""
    aktuell_energi = soc_till_anvandbar_energi(nuvarande_soc, min_soc)
    max_anvandbar_energi = (
        ANVANDBAR_ENERGIRANG_KWH - _soc_till_total_energi(min_soc)
    )
    behov_kwh = max(0.0, max_anvandbar_energi - aktuell_energi)
    netto_laddeffekt_kw = (
        LADD_EFFEKT_KW - dygnsmedel_nibe_kw - BASLAST_KW
    )

    if behov_kwh <= 0 or netto_laddeffekt_kw <= 0:
        laddkvartar = 0
    else:
        energi_per_kvart_kwh = netto_laddeffekt_kw * 0.25
        laddkvartar = math.ceil(behov_kwh / energi_per_kvart_kwh)
        laddkvartar = min(laddkvartar, max_antal_ladd_kvartar)

    return aktuell_energi, behov_kwh, netto_laddeffekt_kw, laddkvartar


def valj_batterikvartar(
    planerade_kvartar,
    ladd_tider,
    aktuell_energi_kwh,
    netto_laddeffekt_kw,
    forbrukning_kw,
    max_anvandbar_energi,
):
    """Välj dyraste kvartarna som batteriet klarar med planerade laddningar."""
    ladd_tider = set(ladd_tider)
    batterikvartar = set()
    sorterade_priser = sorted(
        planerade_kvartar,
        key=lambda kvart: kvart["SEK_per_kWh"],
        reverse=True,
    )
    for kandidat in sorterade_priser:
        kandidat_tid = kandidat["time_start"]
        if kandidat_tid in ladd_tider:
            continue

        provade_batterikvartar = batterikvartar | {kandidat_tid}
        energi_kwh = aktuell_energi_kwh
        genomforbar = True
        for kvart in planerade_kvartar:
            tid = kvart["time_start"]
            if tid in ladd_tider:
                energi_kwh = min(
                    max_anvandbar_energi,
                    energi_kwh + max(0.0, netto_laddeffekt_kw) * 0.25,
                )
            elif tid in provade_batterikvartar:
                energi_kwh -= max(0.0, forbrukning_kw) * 0.25
                if energi_kwh < -1e-9:
                    genomforbar = False
                    break

        if genomforbar:
            batterikvartar.add(kandidat_tid)

    return batterikvartar


def optimera_och_skriv_till_ha(config=None):
    config = config or config_fran_miljo()
    idag = datetime.now().date()
    i_morgon = idag + timedelta(days=1)

    # 1. Hämta SOC från Home Assistant
    nuvarande_soc = hamta_batteri_soc(config)
    dygnsmedel_nibe_kw = hamta_sensor_varde(
        config,
        DYGNSMEDEL_NIBE_SENSOR_ID,
        "Dygnsmedel NIBE",
    )
    aktuell_energi, behov_kwh, netto_laddeffekt_kw, laddkvartar = (
        energibehov_och_laddkvartar(
            nuvarande_soc,
            dygnsmedel_nibe_kw,
            config.max_antal_ladd_kvartar,
            config.min_soc,
        )
    )
    max_anvandbar_energi = (
        ANVANDBAR_ENERGIRANG_KWH - _soc_till_total_energi(config.min_soc)
    )
    print(
        f"🔋 Användbar energi: {aktuell_energi:.2f} kWh, "
        f"behov: {behov_kwh:.2f} kWh, "
        f"nettoladdning: {netto_laddeffekt_kw:.2f} kW"
    )

    # 2. Hämta all tillgänglig prisdata
    pris_data = (hamta_priser_for_datum(idag) or []) + (
        hamta_priser_for_datum(i_morgon) or []
    )
    if not pris_data:
        raise RuntimeError("Ingen prisdata tillgänglig för idag eller imorgon.")

    # 3. Definiera planeringsfönstret
    # Startar 30 minuter framåt och omfattar valt antal kvartar.
    nu = datetime.now()
    planering_start = nu + timedelta(minutes=30)
    planering_slut = (
        None
        if config.alla_tillgangliga_kvartar
        else planering_start
        + timedelta(minutes=15 * config.antal_kvartar_i_kalender)
    )

    if planering_slut:
        print(
            f"Planerar {config.antal_kvartar_i_kalender} kvartar mellan: "
            f"{planering_start.strftime('%H:%M')} och "
            f"{planering_slut.strftime('%H:%M')}"
        )
    else:
        print("Planerar alla tillgängliga pris-kvartar.")

    planerade_kvartar = []
    for kvart in pris_data:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        kvart_start_naive = kvart_start_dt.replace(tzinfo=None)
        if planering_start <= kvart_start_naive and (
            planering_slut is None or kvart_start_naive < planering_slut
        ):
            planerade_kvartar.append(kvart)
    planerade_kvartar.sort(key=lambda kvart: kvart["time_start"])

    if not planerade_kvartar:
        raise RuntimeError("Inga pris-kvartar finns i planeringsfönstret.")
    if (
        not config.alla_tillgangliga_kvartar
        and len(planerade_kvartar) < config.antal_kvartar_i_kalender
    ):
        raise RuntimeError(
            f"Prisdata täcker bara {len(planerade_kvartar)} av "
            f"{config.antal_kvartar_i_kalender} planerade kvartar. "
            "Inga kalenderhändelser har ändrats."
        )
    if planering_slut is None:
        planering_slut = (
            datetime.fromisoformat(planerade_kvartar[-1]["time_start"])
            .replace(tzinfo=None)
            + timedelta(minutes=15)
        )
        print(
            f"Planerar {len(planerade_kvartar)} kvartar fram till "
            f"{planering_slut.strftime('%Y-%m-%d %H:%M')}."
        )

    if not config.dry_run:
        radera_skapade_kalenderhandelser(
            config,
            planering_start,
            planering_slut,
        )

    # 4. Välj de billigaste laddkvartarna som krävs för det aktuella SOC-behovet
    ladd_tider = [
        kvart["time_start"]
        for kvart in sorted(
            planerade_kvartar,
            key=lambda x: x["SEK_per_kWh"],
        )[:laddkvartar]
    ]
    print(f"⚡ Valda laddkvartar: {len(ladd_tider)}")
    batteri_tider = valj_batterikvartar(
        planerade_kvartar,
        ladd_tider,
        aktuell_energi,
        netto_laddeffekt_kw,
        dygnsmedel_nibe_kw + BASLAST_KW,
        max_anvandbar_energi,
    )
    print(f"🔋 Valda batterikvartar: {len(batteri_tider)}")

    # 5. Loopa och skicka endast kvartar som matchar planeringsfönstret
    uppskattad_energi_kwh = aktuell_energi
    for kvart in planerade_kvartar:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        pris_just_nu = kvart["SEK_per_kWh"]
        kvart_slut_dt = kvart_start_dt + timedelta(minutes=15)

        # --- FERROAMP STRATEGI & SOC-KONTROLL ---
        if kvart["time_start"] in ladd_tider:
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 12000,
                "ChargeBatteryBelow": 12000,
                "Hot water mode": "LUXURY",
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh, config.min_soc
            )
            summary = (
                f"⚡ LADDA {netto_laddeffekt_kw:.1f} kW"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )
            uppskattad_energi_kwh = min(
                max_anvandbar_energi,
                uppskattad_energi_kwh + netto_laddeffekt_kw * 0.25,
            )

        elif kvart["time_start"] in batteri_tider:
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 0,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "ECONOMY",
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh, config.min_soc
            )
            summary = (
                f"🔋 DRIFT (Batteri)"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )
            uppskattad_energi_kwh = max(
                0.0,
                uppskattad_energi_kwh
                - (dygnsmedel_nibe_kw + BASLAST_KW) * 0.25,
            )

        else:
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 12000,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "ECONOMY",
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh, config.min_soc
            )
            summary = (
                f"⏸️ SPARA BATTERI"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )

        # Skicka till HA Kalender
        ha_payload = {
            "entity_id": config.calendar_id,
            "summary": summary,
            "description": json.dumps(beskrivning_json, indent=2),
            "start_date_time": kvart_start_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "end_date_time": kvart_slut_dt.strftime("%Y-%m-%d %H:%M:%S"),
        }

        if config.dry_run:
            print(
                f"[TEST] {kvart_start_dt.strftime('%Y-%m-%d %H:%M')}–"
                f"{kvart_slut_dt.strftime('%H:%M')} | {summary}"
            )
            # print(json.dumps(ha_payload, indent=2, ensure_ascii=False))
            continue

        api_url = f"{config.ha_url}/api/services/calendar/create_event"
        try:
            res = requests.post(
                api_url,
                headers=config.headers,
                json=ha_payload,
                timeout=20,
            )
            if res.status_code == 200:
                print(
                    f"✔ Skapat event för {kvart_start_dt.strftime('%H:%M')} -> {summary}"
                )
            else:
                raise RuntimeError(
                    f"Misslyckades att skapa kalenderhändelse "
                    f"{kvart_start_dt.strftime('%H:%M')} "
                    f"({res.status_code}): {res.text}"
                )
        except requests.RequestException as e:
            raise RuntimeError(f"Nätverksfel vid kalenderskrivning: {e}") from e


if __name__ == "__main__":
    optimera_och_skriv_till_ha(config_fran_miljo())
