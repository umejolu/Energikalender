import json
import os
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import numpy as np
import requests
import websocket
from dotenv import load_dotenv
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix
from zoneinfo import ZoneInfo

load_dotenv()

STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")
PRISOMRADE = os.getenv("PRISOMRADE", "SE2")
SOC_SENSOR_ID = "sensor.ferroamp_energy_hub_state_of_charge"
DYGNSMEDEL_NIBE_SENSOR_ID = "sensor.dygnsmedel_nibe"

ANVANDBAR_ENERGIRANG_KWH = 18.0
MIN_SOC = 10.0
MAX_SOC = 100.0
LADD_EFFEKT_KW = 12.0
BASLAST_KW = 0.5
SLUT_SOC = 15.0
BATTERI_VERKNINGSGRAD = 0.90
RORLIG_NATAVGIFT_KR_PER_KWH = 0.455
BATTERISLITAGE_KR_PER_KWH = 0.0


def _normalisera_stockholmstid(tid):
    if tid.tzinfo is None:
        return tid.replace(tzinfo=STOCKHOLM_TZ)
    return tid.astimezone(STOCKHOLM_TZ)


def _kvartstart(kvart):
    return _normalisera_stockholmstid(datetime.fromisoformat(kvart["time_start"]))


def _nasta_kvartsstart(tid):
    utc_tid = _normalisera_stockholmstid(tid).astimezone(timezone.utc)
    foregaende_grans = utc_tid.replace(
        minute=utc_tid.minute - utc_tid.minute % 15,
        second=0,
        microsecond=0,
    )
    return (foregaende_grans + timedelta(minutes=15)).astimezone(STOCKHOLM_TZ)


def _lagg_till_minuter(tid, minuter):
    return (
        tid.astimezone(timezone.utc) + timedelta(minutes=minuter)
    ).astimezone(STOCKHOLM_TZ)


def _lagg_till_kvart(tid):
    return _lagg_till_minuter(tid, 15)


@dataclass(frozen=True)
class GeneratorConfig:
    ha_url: str
    ha_token: str
    calendar_id: str
    max_antal_ladd_kvartar: int = 40
    antal_kvartar_i_kalender: int = 108
    min_soc: float = MIN_SOC
    baslast_kw: float = BASLAST_KW
    slut_soc: float = SLUT_SOC
    batteri_verkningsgrad: float = BATTERI_VERKNINGSGRAD
    rorlig_natavgift_kr_per_kwh: float = RORLIG_NATAVGIFT_KR_PER_KWH
    batterislitage_kr_per_kwh: float = BATTERISLITAGE_KR_PER_KWH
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
    if not ha_url or not ha_token or not calendar_id:
        saknade = [
            namn
            for namn, varde in (
                ("HA_URL", ha_url),
                ("HA_TOKEN", ha_token),
                ("CALENDAR_ID", calendar_id),
            )
            if not varde
        ]
        raise RuntimeError(f"Saknar obligatoriska miljövariabler: {', '.join(saknade)}")
    return GeneratorConfig(
        ha_url=ha_url.rstrip("/"),
        ha_token=ha_token,
        calendar_id=calendar_id,
        max_antal_ladd_kvartar=int(os.getenv("MAX_ANTAL_LADD_KVARTAR", "40")),
        antal_kvartar_i_kalender=int(os.getenv("ANTAL_KVARTAR_I_KALENDER", "108")),
        min_soc=float(os.getenv("MIN_SOC", str(MIN_SOC))),
        baslast_kw=float(os.getenv("BASLAST_KW", str(BASLAST_KW))),
        slut_soc=float(os.getenv("SLUT_SOC", str(SLUT_SOC))),
        batteri_verkningsgrad=float(
            os.getenv("BATTERI_VERKNINGSGRAD", str(BATTERI_VERKNINGSGRAD))
        ),
        rorlig_natavgift_kr_per_kwh=float(
            os.getenv(
                "RORLIG_NATAVGIFT_KR_PER_KWH",
                str(RORLIG_NATAVGIFT_KR_PER_KWH),
            )
        ),
        batterislitage_kr_per_kwh=float(
            os.getenv(
                "BATTERISLITAGE_KR_PER_KWH",
                str(BATTERISLITAGE_KR_PER_KWH),
            )
        ),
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


def hamta_tillganglig_prisdata(datum=None):
    datum = datum or datetime.now(STOCKHOLM_TZ).date()
    imorgon = datum + timedelta(days=1)
    pris_data = (hamta_priser_for_datum(datum) or []) + (
        hamta_priser_for_datum(imorgon) or []
    )
    if not pris_data:
        raise RuntimeError("Ingen prisdata tillgänglig för idag eller imorgon.")
    return pris_data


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
    nuvarande_soc,
    dygnsmedel_nibe_kw,
    max_antal_ladd_kvartar,
    min_soc=MIN_SOC,
    baslast_kw=BASLAST_KW,
):
    """Beräknar batteribehov och antal nödvändiga laddkvartar."""
    aktuell_energi = soc_till_anvandbar_energi(nuvarande_soc, min_soc)
    max_anvandbar_energi = (
        ANVANDBAR_ENERGIRANG_KWH - _soc_till_total_energi(min_soc)
    )
    behov_kwh = max(0.0, max_anvandbar_energi - aktuell_energi)
    netto_laddeffekt_kw = LADD_EFFEKT_KW - dygnsmedel_nibe_kw - baslast_kw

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


