import json
import os
import math
from datetime import datetime, timedelta
import requests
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
BASLAST_KW = 0.5
DRY_RUN = False

HEADERS = {
    "Authorization": f"Bearer {HA_TOKEN}",
    "Content-Type": "application/json",
}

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

    # 5. Loopa och skicka endast kvartar som matchar planeringsfönstret
    uppskattad_energi_kwh = aktuell_energi
    for kvart in planerade_kvartar:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        pris_just_nu = kvart["SEK_per_kWh"]
        kvart_slut_dt = kvart_start_dt + timedelta(minutes=15)

        # --- FERROAMP STRATEGI & SOC-KONTROLL ---
        if kvart["time_start"] in ladd_tider:
            beskrivning_json = {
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

        elif pris_just_nu < medel_pris:
            beskrivning_json = {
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
            print(json.dumps(ha_payload, indent=2, ensure_ascii=False))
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
