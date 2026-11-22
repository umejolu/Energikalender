import json
import os
import math
from datetime import datetime, timedelta
import requests
import websocket
from dotenv import load_dotenv

load_dotenv()

# --- KONFIGURATION ---
HA_URL = os.getenv("HA_URL")
HA_TOKEN = os.getenv("HA_TOKEN")
CALENDAR_ID = os.getenv("CALENDAR_ID")
PRISOMRADE = "SE2"
MAX_ANTAL_LADD_KVARTAR = 12
ANTAL_KVARTAR_I_KALENDER = 64  # Antal kommande kvartar som skrivs till kalendern
SOC_SENSOR_ID = "sensor.ferroamp_energy_hub_state_of_charge"
DYGNSMEDEL_NIBE_SENSOR_ID = "sensor.dygnsmedel_nibe"

ANVANDBAR_ENERGIRANG_KWH = 18.0
MIN_SOC = 10.0
MAX_SOC = 100.0
LADD_EFFEKT_KW = 12.0
LAG_EFFEKT_LADD_KW = 6.0
BASLAST_KW = 0.5
DRY_RUN = False  # Sätt till False för att skriva till HA Kalender

HEADERS = {
    "Authorization": f"Bearer {HA_TOKEN}",
    "Content-Type": "application/json",
}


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