def format_svenskt_decimal(varde, decimaler=2):
    return f"{varde:.{decimaler}f}".replace(".", ",")


def _optimera_kvartarna_milp(
    planerade_kvartar,
    config,
    aktuell_energi_kwh,
    max_anvandbar_energi,
    normal_last_kw,
    netto_laddeffekt_kw,
):
    antal = len(planerade_kvartar)
    charge_start = 0
    discharge_start = antal
    energy_start = 2 * antal
    charge_mode_start = 3 * antal + 1
    discharge_mode_start = 4 * antal + 1
    variable_count = 5 * antal + 1

    charge_cap_kwh = min(max(0.0, netto_laddeffekt_kw), LADD_EFFEKT_KW) * 0.25
    discharge_cap_kwh = min(max(0.0, normal_last_kw), LADD_EFFEKT_KW) * 0.25
    charge_efficiency = math.sqrt(config.batteri_verkningsgrad)
    discharge_efficiency = math.sqrt(config.batteri_verkningsgrad)
    initial_energy = max(0.0, min(max_anvandbar_energi, aktuell_energi_kwh))
    terminal_energy = soc_till_anvandbar_energi(
        max(config.min_soc, config.slut_soc),
        config.min_soc,
    )

    objective = [0.0] * variable_count
    lower_bounds = [0.0] * variable_count
    upper_bounds = [math.inf] * variable_count
    integrality = [0] * variable_count

    for index, quarter in enumerate(planerade_kvartar):
        total_price = (
            float(quarter["SEK_per_kWh"])
            + config.rorlig_natavgift_kr_per_kwh
        )
        objective[charge_start + index] = total_price
        objective[discharge_start + index] = (
            config.batterislitage_kr_per_kwh - total_price
        )
        upper_bounds[charge_start + index] = charge_cap_kwh
        upper_bounds[discharge_start + index] = discharge_cap_kwh
        upper_bounds[charge_mode_start + index] = 1.0
        upper_bounds[discharge_mode_start + index] = 1.0
        integrality[charge_mode_start + index] = 1
        integrality[discharge_mode_start + index] = 1

    for index in range(antal + 1):
        upper_bounds[energy_start + index] = max_anvandbar_energi
    lower_bounds[energy_start] = initial_energy
    upper_bounds[energy_start] = initial_energy
    lower_bounds[energy_start + antal] = min(
        terminal_energy,
        max_anvandbar_energi,
    )

    row_indices = []
    column_indices = []
    coefficients = []
    constraint_lower = []
    constraint_upper = []

    def add_constraint(terms, lower=-math.inf, upper=math.inf):
        row = len(constraint_lower)
        for column, coefficient in terms:
            row_indices.append(row)
            column_indices.append(column)
            coefficients.append(coefficient)
        constraint_lower.append(lower)
        constraint_upper.append(upper)

    for index in range(antal):
        charge_index = charge_start + index
        discharge_index = discharge_start + index
        energy_index = energy_start + index
        charge_mode_index = charge_mode_start + index
        discharge_mode_index = discharge_mode_start + index

        add_constraint(
            [
                (energy_index + 1, 1.0),
                (energy_index, -1.0),
                (charge_index, -charge_efficiency),
                (discharge_index, 1.0 / discharge_efficiency),
            ],
            lower=0.0,
            upper=0.0,
        )
        add_constraint(
            [(charge_index, 1.0), (charge_mode_index, -charge_cap_kwh)],
            upper=0.0,
        )
        add_constraint(
            [
                (discharge_index, 1.0),
                (discharge_mode_index, -discharge_cap_kwh),
            ],
            upper=0.0,
        )
        add_constraint(
            [(charge_mode_index, 1.0), (discharge_mode_index, 1.0)],
            upper=1.0,
        )

    add_constraint(
        [
            (charge_mode_start + index, 1.0)
            for index in range(antal)
        ],
        upper=max(0, config.max_antal_ladd_kvartar),
    )
    matrix = coo_matrix(
        (coefficients, (row_indices, column_indices)),
        shape=(len(constraint_lower), variable_count),
    ).tocsc()
    # SciPy accepts array-like bounds here; its bundled signatures narrow them to scalars.
    result = milp(
        objective,
        integrality=integrality,
        bounds=Bounds(
            np.asarray(lower_bounds),  # pyright: ignore[reportArgumentType]
            np.asarray(upper_bounds),  # pyright: ignore[reportArgumentType]
        ),
        constraints=LinearConstraint(
            matrix,
            np.asarray(constraint_lower),  # pyright: ignore[reportArgumentType]
            np.asarray(constraint_upper),  # pyright: ignore[reportArgumentType]
        ),
        options={"mip_rel_gap": 0.0},
    )
    if not result.success or result.x is None:
        raise RuntimeError(f"Kostnadsoptimeringen misslyckades: {result.message}")

    charge = result.x[charge_start:discharge_start]
    discharge = result.x[discharge_start:energy_start]
    energy = result.x[energy_start : energy_start + antal + 1]
    return charge, discharge, energy


