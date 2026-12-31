import os
import re
import secrets
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
import requests

from main import (
    STOCKHOLM_TZ,
    berakna_prognos,
    config_fran_miljo,
    hamta_tillganglig_prisdata,
    optimera_och_skriv_till_ha,
)


APP_DATA_DIR = Path(os.getenv("APP_DATA_DIR", "data"))
CONFIG_FILE = APP_DATA_DIR / "settings.json"
WEB_DIR = Path(__file__).parent / "web"
DEFAULT_SETTINGS = {
    "slut_soc": float(os.getenv("SLUT_SOC", "15")),
    "max_antal_ladd_kvartar": int(os.getenv("MAX_ANTAL_LADD_KVARTAR", "40")),
    "antal_kvartar_i_kalender": int(os.getenv("ANTAL_KVARTAR_I_KALENDER", "108")),
    "min_soc": float(os.getenv("MIN_SOC", "10")),
    "baslast_kw": float(os.getenv("BASLAST_KW", "0.5")),
    "batteri_verkningsgrad": float(os.getenv("BATTERI_VERKNINGSGRAD", "0.90")),
    "rorlig_natavgift_kr_per_kwh": float(
        os.getenv("RORLIG_NATAVGIFT_KR_PER_KWH", "0.455")
    ),
    "batterislitage_kr_per_kwh": float(os.getenv("BATTERISLITAGE_KR_PER_KWH", "0")),
    "alla_tillgangliga_kvartar": False,
}
PRICE_IN_SUMMARY = re.compile(r"\s-\s(-?\d+(?:[.,]\d+)?)\s~")

app = FastAPI(title="Energikalender")
job_lock = threading.Lock()
settings_lock = threading.Lock()
job = {
    "status": "idle",
    "started_at": None,
    "finished_at": None,
    "log": "",
    "error": None,
}


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slut_soc: float = Field(default=15, ge=10, le=95)
    max_antal_ladd_kvartar: int = Field(default=40, ge=0, le=192)
    antal_kvartar_i_kalender: int = Field(default=108, ge=1, le=192)
    min_soc: float = Field(default=10, ge=10, le=95)
    baslast_kw: float = Field(default=0.5, ge=0, le=20)
    batteri_verkningsgrad: float = Field(default=0.90, gt=0, le=1)
    rorlig_natavgift_kr_per_kwh: float = Field(default=0.455, ge=0, le=10)
    batterislitage_kr_per_kwh: float = Field(default=0, ge=0, le=100)
    alla_tillgangliga_kvartar: bool = False


def require_api_key(x_api_key: str | None = Header(default=None)):
    api_token = os.getenv("APP_API_TOKEN")
    if not api_token:
        raise HTTPException(
            status_code=503,
            detail="APP_API_TOKEN måste konfigureras innan API:t kan användas.",
        )
    if not x_api_key or not secrets.compare_digest(x_api_key, api_token):
        raise HTTPException(status_code=401, detail="Ogiltig eller saknad API-nyckel.")


def read_settings():
    with settings_lock:
        try:
            if not CONFIG_FILE.exists():
                return DEFAULT_SETTINGS.copy()
            settings = SettingsUpdate.model_validate_json(CONFIG_FILE.read_text())
            return settings.model_dump()
        except (OSError, ValueError) as error:
            raise HTTPException(
                status_code=500,
                detail=f"Kunde inte läsa inställningarna: {error}",
            ) from error


def save_settings(settings: SettingsUpdate):
    with settings_lock:
        try:
            APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
            temporary_file = CONFIG_FILE.with_suffix(".tmp")
            temporary_file.write_text(settings.model_dump_json(indent=2))
            temporary_file.replace(CONFIG_FILE)
        except OSError as error:
            raise HTTPException(
                status_code=500,
                detail=f"Kunde inte spara inställningarna: {error}",
            ) from error


