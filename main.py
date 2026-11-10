import json
import os
from datetime import datetime, timedelta
import requests
from dotenv import load_dotenv
## Startad 20:40

load_dotenv()

# --- KONFIGURATION ---
HA_URL = os.getenv("HA_URL")
HA_TOKEN = os.getenv("HA_TOKEN")
CALENDAR_ID = os.getenv("CALENDAR_ID")
PRISOMRADE = "SE2"
ANTAL_LADD_KVARTAR = 8  # Totalt antal laddkvartar per dygn

HEADERS = {
    "Authorization": f"Bearer {HA_TOKEN}",
    "Content-Type": "application/json",
}


def hamta_priser_for_datum(datum):
    aar = datum.strftime("%Y")
    manad_dag = datum.strftime("%m-%d")
    # https://www.elprisetjustnu.se/api/v1/prices/2026/11-11_SE2.json
    url = f"https://elprisetjustnu.se/api/v1/prices/{aar}/{manad_dag}_{PRISOMRADE}.json"

    try:
        res = requests.get(url)
        if res.status_code == 200:
            return res.json()
    except Exception as e:
        print(f"Kunde inte hämta priser för {manad_dag}: {e}")
    return None


def optimera_och_skriv_till_ha():
    idag = datetime.now().date()
    i_morgon = idag + timedelta(days=1)

    # 1. Hämta all tillgänglig prisdata för att kunna räkna ut medel och laddtider
    pris_data = hamta_priser_for_datum(idag)
    morgondagens_data = hamta_priser_for_datum(i_morgon)

    if pris_data and morgondagens_data:
        pris_data.extend(morgondagens_data)
    elif not pris_data:
        print("Ingen prisdata tillgänglig alls.")
        return

    # 2. Hitta globala laddtider och medelpris baserat på ALL tillgänglig data
    sorterade_kvartar = sorted(pris_data, key=lambda x: x["SEK_per_kWh"])
    billigaste_kvartar = sorterade_kvartar[:ANTAL_LADD_KVARTAR]
    ladd_tider = [kvart["time_start"] for kvart in billigaste_kvartar]

    medel_pris = sum(kvart["SEK_per_kWh"] for kvart in pris_data) / len(
        pris_data
    )

    # 3. Definiera det SMALA planeringsfönstret (30 min framåt, 60 minuter långt = exakt 4 kvartar)
    nu = datetime.now()
    planering_start = nu + timedelta(minutes=30)
    planering_slut = planering_start + timedelta(minutes=60)

    print(
        f"Planerar exakt 4 kvartar mellan: {planering_start.strftime('%H:%M')} och {planering_slut.strftime('%H:%M')}"
    )

    # 4. Loopa och skicka ENDAST de 4 kvartar som matchar fönstret
    for kvart in pris_data:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        kvart_start_naive = kvart_start_dt.replace(tzinfo=None)

        # Kontrollera om denna specifika kvart faller inom nästa timme (med 30 min fördröjning)
        if planering_start <= kvart_start_naive < planering_slut:
            pris_just_nu = kvart["SEK_per_kWh"]
            kvart_slut_dt = kvart_start_dt + timedelta(minutes=15)

            # --- FERROAMP STRATEGI & VARMVATTEN ---
            if kvart["time_start"] in ladd_tider:
                # LADDNING
                beskrivning_json = {
                    "UseBatteryAbove": 12000,
                    "ChargeBatteryBelow": 12000,
                    "Hot water mode": "LUXURY",
                }
                summary = "⚡ FerroAmp: LADDA"
            elif pris_just_nu < medel_pris:
                # BILLIGT (Men inte laddning) -> Stoppa urladdning, kör på nätet
                beskrivning_json = {
                    "UseBatteryAbove": 12000,
                    "ChargeBatteryBelow": 0,
                    "Hot water mode": "NORMAL",
                }
                summary = "🛑 FerroAmp: UTJÄMNA (Nät)"
            else:
                # DYRT -> Kör huset på batteriet!
                beskrivning_json = {
                    "UseBatteryAbove": 0,
                    "ChargeBatteryBelow": 0,
                    "Hot water mode": "ECONOMY",
                }
                summary = "🔋 FerroAmp: DRIFT (Batteri)"

            # Skicka till HA
            ha_payload = {
                "entity_id": CALENDAR_ID,
                "summary": summary,
                "description": json.dumps(beskrivning_json, indent=2),
                "start_date_time": kvart_start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "end_date_time": kvart_slut_dt.strftime("%Y-%m-%d %H:%M:%S"),
            }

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
                print(f"Nätverksfel: {e}")


if __name__ == "__main__":
    optimera_och_skriv_till_ha()