def berakna_prognos(
    config,
    pris_data,
    nu=None,
    planering_start=None,
    aktuell_soc=None,
    dygnsmedel_nibe_kw=None,
    logga=True,
):
    """Beräknar kalenderåtgärder och SOC-prognos utan att skriva till HA."""
    nu = _normalisera_stockholmstid(nu or datetime.now(STOCKHOLM_TZ))
    if aktuell_soc is None:
        aktuell_soc = hamta_batteri_soc(config)
    if dygnsmedel_nibe_kw is None:
        dygnsmedel_nibe_kw = hamta_sensor_varde(
            config,
            DYGNSMEDEL_NIBE_SENSOR_ID,
            "Dygnsmedel NIBE",
        )

    aktuell_energi, behov_kwh, netto_laddeffekt_kw, _ = (
        energibehov_och_laddkvartar(
            aktuell_soc,
            dygnsmedel_nibe_kw,
            config.max_antal_ladd_kvartar,
            config.min_soc,
            config.baslast_kw,
        )
    )
    max_anvandbar_energi = (
        ANVANDBAR_ENERGIRANG_KWH - _soc_till_total_energi(config.min_soc)
    )
    start = (
        _nasta_kvartsstart(nu)
        if planering_start is None
        else _normalisera_stockholmstid(planering_start)
    )
    slut = (
        None
        if config.alla_tillgangliga_kvartar
        else _lagg_till_minuter(
            start,
            15 * config.antal_kvartar_i_kalender,
        )
    )
    start_utc = start.astimezone(timezone.utc)
    slut_utc = slut.astimezone(timezone.utc) if slut is not None else None

    planerade_kvartar = []
    for kvart in pris_data:
        kvart_start_utc = _kvartstart(kvart).astimezone(timezone.utc)
        if start_utc <= kvart_start_utc and (
            slut_utc is None or kvart_start_utc < slut_utc
        ):
            planerade_kvartar.append(kvart)
    planerade_kvartar.sort(
        key=lambda kvart: _kvartstart(kvart).astimezone(timezone.utc)
    )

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
    if slut is None:
        slut = _lagg_till_kvart(_kvartstart(planerade_kvartar[-1]))

    if logga:
        print(
            f"🔋 SOC: {aktuell_soc:.1f} %, användbar energi: "
            f"{aktuell_energi:.2f} kWh, behov: {behov_kwh:.2f} kWh, "
            f"nettoladdning: {netto_laddeffekt_kw:.2f} kW"
        )
        print(
            f"📊 Planerar {len(planerade_kvartar)} kvartar mellan "
            f"{start.strftime('%Y-%m-%d %H:%M')} och "
            f"{slut.strftime('%Y-%m-%d %H:%M')}."
        )

    if not 0 < config.batteri_verkningsgrad <= 1:
        raise ValueError("Rundverkningsgraden måste vara större än 0 och högst 1.")
    if config.rorlig_natavgift_kr_per_kwh < 0:
        raise ValueError("Rörlig nätavgift får inte vara negativ.")
    if config.batterislitage_kr_per_kwh < 0:
        raise ValueError("Batterislitagekostnad får inte vara negativ.")
    if max_anvandbar_energi < 0:
        raise ValueError("Minsta SOC ligger över batteriets modellerade maxkapacitet.")
    min_slutenergi = soc_till_anvandbar_energi(
        max(config.min_soc, config.slut_soc),
        config.min_soc,
    )
    if min_slutenergi > max_anvandbar_energi + 1e-9:
        raise ValueError("Mål-SOC vid periodens slut överstiger batteriets maxkapacitet.")

    normal_last_kw = max(0.0, dygnsmedel_nibe_kw + config.baslast_kw)
    charge, discharge, energy = _optimera_kvartarna_milp(
        planerade_kvartar,
        config,
        aktuell_energi,
        max_anvandbar_energi,
        normal_last_kw,
        netto_laddeffekt_kw,
    )

    prognos = []
    total_cost = 0.0
    normal_last_kwh = normal_last_kw * 0.25
    for index, kvart in enumerate(planerade_kvartar):
        kvart_start = _kvartstart(kvart)
        pris = float(kvart["SEK_per_kWh"])
        charge_kwh = max(0.0, float(charge[index]))
        discharge_kwh = max(0.0, float(discharge[index]))
        current_soc = anvandbar_energi_till_soc(
            float(energy[index]),
            config.min_soc,
        )
        estimated_soc = anvandbar_energi_till_soc(
            float(energy[index + 1]),
            config.min_soc,
        )
        kvartkostnad = (
            (pris + config.rorlig_natavgift_kr_per_kwh)
            * (normal_last_kwh + charge_kwh - discharge_kwh)
            + config.batterislitage_kr_per_kwh * discharge_kwh
        )
        total_cost += kvartkostnad
        if charge_kwh > 1e-7:
            action = "charge"
            description = {
                "Source": "Energikalender",
                "UseBatteryAbove": 12000,
                "ChargeBatteryBelow": 12000,
                "Hot water mode": "LUXURY",
            }
            summary = (
                f"⚡ LADDA {format_svenskt_decimal(charge_kwh / 0.25, 1)} kW"
                f" - {format_svenskt_decimal(pris)} "
                f"~{current_soc:.0f}%"
            )
        elif discharge_kwh > 1e-7:
            action = "battery"
            description = {
                "Source": "Energikalender",
                "UseBatteryAbove": 0,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "ECONOMY",
            }
            summary = (
                f"🔋 DRIFT (Batteri) - {format_svenskt_decimal(pris)} "
                f"~{current_soc:.0f}%"
            )
        else:
            action = "save"
            description = {
                "Source": "Energikalender",
                "UseBatteryAbove": 12000,
                "ChargeBatteryBelow": 0,
                "Hot water mode": "ECONOMY",
            }
            summary = (
                f"⏸️ SPARA BATTERI - {format_svenskt_decimal(pris)} "
                f"~{current_soc:.0f}%"
            )

        prognos.append(
            {
                "time_start": kvart_start.isoformat(),
                "price": pris,

                "action": action,
                "summary": summary,
                "description": description,
                "start": kvart_start,
                "end": _lagg_till_kvart(kvart_start),
                "estimated_cost": kvartkostnad,
                "estimated_soc": estimated_soc,
            }
        )

    if logga:
        print(
            f"⚡ Valda laddkvartar: "
            f"{sum(item['action'] == 'charge' for item in prognos)}"
        )
        print(
            f"🔋 Valda batterikvartar: "
            f"{sum(item['action'] == 'battery' for item in prognos)}"
        )
        print(f"💰 Beräknad rörlig kostnad: {format_svenskt_decimal(total_cost)} kr")
    return {"items": prognos, "start": start, "end": slut}