def run_generator(settings):
    output = StringIO()
    try:
        with redirect_stdout(output):
            base_config = config_fran_miljo()
            generator_config = replace(
                base_config,
                slut_soc=settings["slut_soc"],
                max_antal_ladd_kvartar=settings["max_antal_ladd_kvartar"],
                antal_kvartar_i_kalender=settings["antal_kvartar_i_kalender"],
                min_soc=settings["min_soc"],
                baslast_kw=settings["baslast_kw"],
                batteri_verkningsgrad=settings["batteri_verkningsgrad"],
                rorlig_natavgift_kr_per_kwh=settings[
                    "rorlig_natavgift_kr_per_kwh"
                ],
                batterislitage_kr_per_kwh=settings["batterislitage_kr_per_kwh"],
                alla_tillgangliga_kvartar=settings["alla_tillgangliga_kvartar"],
            )
            optimera_och_skriv_till_ha(generator_config)
        with job_lock:
            job.update(status="completed", log=output.getvalue())
    except Exception as error:
        with job_lock:
            job.update(status="failed", log=output.getvalue(), error=str(error))
    finally:
        with job_lock:
            job["finished_at"] = datetime.now(timezone.utc).isoformat()


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/config", dependencies=[Depends(require_api_key)])
def get_config():
    return read_settings()


@app.put("/api/config", dependencies=[Depends(require_api_key)])
def update_config(settings: SettingsUpdate):
    save_settings(settings)
    return settings.model_dump()


@app.post("/api/generate", status_code=202, dependencies=[Depends(require_api_key)])
def start_generation():
    with job_lock:
        if job["status"] == "running":
            raise HTTPException(status_code=409, detail="En kalendergenerering pågår redan.")
        settings = read_settings()
        job.update(
            status="running",
            started_at=datetime.now(timezone.utc).isoformat(),
            finished_at=None,
            log="",
            error=None,
        )
        thread = threading.Thread(target=run_generator, args=(settings,), daemon=True)
        thread.start()
    return {"status": "running"}


@app.get("/api/status", dependencies=[Depends(require_api_key)])
def get_status():
    with job_lock:
        return job.copy()


@app.get("/calendar", include_in_schema=False)
def calendar_page():
    return FileResponse(WEB_DIR / "calendar.html")


@app.get("/chart", include_in_schema=False)
def chart_page():
    return FileResponse(WEB_DIR / "chart.html")


@app.get("/api/events", dependencies=[Depends(require_api_key)])
def get_upcoming_events():
    config = config_fran_miljo()
    start = datetime.now(STOCKHOLM_TZ)
    end = start + timedelta(days=30)
    try:
        response = requests.get(
            f"{config.ha_url}/api/calendars/{config.calendar_id}",
            headers=config.headers,
            params={"start": start.isoformat(), "end": end.isoformat()},
            timeout=20,
        )
        response.raise_for_status()
        events = response.json()
        if not isinstance(events, list):
            raise ValueError("Home Assistant returnerade ett ogiltigt kalenderformat.")
    except (requests.RequestException, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail=f"Kunde inte hämta kalenderhändelser från Home Assistant: {error}",
        ) from error

    upcoming = []
    for event in events:
        start_value = event.get("start")
        if isinstance(start_value, dict):
            start_value = start_value.get("dateTime") or start_value.get("date")
        summary = event.get("summary", "")
        match = PRICE_IN_SUMMARY.search(summary)
        price = float(match.group(1).replace(",", ".")) if match else None
        upcoming.append(
            {
                "start": start_value,
                "price": price,
                "summary": summary,
            }
        )
    upcoming.sort(key=lambda event: event["start"] or "")
    return upcoming


@app.get("/api/chart", dependencies=[Depends(require_api_key)])
def get_chart_data():
    try:
        settings = read_settings()
        config = replace(
            config_fran_miljo(),
            slut_soc=settings["slut_soc"],
            max_antal_ladd_kvartar=settings["max_antal_ladd_kvartar"],
            antal_kvartar_i_kalender=settings["antal_kvartar_i_kalender"],
            min_soc=settings["min_soc"],
            baslast_kw=settings["baslast_kw"],
            batteri_verkningsgrad=settings["batteri_verkningsgrad"],
            rorlig_natavgift_kr_per_kwh=settings[
                "rorlig_natavgift_kr_per_kwh"
            ],
            batterislitage_kr_per_kwh=settings["batterislitage_kr_per_kwh"],
            alla_tillgangliga_kvartar=True,
        )
        prognosis = berakna_prognos(
            config,
            hamta_tillganglig_prisdata(),
            planering_start=datetime.now(STOCKHOLM_TZ),
            logga=False,
        )
    except (RuntimeError, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail=f"Kunde inte beräkna diagramdata: {error}",
        ) from error
    return [
        {
            "time": item["time_start"],
            "price": item["price"],
            "estimated_soc": item["estimated_soc"],
            "action": item["action"],
            "estimated_cost": item["estimated_cost"],
        }
        for item in prognosis["items"]
    ]


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
    )
