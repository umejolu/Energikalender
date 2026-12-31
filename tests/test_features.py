import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

import app as web_app
import main


class SocReserveTests(unittest.TestCase):
    def test_default_planning_start_is_next_quarter_boundary(self):
        prices = [
            {
                "time_start": f"2026-12-31T{time}:00",
                "SEK_per_kWh": 1.0,
            }
            for time in ("17:45", "18:00", "18:15")
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            alla_tillgangliga_kvartar=True,
            slut_soc=10,
            baslast_kw=0,
        )

        for current_time, expected_time in (
            ("17:40", "17:45"),
            ("17:45", "18:00"),
        ):
            with self.subTest(current_time=current_time):
                prognosis = main.berakna_prognos(
                    config,
                    prices,
                    nu=datetime.fromisoformat(f"2026-12-31T{current_time}:00"),
                    aktuell_soc=10,
                    dygnsmedel_nibe_kw=0,
                    logga=False,
                )

                self.assertEqual(
                    prognosis["start"],
                    datetime.fromisoformat(
                        f"2026-12-31T{expected_time}:00"
                    ).replace(tzinfo=main.STOCKHOLM_TZ),
                )

    def test_utc_server_time_is_converted_to_stockholm_before_planning(self):
        prices = [
            {"time_start": f"2026-12-31T{time}:00+01:00", "SEK_per_kWh": 1.0}
            for time in ("18:00", "18:45", "19:00", "19:15")
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            alla_tillgangliga_kvartar=True,
            slut_soc=10,
            baslast_kw=0,
        )

        prognosis = main.berakna_prognos(
            config,
            prices,
            nu=datetime.fromisoformat("2026-12-31T17:48:00+00:00"),
            aktuell_soc=10,
            dygnsmedel_nibe_kw=0,
            logga=False,
        )

        self.assertEqual(
            prognosis["items"][0]["time_start"],
            "2026-12-31T19:00:00+01:00",
        )

    def test_base_load_changes_charge_power_calculation(self):
        low_baseload = main.energibehov_och_laddkvartar(10, 1, 40, baslast_kw=0.5)
        high_baseload = main.energibehov_och_laddkvartar(10, 1, 40, baslast_kw=1.5)
        self.assertEqual(low_baseload[2], 10.5)
        self.assertEqual(high_baseload[2], 9.5)

    def test_soc_at_configured_minimum_has_no_usable_energy(self):
        self.assertEqual(main.soc_till_anvandbar_energi(20, min_soc=20), 0)
        self.assertEqual(main.anvandbar_energi_till_soc(0, min_soc=20), 20)

    def test_battery_quarters_cannot_consume_below_reserve(self):
        quarters = [
            {"time_start": "2026-12-30T10:00:00+01:00", "SEK_per_kWh": 2.0},
            {"time_start": "2026-12-30T10:15:00+01:00", "SEK_per_kWh": 1.0},
        ]
        selected = main.valj_batterikvartar(
            quarters,
            [],
            aktuell_energi_kwh=1,
            netto_laddeffekt_kw=0,
            forbrukning_kw=4,
            max_anvandbar_energi=5,
        )
        self.assertEqual(selected, {quarters[0]["time_start"]})

    def test_all_available_mode_writes_each_available_quarter(self):
        fixed_now = datetime.now().replace(second=0, microsecond=0)
        first_quarter = fixed_now + timedelta(minutes=30)
        prices = [
            {
                "time_start": (first_quarter + timedelta(minutes=15 * index)).isoformat(),
                "SEK_per_kWh": 1.0 + index,
            }
            for index in range(3)
        ]

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.replace(tzinfo=tz) if tz else fixed_now

        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            alla_tillgangliga_kvartar=True,
            dry_run=True,
        )
        output = StringIO()
        with (
            patch.object(main, "datetime", FixedDateTime),
            patch.object(main, "hamta_batteri_soc", return_value=100),
            patch.object(main, "hamta_sensor_varde", return_value=1),
            patch.object(main, "hamta_priser_for_datum", side_effect=[prices, None]),
            redirect_stdout(output),
        ):
            main.optimera_och_skriv_till_ha(config)

        self.assertEqual(output.getvalue().count("[TEST]"), len(prices))
        self.assertIn("- 1,00", output.getvalue())

    def test_optimizer_uses_two_profitable_charge_and_discharge_cycles(self):
        fixed_now = datetime.now().replace(second=0, microsecond=0)
        prices = [
            {"time_start": (fixed_now + timedelta(minutes=15 * index)).isoformat(),
             "SEK_per_kWh": price}
            for index, price in enumerate((0.10, 1.00, 0.10, 1.00))
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            max_antal_ladd_kvartar=2,
            alla_tillgangliga_kvartar=True,
            slut_soc=10,
            baslast_kw=0,
        )

        prognosis = main.berakna_prognos(
            config,
            prices,
            nu=fixed_now,
            planering_start=fixed_now,
            aktuell_soc=10,
            dygnsmedel_nibe_kw=4,
            logga=False,
        )

        self.assertEqual(
            [item["action"] for item in prognosis["items"]],
            ["charge", "battery", "charge", "battery"],
        )

    def test_optimizer_does_not_charge_when_fees_and_wear_exceed_savings(self):
        fixed_now = datetime.now().replace(second=0, microsecond=0)
        prices = [
            {"time_start": (fixed_now + timedelta(minutes=15 * index)).isoformat(),
             "SEK_per_kWh": price}
            for index, price in enumerate((0.50, 0.60))
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            max_antal_ladd_kvartar=1,
            alla_tillgangliga_kvartar=True,
            slut_soc=10,
            baslast_kw=0,
            batterislitage_kr_per_kwh=0.10,
        )

        prognosis = main.berakna_prognos(
            config,
            prices,
            nu=fixed_now,
            planering_start=fixed_now,
            aktuell_soc=10,
            dygnsmedel_nibe_kw=4,
            logga=False,
        )

        self.assertEqual(
            [item["action"] for item in prognosis["items"]],
            ["save", "save"],
        )

    def test_optimizer_respects_charge_quarter_limit(self):
        fixed_now = datetime.now().replace(second=0, microsecond=0)
        prices = [
            {"time_start": (fixed_now + timedelta(minutes=15 * index)).isoformat(),
             "SEK_per_kWh": price}
            for index, price in enumerate((0.10, 1.00, 0.10, 1.00))
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            max_antal_ladd_kvartar=1,
            alla_tillgangliga_kvartar=True,
            slut_soc=10,
            baslast_kw=0,
        )

        prognosis = main.berakna_prognos(
            config,
            prices,
            nu=fixed_now,
            planering_start=fixed_now,
            aktuell_soc=10,
            dygnsmedel_nibe_kw=4,
            logga=False,
        )

        actions = [item["action"] for item in prognosis["items"]]
        self.assertEqual(actions.count("charge"), 1)
        self.assertEqual(actions[1], "battery")

    def test_optimizer_meets_configured_terminal_soc(self):
        fixed_now = datetime.now().replace(second=0, microsecond=0)
        prices = [
            {
                "time_start": fixed_now.isoformat(),
                "SEK_per_kWh": 1.0,
            }
        ]
        config = main.GeneratorConfig(
            ha_url="http://home-assistant",
            ha_token="token",
            calendar_id="calendar.energy",
            max_antal_ladd_kvartar=1,
            alla_tillgangliga_kvartar=True,
            slut_soc=15,
            baslast_kw=0,
        )

        prognosis = main.berakna_prognos(
            config,
            prices,
            nu=fixed_now,
            planering_start=fixed_now,
            aktuell_soc=10,
            dygnsmedel_nibe_kw=4,
            logga=False,
        )

        self.assertGreaterEqual(prognosis["items"][-1]["estimated_soc"], 15)


class WebFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.temporary_directory.name, "settings.json")
        self.patches = [
            patch.object(
                web_app,
                "APP_DATA_DIR",
                web_app.Path(self.temporary_directory.name),
            ),
            patch.object(web_app, "CONFIG_FILE", web_app.Path(self.settings_path)),
            patch.dict(
                os.environ,
                {
                    "APP_API_TOKEN": "test-key",
                    "HA_URL": "http://home-assistant",
                    "HA_TOKEN": "ha-token",
                    "CALENDAR_ID": "calendar.energy",
                },
            ),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temporary_directory.cleanup()

    def test_config_persists_min_soc_and_all_quarters(self):
        settings = web_app.SettingsUpdate.model_validate(
            {
                "max_antal_ladd_kvartar": 40,
                "antal_kvartar_i_kalender": 108,
                "min_soc": 25,
                "slut_soc": 30,
                "baslast_kw": 0.8,
                "batteri_verkningsgrad": 0.88,
                "rorlig_natavgift_kr_per_kwh": 0.65,
                "batterislitage_kr_per_kwh": 0.02,
                "alla_tillgangliga_kvartar": True,
            }
        )
        web_app.update_config(settings)
        self.assertEqual(web_app.get_config()["min_soc"], 25)
        self.assertEqual(web_app.get_config()["slut_soc"], 30)
        self.assertEqual(web_app.get_config()["baslast_kw"], 0.8)
        self.assertEqual(web_app.get_config()["batteri_verkningsgrad"], 0.88)
        self.assertEqual(web_app.get_config()["rorlig_natavgift_kr_per_kwh"], 0.65)
        self.assertEqual(web_app.get_config()["batterislitage_kr_per_kwh"], 0.02)
        self.assertTrue(web_app.get_config()["alla_tillgangliga_kvartar"])

    def test_calendar_events_include_price_from_generated_summary(self):
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return [{
                    "start": datetime(2026, 12, 31, 10, 15).isoformat(),
                    "summary": "⚡ LADDA 8.0 kW - 1.25 ~50%",
                }, {
                    "start": datetime(2026, 12, 31, 10, 30).isoformat(),
                    "summary": "⏸️ SPARA BATTERI - -0,25 ~48%",
                }]

        with patch.object(web_app.requests, "get", return_value=FakeResponse()):
            events = web_app.get_upcoming_events()
        self.assertEqual(events[0]["price"], 1.25)
        self.assertEqual(events[0]["summary"], "⚡ LADDA 8.0 kW - 1.25 ~50%")
        self.assertEqual(events[1]["price"], -0.25)

    def test_chart_api_returns_price_and_soc_forecast_points(self):
        web_app.update_config(
            web_app.SettingsUpdate(
                max_antal_ladd_kvartar=40,
                antal_kvartar_i_kalender=108,
                min_soc=20,
                baslast_kw=0.8,
                slut_soc=18,
                batteri_verkningsgrad=0.88,
                rorlig_natavgift_kr_per_kwh=0.65,
                batterislitage_kr_per_kwh=0.02,
                alla_tillgangliga_kvartar=False,
            )
        )
        point = {
            "time_start": "2026-12-31T10:15:00",
            "price": 1.25,
            "estimated_soc": 64.0,
            "action": "battery",
            "estimated_cost": 0.42,
        }
        with (
            patch.object(web_app, "hamta_tillganglig_prisdata", return_value=[]),
            patch.object(
                web_app,
                "berakna_prognos",
                return_value={"items": [point]},
            ) as forecast_mock,
        ):
            result = web_app.get_chart_data()
        self.assertEqual(result[0]["price"], 1.25)
        self.assertEqual(result[0]["estimated_soc"], 64.0)
        self.assertEqual(result[0]["estimated_cost"], 0.42)
        chart_config = forecast_mock.call_args.args[0]
        self.assertEqual(chart_config.baslast_kw, 0.8)
        self.assertEqual(chart_config.slut_soc, 18)
        self.assertEqual(chart_config.batteri_verkningsgrad, 0.88)
        self.assertEqual(chart_config.rorlig_natavgift_kr_per_kwh, 0.65)
        self.assertEqual(chart_config.batterislitage_kr_per_kwh, 0.02)
        self.assertTrue(chart_config.alla_tillgangliga_kvartar)


if __name__ == "__main__":
    unittest.main()