def optimera_och_skriv_till_ha(config=None):
    config = config or config_fran_miljo()
    pris_data = hamta_tillganglig_prisdata()
    prognos = berakna_prognos(config, pris_data)

    if not config.dry_run:
        radera_skapade_kalenderhandelser(
            config,
            prognos["start"],
            prognos["end"],
        )

    for kvart in prognos["items"]:
        ha_payload = {
            "entity_id": config.calendar_id,
            "summary": kvart["summary"],
            "description": json.dumps(kvart["description"], indent=2),
            "start_date_time": kvart["start"].isoformat(),
            "end_date_time": kvart["end"].isoformat(),
        }

        if config.dry_run:
            print(
                f"[TEST] {kvart['start'].strftime('%Y-%m-%d %H:%M')}–"
                f"{kvart['end'].strftime('%H:%M')} | {kvart['summary']}"
            )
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
                    f"✔ Skapat event för "
                    f"{kvart['start'].strftime('%H:%M')} -> {kvart['summary']}"
                )
            else:
                raise RuntimeError(
                    f"Misslyckades att skapa kalenderhändelse "
                    f"{kvart['start'].strftime('%H:%M')} "
                    f"({res.status_code}): {res.text}"
                )
        except requests.RequestException as e:
            raise RuntimeError(f"Nätverksfel vid kalenderskrivning: {e}") from e


if __name__ == "__main__":
    optimera_och_skriv_till_ha(config_fran_miljo())