def radera_skapade_kalenderhandelser(planering_start, planering_slut):
    """Raderar tidigare skripthändelser i planeringsfönstret."""
    kalender_url = f"{HA_URL}/api/calendars/{CALENDAR_ID}"
    try:
        res = requests.get(
            kalender_url,
            headers=HEADERS,
            params={
                "start": planering_start.isoformat(),
                "end": planering_slut.isoformat(),
            },
        )
        if res.status_code != 200:
            print(
                "❌ Kunde inte hämta befintliga kalenderhändelser "
                f"({res.status_code}): {res.text}"
            )
            return
        befintliga_handelser = res.json()
    except (requests.RequestException, ValueError) as e:
        print(f"Nätverksfel vid hämtning av kalenderhändelser: {e}")
        return

    skript_handelser = []
    for event in befintliga_handelser:
        if ar_handel_skapad_av_skriptet(event):
            uid = event.get("uid") or event.get("event_id")
            if uid:
                skript_handelser.append((event, uid))
            else:
                print(
                    f"⚠️ Kunde inte radera "
                    f"'{event.get('summary', 'Okänd händelse')}': "
                    "händelse-ID saknas"
                )

    if not skript_handelser:
        print("🗑 Raderade 0 tidigare skripthändelser.")
        return

    websocket_url = HA_URL.replace("https://", "wss://", 1).replace(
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
            print(f"❌ Oväntat svar från Home Assistant: {auth_required}")
            return

        ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        auth_result = json.loads(ws.recv())
        if not isinstance(auth_result, dict) or auth_result.get("type") != "auth_ok":
            print(f"❌ Home Assistant WebSocket-autentisering misslyckades: {auth_result}")
            return

        raderade = 0
        for request_id, (event, uid) in enumerate(skript_handelser, start=1):
            ws.send(
                json.dumps(
                    {
                        "id": request_id,
                        "type": "calendar/event/delete",
                        "entity_id": CALENDAR_ID,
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
                print(
                    f"❌ Kunde inte radera '{event.get('summary', 'Okänd händelse')}': "
                    f"{fel.get('message', result)}"
                )

        print(f"🗑 Raderade {raderade} tidigare skripthändelser.")
    except (websocket.WebSocketException, OSError, ValueError, TypeError) as e:
        print(f"❌ Fel vid kalenderborttagning via WebSocket: {e}")
    finally:
        if ws is not None:
            ws.close()


def hamta_priser_for_datum(datum):
    aar = datum.strftime("%Y")
    manad_dag = datum.strftime("%m-%d")
    url = f"https://elprisetjustnu.se/api/v1/prices/{aar}/{manad_dag}_{PRISOMRADE}.json"
    try:
        res = requests.get(url)
        if res.status_code == 200:
            return res.json()
    except Exception as e:
        print(f"Kunde inte hämta priser för {manad_dag}: {e}")
    return None


def hamta_batteri_soc():
    """Hämtar aktuellt SOC-värde från Home Assistant"""
    url = f"{HA_URL}/api/states/{SOC_SENSOR_ID}"
    try:
        res = requests.get(url, headers=HEADERS)
        if res.status_code == 200:
            data = res.json()
            # Tillståndet (state) returneras alltid som en sträng i HA, gör om till float
            soc = float(data["state"])
            print(f"🔋 Aktuell batteriladdning (SOC): {soc}%")
            return soc
        else:
            print(
                f"⚠️ Kunde inte hämta SOC. HA svarade med statuskod: {res.status_code}"
            )
    except Exception as e:
        print(f"⚠️ Nätverksfel vid hämtning av SOC: {e}")

    # Fallback: Om HA är nere eller sensorn krånglar, returnera 50% så vi inte kraschar skriptet
    return 50.0


def hamta_sensor_varde(sensor_id, namn, fallback=0.0):
    """Hämtar ett numeriskt sensorvärde från Home Assistant."""
    url = f"{HA_URL}/api/states/{sensor_id}"
    try:
        res = requests.get(url, headers=HEADERS)
        if res.status_code == 200:
            varde = float(res.json()["state"])
            print(f"📊 {namn}: {varde:.2f}")
            return varde
        print(f"⚠️ Kunde inte hämta {namn}. HA svarade med statuskod: {res.status_code}")
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        print(f"⚠️ Kunde inte läsa {namn}: {e}")

    print(f"⚠️ Använder fallback {fallback:.2f} för {namn}")
    return fallback


def soc_till_anvandbar_energi(soc):
    """Omvandlar SOC till användbar batterienergi i kWh."""
    begransad_soc = max(MIN_SOC, min(MAX_SOC, float(soc)))
    if begransad_soc <= 50.0:
        andel_till_50_procent = (begransad_soc - MIN_SOC) / 40.0
        return andel_till_50_procent * 9.0

    andel_over_50_procent = (begransad_soc - 50.0) / 50.0
    return 9.0 + andel_over_50_procent * 9.0


def anvandbar_energi_till_soc(energi_kwh):
    """Omvandlar användbar batterienergi i kWh till SOC i procent."""
    begransad_energi = max(0.0, min(ANVANDBAR_ENERGIRANG_KWH, float(energi_kwh)))
    if begransad_energi <= 9.0:
        return MIN_SOC + (begransad_energi / 9.0) * 40.0
    return 50.0 + ((begransad_energi - 9.0) / 9.0) * 50.0


def energibehov_och_laddkvartar(nuvarande_soc, dygnsmedel_nibe_kw):
    """Beräknar batteribehov och antal nödvändiga laddkvartar."""
    aktuell_energi = soc_till_anvandbar_energi(nuvarande_soc)
    behov_kwh = max(0.0, ANVANDBAR_ENERGIRANG_KWH - aktuell_energi)
    netto_laddeffekt_kw = (
        LADD_EFFEKT_KW - dygnsmedel_nibe_kw - BASLAST_KW
    )

    if behov_kwh <= 0 or netto_laddeffekt_kw <= 0:
        laddkvartar = 0
    else:
        energi_per_kvart_kwh = netto_laddeffekt_kw * 0.25
        laddkvartar = math.ceil(behov_kwh / energi_per_kvart_kwh)
        laddkvartar = min(laddkvartar, MAX_ANTAL_LADD_KVARTAR)

    return aktuell_energi, behov_kwh, netto_laddeffekt_kw, laddkvartar


def planera_lag_effekt_laddning(
    planerade_kvartar,
    ladd_tider,
    aktuell_energi_kwh,
    medel_pris,
    forbrukning_kw,
):
    """Lägg till billig laddning vid 6 kW före prognosterad SOC-brist."""
    netto_lag_laddeffekt_kw = LAG_EFFEKT_LADD_KW - forbrukning_kw
    lag_ladd_tider = set()
    for _ in range(len(planerade_kvartar) + 1):
        energi_kwh = aktuell_energi_kwh
        risk_index = None
        risk_tider = set()

        for index, kvart in enumerate(planerade_kvartar):
            tid = kvart["time_start"]
            if tid in ladd_tider:
                energi_kwh = min(
                    ANVANDBAR_ENERGIRANG_KWH,
                    energi_kwh + max(0.0, LADD_EFFEKT_KW - forbrukning_kw) * 0.25,
                )
            elif tid in lag_ladd_tider:
                energi_kwh = min(
                    ANVANDBAR_ENERGIRANG_KWH,
                    energi_kwh + netto_lag_laddeffekt_kw * 0.25,
                )
            else:
                energi_efter_kvart = energi_kwh - forbrukning_kw * 0.25
                if energi_efter_kvart < 0:
                    risk_tider.add(tid)
                    if risk_index is None:
                        risk_index = index
                energi_kwh = max(0.0, energi_efter_kvart)

        if risk_index is None:
            return lag_ladd_tider, risk_tider

        riskpris = planerade_kvartar[risk_index]["SEK_per_kWh"]
        kandidater = (
            [
                kvart
                for kvart in planerade_kvartar[:risk_index]
                if kvart["time_start"] not in ladd_tider
                and kvart["time_start"] not in lag_ladd_tider
                and kvart["SEK_per_kWh"] < riskpris
                and kvart["SEK_per_kWh"] < medel_pris
            ]
            if netto_lag_laddeffekt_kw > 0
            else []
        )
        if not kandidater:
            return lag_ladd_tider, risk_tider

        billigaste_kvart = min(kandidater, key=lambda kvart: kvart["SEK_per_kWh"])
        lag_ladd_tider.add(billigaste_kvart["time_start"])

    return lag_ladd_tider, risk_tider


def optimera_och_skriv_till_ha():
    idag = datetime.now().date()
    i_morgon = idag + timedelta(days=1)

    # 1. Hämta SOC från Home Assistant
    nuvarande_soc = hamta_batteri_soc()
    dygnsmedel_nibe_kw = hamta_sensor_varde(
        DYGNSMEDEL_NIBE_SENSOR_ID,
        "Dygnsmedel NIBE",
        fallback=0.0,
    )
    aktuell_energi, behov_kwh, netto_laddeffekt_kw, laddkvartar = (
        energibehov_och_laddkvartar(nuvarande_soc, dygnsmedel_nibe_kw)
    )
    print(
        f"🔋 Användbar energi: {aktuell_energi:.2f} kWh, "
        f"behov: {behov_kwh:.2f} kWh, "
        f"nettoladdning: {netto_laddeffekt_kw:.2f} kW"
    )

    # 2. Hämta all tillgänglig prisdata
    pris_data = hamta_priser_for_datum(idag)
    morgondagens_data = hamta_priser_for_datum(i_morgon)

    if pris_data and morgondagens_data:
        pris_data.extend(morgondagens_data)
    elif not pris_data:
        print("Ingen prisdata tillgänglig alls.")
        return

    # 3. Definiera planeringsfönstret
    # Startar 30 minuter framåt och omfattar valt antal kvartar.
    nu = datetime.now()
    planering_start = nu + timedelta(minutes=30)
    planering_slut = planering_start + timedelta(
        minutes=15 * ANTAL_KVARTAR_I_KALENDER
    )

    print(
        f"Planerar {ANTAL_KVARTAR_I_KALENDER} kvartar mellan: "
        f"{planering_start.strftime('%H:%M')} och "
        f"{planering_slut.strftime('%H:%M')}"
    )

    planerade_kvartar = []
    for kvart in pris_data:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        kvart_start_naive = kvart_start_dt.replace(tzinfo=None)
        if planering_start <= kvart_start_naive < planering_slut:
            planerade_kvartar.append(kvart)

    if not planerade_kvartar:
        print("Inga pris kvartar finns i planeringsfönstret.")
        return

    if not DRY_RUN:
        radera_skapade_kalenderhandelser(
            planering_start,
            planering_slut,
        )

    medel_pris = sum(
        kvart["SEK_per_kWh"] for kvart in planerade_kvartar
    ) / len(planerade_kvartar)

    # 4. Välj de billigaste laddkvartarna som krävs för det aktuella SOC-behovet
    ladd_tider = [
        kvart["time_start"]
        for kvart in sorted(
            planerade_kvartar,
            key=lambda x: x["SEK_per_kWh"],
        )[:laddkvartar]
    ]
    print(f"⚡ Valda laddkvartar: {len(ladd_tider)}")
    lag_ladd_tider, soc_for_lag_tider = planera_lag_effekt_laddning(
        planerade_kvartar,
        ladd_tider,
        aktuell_energi,
        medel_pris,
        dygnsmedel_nibe_kw + BASLAST_KW,
    )
    print(f"⚡ Valda låg-effektladdningar: {len(lag_ladd_tider)}")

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
                uppskattad_energi_kwh
            )
            summary = (
                f"⚡ LADDA {netto_laddeffekt_kw:.1f} kW"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )
            uppskattad_energi_kwh = min(
                ANVANDBAR_ENERGIRANG_KWH,
                uppskattad_energi_kwh + netto_laddeffekt_kw * 0.25,
            )

        elif kvart["time_start"] in lag_ladd_tider:
            netto_lag_laddeffekt_kw = (
                LAG_EFFEKT_LADD_KW - dygnsmedel_nibe_kw - BASLAST_KW
            )
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 6000,
                "ChargeBatteryBelow": 6000,
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh
            )
            summary = (
                f"⚡ LÅGEFFEKTSLADDA {netto_lag_laddeffekt_kw:.1f} kW"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )
            uppskattad_energi_kwh = min(
                ANVANDBAR_ENERGIRANG_KWH,
                uppskattad_energi_kwh + netto_lag_laddeffekt_kw * 0.25,
            )

        elif kvart["time_start"] in soc_for_lag_tider:
            uppskattad_energi_kwh = max(
                0.0,
                uppskattad_energi_kwh
                - (dygnsmedel_nibe_kw + BASLAST_KW) * 0.25,
            )
            print(
                f"⏭ Hoppar över batteridrift {kvart_start_dt.strftime('%H:%M')}: "
                "prognostiserad SOC skulle understiga 10%"
            )
            continue

        elif pris_just_nu < medel_pris:
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 3000,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "NORMAL",
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh
            )
            summary = (
                f"🛑 Kapa över 3 kW"
                f" - {pris_just_nu:.2f} ~{uppskattad_soc:.0f}%"
            )

        else:
            beskrivning_json = {
                "Source": "Energikalender",
                "UseBatteryAbove": 0,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "ECONOMY",
            }
            uppskattad_soc = anvandbar_energi_till_soc(
                uppskattad_energi_kwh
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

        # Skicka till HA Kalender
        ha_payload = {
            "entity_id": CALENDAR_ID,
            "summary": summary,
            "description": json.dumps(beskrivning_json, indent=2),
            "start_date_time": kvart_start_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "end_date_time": kvart_slut_dt.strftime("%Y-%m-%d %H:%M:%S"),
        }

        if DRY_RUN:
            print(
                f"[TEST] {kvart_start_dt.strftime('%Y-%m-%d %H:%M')}–"
                f"{kvart_slut_dt.strftime('%H:%M')} | {summary}"
            )
            # print(json.dumps(ha_payload, indent=2, ensure_ascii=False))
            continue

        api_url = f"{HA_URL}/api/services/calendar/create_event"
        try:
            res = requests.post(api_url, headers=HEADERS, json=ha_payload)
            if res.status_code == 200:
                print(
                    f"✔ Skapat event för {kvart_start_dt.strftime('%H:%M')} -> {summary}"
                )
            else:
                print(
                    f"❌ Misslyckades för {kvart_start_dt.strftime('%H:%M')}: {res.text}"
                )
        except Exception as e:
            print(f"Nätverksfel vid kalenderskrivning: {e}")


if __name__ == "__main__":
    optimera_och_skriv_till_ha()
