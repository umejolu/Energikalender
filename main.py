import json
import os
from datetime import datetime, timedelta
import requests
from dotenv import load_dotenv

load_dotenv()

# --- KONFIGURATION ---
HA_URL = os.getenv("HA_URL")
HA_TOKEN = os.getenv("HA_TOKEN")
CALENDAR_ID = os.getenv("CALENDAR_ID")

PRISOMRADE = "SE2"

ANTAL_LADD_KVARTAR = 8       # Antal billigaste kvartar per dygn
ANTAL_KVARTAR_I_KALENDER = 16 # Antal kommande kvartar som skrivs till kalendern

SOC_SENSOR_ID = "sensor.ferroamp_energy_hub_state_of_charge"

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


def optimera_och_skriv_till_ha():
    idag = datetime.now().date()
    i_morgon = idag + timedelta(days=1)

    # 1. Hämta SOC från Home Assistant
    nuvarande_soc = hamta_batteri_soc()

    # 2. Hämta all tillgänglig prisdata
    pris_data = hamta_priser_for_datum(idag)
    morgondagens_data = hamta_priser_for_datum(i_morgon)

    if pris_data and morgondagens_data:
        pris_data.extend(morgondagens_data)
    elif not pris_data:
        print("Ingen prisdata tillgänglig alls.")
        return

    # 3. Hitta globala laddtider och medelpris
    sorterade_kvartar = sorted(pris_data, key=lambda x: x["SEK_per_kWh"])
    billigaste_kvartar = sorterade_kvartar[:ANTAL_LADD_KVARTAR]
    ladd_tider = [kvart["time_start"] for kvart in billigaste_kvartar]

    medel_pris = sum(kvart["SEK_per_kWh"] for kvart in pris_data) / len(
        pris_data
    )

    # 4. Definiera planeringsfönstret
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

    # 5. Loopa och skicka endast kvartar som matchar planeringsfönstret
    for kvart in pris_data:
        kvart_start_dt = datetime.fromisoformat(kvart["time_start"])
        kvart_start_naive = kvart_start_dt.replace(tzinfo=None)

        if planering_start <= kvart_start_naive < planering_slut:
            pris_just_nu = kvart["SEK_per_kWh"]
            kvart_slut_dt = kvart_start_dt + timedelta(minutes=15)

            # --- FERROAMP STRATEGI & SOC-KONTROLL ---
            # Om det är en billig kvart, men batteriet redan är fullt (t.ex. >= 98%)
            if kvart["time_start"] in ladd_tider and nuvarande_soc >= 98.0:
                # Ändra till "UTJÄMNA" istället för att försöka pressa in mer ström
                beskrivning_json = {
                    "UseBatteryAbove": 12000,
                    "ChargeBatteryBelow": 0,
                    "Hot water mode": "LUXURY",  # Varmvattnet kan fortfarande få lyxvärme!
                }
                summary = "🛑 FerroAmp: FULLT (Kör på nät)"

            # Standard laddning om priset är rätt och batteriet inte är fullt
            elif kvart["time_start"] in ladd_tider:
                beskrivning_json = {
                    "UseBatteryAbove": 12000,
                    "ChargeBatteryBelow": 12000,
                    "Hot water mode": "LUXURY",
                }
                summary = "⚡ FerroAmp: LADDA"

            # Billig kvart men inte topp-8 -> Kör huset på nätet och spara batteriet
            elif pris_just_nu < medel_pris:
                beskrivning_json = {
                    "UseBatteryAbove": 12000,
                    "ChargeBatteryBelow": 0,
                    "Hot water mode": "NORMAL",
                }
                summary = "🛑 FerroAmp: UTJÄMNA (Nät)"

            # Dyr kvart -> Kör huset på batteriet!
            else:
                beskrivning_json = {
                    "UseBatteryAbove": 0,
                    "ChargeBatteryBelow": 0,
                    "Hot water mode": "ECONOMY",
                }
                summary = "🔋 FerroAmp: DRIFT (Batteri)"

            # Skicka till HA Kalender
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
                print(f"Nätverksfel vid kalenderskrivning: {e}")


if __name__ == "__main__":
    optimera_och_skriv_till_ha()


