"""Tests for the opt-in summary export (whitelist-built, identifier-free)."""

from __future__ import annotations

import json
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request
from homeassistant.util import dt as dt_util
from qvantum_client.modbus.maps import MODBUS_HOLDING_TO_SETTINGS_MAP

from custom_components.qvantum.const import DOMAIN
from custom_components.qvantum.curve_coordinator import CURVE_KEYS
from custom_components.qvantum.efficiency import implied_compressor_cop_flag
from custom_components.qvantum.heating_curve import (
    ActiveRoomGain,
    InternalGainProfile,
)
from custom_components.qvantum.summary import (
    FITTED_EFFICIENCY_KEYS,
    PLANT_KEYS,
    REVERT_REASONS,
    SUMMARY_FILENAME,
    SUMMARY_SCHEMA_VERSION,
    SUMMARY_URL,
    QvantumSummaryView,
    SensorMode,
    async_build_summary,
    build_summary,
    counters_summary as summary_counters_summary,
    curve_summary,
    device_capabilities,
    device_metadata,
    device_summary,
    fitted_summary,
    observed_outdoor_span,
    outdoor_span_from_statistics,
    plant_summary,
)

ENTRY_ID = "01JTESTENTRY0000000000000"

#: Values as the coordinator holds them: settings, readings and — crucially —
#: the user's own entity ids and names. None of the latter may ever travel.
VALUES = {
    "sensor_mode": 4,
    "room_comp_factor": 5.0,
    "curve_type_heating": 1,
    "heating_offset": 0,
    "tap_water_start": 45,
    "tap_water_stop": 50,
    "max_heating_supply": 65,
    "stop_heating": 17,
    "fan_speed_2": 65,
    "fanspeedselector": "normal",
    "room_temp_external": 19.8,
    "bt2": 20.5,
    "external_room_temp_entity": "sensor.inomhustemperatur",
    "external_room_temp_friendly": "Tvättstugan temperatur",
}

IDENTIFIER_STRINGS = (
    "sensor.inomhustemperatur",
    "Tvättstugan temperatur",
    "Tvättstugan",
)


def curve_coordinator(**overrides):
    """A curve coordinator stub with the identified gain pair.

    The baseline/climate fields live on the **snapshot** (``coordinator.data``),
    not on the coordinator — a stub that puts them on the coordinator would hide
    a broken field path.
    """
    snapshot = SimpleNamespace(
        median_abs_c=1.26,
        median_c=-1.11,
        p95_abs_c=3.87,
        ready=False,
        blocker="median",
        window_hours=91.4,
        room_error_median_abs_c=0.2,
        room_error_median_c=0.1,
        room_error_p90_abs_c=0.3,
        baseline_outdoor_min_c=3.4,
        baseline_outdoor_max_c=14.1,
        baseline_learned_hours=148,
        baseline_corrected=False,
        # The curve's end, split: one actionable clamp at each bound and the two
        # structural states beside them.
        clamped_points=("curve_0", "curve_minus_30"),
        clamped_floor_points=("curve_0",),
        clamped_ceiling_points=("curve_minus_30",),
        floor_pinned_points=("curve_30", "curve_20"),
        near_floor_points=("curve_10",),
        # The room-error integral, one-sided and 0 in shadow. On the snapshot,
        # which is where the export reads it.
        room_integral_c=-0.42,
        # Comfort (schema 32): share of hours below the target ±0.5 K band.
        comfort_band_c=0.5,
        comfort_share_under=12.5,
        comfort_hours_under=9,
        comfort_hours_total=72,
        comfort_target_c=20.4,
        comfort_source="room_temp_external",
    )
    values = {
        "active": True,
        "data": snapshot,
        "_room_gain_factor": 5.0,
        "_room_gain": 5.0,
        "_room_gain_source": "room_temp_external",
        "_room_gain_fitted": 5.08,
        "_room_gain_fitted_source": "room_temp_external",
        # The internal-gain profile (schema 31): fitted even while the opt-in
        # term is off, so the pool can measure validity across installations.
        "_internal_gain": InternalGainProfile(
            valid=True,
            buckets_c={19: 0.15, 22: 0.05},
            sample_days=29,
            t_max=5.2,
            fitted_at=time.time(),
            ghi_excluded_hours=41,
        ),
        "terms": {"internal_gain": False},
        # The Auto fit's evidence (v28): stored beside the slope it grades.
        "_room_gain_fitted_t_stat": 8.4,
        "_room_gain_fitted_r2": 0.87,
        "_room_gain_fitted_std_err": 0.6,
        "_model": SimpleNamespace(
            a_w_per_k=111.1, b_m2=0.0, trust=0.69, r2_opaque=0.42
        ),
        "_daily_model": SimpleNamespace(
            # The applied three-column fit's own coefficients, which v25 exports
            # beside the diagnostic variants' `a`.
            a_w_per_k=97.6,
            c_w=52.0,
            b_m2=1.875,
            trust=0.706,
            # The t-gate's own shrinkage (v26). Equal to `trust` on a valid
            # model, and the only place a *refused* window's evidence shows:
            # `trust` is 0.0 there while this one says what t alone carried.
            trust_provisional=0.706,
            n_days=26,
            t_stat=3.1,
            r2=0.91,
            valid=True,
            notes="days=26 t=3.10 r2=0.910 jackknife=1.49-2.22",
            w_per_ms=2.4,
            w_t_stat=4.8,
            # The evidence counts the gate reads; a stub without them exported
            # null for fields a real model always numbers.
            wind_cold_hours=612,
            wind_evidence_days=21,
            # The four-column pair, which a window refused on sign or size also
            # reports: the wind fit runs after the aperture gate.
            a_w_per_k_4col=104.2,
            b_m2_4col=1.61,
            wind_hours=612,
            wind_valid=True,
            # The refusal the export now carries: the notes name the gate, the
            # counts say how much weather the window held.
            wind_notes=(
                "cold_hours=612 w=2.40 t=4.80 "
                "halves=2.10/2.70 jackknife=2.05-2.71"
            ),
            # A winter fit the later gates can still refuse while the coupled one
            # holds: both run on the same days, so the evidence gate is shared and
            # only a later test (t, halves, jackknife, bound) can fail here.
            wind_winter_valid=False,
            wind_winter_unstable=False,
            wind_winter_notes="t 1.20 < 2.5",
            wind_winter_vif=1.22,
            w_per_ms_winter=1.28,
            w_t_stat_winter=1.20,
            a_w_per_k_winter=55.0,
            # The COP column: reported, never applied. Filled so the row does
            # not claim the fields are nullable.
            a_w_per_k_cop=101.96,
            b_m2_cop=3.23,
            cop_lambda_wh_per_cop=9448.9,
            cop_lambda_t_stat=7.57,
            cop_days=26,
        ),
        "_baseline": dict.fromkeys(CURVE_KEYS, 20.0),
        # The load term's inputs, which the export reads as properties: both
        # power means, the coverage behind them, and the air-side drop.
        "load_power_mean_w": 2021.8,
        "load_power_mean_electrical_w": 891.7,
        "load_power_coverage_hours": 0.7,
        "air_delta_mean_k": 27.3,
        # The readiness invitation's two preconditions: this stub's transport
        # can write, and the user has not answered yet.
        "writable": True,
        "_ready_issue_declined": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def efficiency_snapshot():
    """An efficiency snapshot with the identified envelope figures."""
    return SimpleNamespace(
        heat_loss_w_per_k=152.4,
        thermal_time_constant=41.5,
        thermal_gain_k_per_h=0.12,
        thermal_mass_kwh_per_k=1.7,
        dhw_standing_loss=0.04,
        dhw_standing_episodes=3,
        dhw_standing_hours=21.5,
        compressor_starts_per_hour=1.2,
        # The subtrahend behind that rate (schema 29): completed defrosts in
        # the same 24 h. Filled beside its rate, not left null — a ratio is
        # auditable only beside its inputs.
        defrosts_24h=28.0,
        # The degree-hours and the ratio over them: the 30-day electricity
        # (176.4 + 12.8 = 189.2 kWh) divided by the same window's heating
        # demand, 5000 K·h → 37.84 Wh/K·h. Filled so the fixture row carries the
        # pair, not two nulls (the `room_integral_c` precedent).
        heating_degree_hours=5000.0,
        # 412.6 kWh over 5000 K·h = 208.3 HDD → 1.98 kWh/HDD. A large number
        # here would be a different unit, and the pair exists precisely so a
        # reader can tell the two normalised figures apart.
        weather_normalized_heating=1.98,
        electricity_per_degree_hour_wh=37.84,
        scop_total=2.66,
        scop_total_90d=2.81,
        # The deltas the two SCOP figures divide, and the component scores the
        # letter is the weighted mean of. Their sum recomputes the ratio; without
        # them a row's SCOP cannot be attributed to the counter that made it.
        scop_heating_kwh=412.6,
        scop_dhw_kwh=88.1,
        scop_compressor_kwh=176.4,
        scop_additional_kwh=12.8,
        # The same four deltas rearranged: the compressor's share of the
        # delivered heat, which is an identity check rather than a second
        # measurement.
        scop_compressor_implied=(412.6 + 88.1 - 12.8) / 176.4,
        scop_compressor_implied_flag=None,
        # One component missing on purpose: coverage 0.8 is the available weight,
        # and a missing score must export null rather than 0.0.
        efficiency_health_components={"scop": 0.9, "cycling": 0.36},
        coverage_days=27.5,
        scop_coverage_days_90d=61.0,
        efficiency_health_grade="B",
        efficiency_health_score=0.72,
        efficiency_health_coverage=0.8,
        solar_gain_now_w=241.0,
    )


def build(**overrides):
    kwargs = {
        "version": "2026.10.4",
        "transport": "modbus",
        "device": SimpleNamespace(
            manufacturer="Qvantum",
            model="QE-6",
            sw_version="2026.10.4",
        ),
        "values": VALUES,
        "curve": curve_coordinator(),
        "efficiency": efficiency_snapshot(),
    }
    kwargs.update(overrides)
    return build_summary(**kwargs)


def strings_in(payload) -> list[str]:
    """Every string anywhere in the payload."""
    found: list[str] = []
    if isinstance(payload, dict):
        for value in payload.values():
            found.extend(strings_in(value))
    elif isinstance(payload, list):
        for value in payload:
            found.extend(strings_in(value))
    elif isinstance(payload, str):
        found.append(payload)
    return found


def test_summary_carries_a_schema_version_and_a_date_only() -> None:
    payload = build()

    assert payload["schema_version"] == SUMMARY_SCHEMA_VERSION
    assert payload["integration_version"] == "2026.10.4"
    assert payload["transport"] == "modbus"
    # A date, not a timestamp: the time of day adds identification and answers
    # no question in the pool.
    assert payload["generated_on"] == date.today().isoformat()
    assert "T" not in payload["generated_on"]
    assert build(generated_on="2026-10-15")["generated_on"] == "2026-10-15"


def test_summary_never_carries_an_identifier() -> None:
    """The whole point: entity ids and friendly names cannot travel."""
    payload = build()
    flattened = strings_in(payload)

    for identifier in IDENTIFIER_STRINGS:
        assert identifier not in flattened
    for text in flattened:
        assert not text.startswith(
            ("sensor.", "binary_sensor.", "climate.", "switch.", "number.", "select.")
        )


def test_plant_keys_are_canonical_setting_names() -> None:
    """A raw holding-register key exports as null on every cloud installation."""
    canonical = set(MODBUS_HOLDING_TO_SETTINGS_MAP.values())

    for key in PLANT_KEYS:
        assert key in canonical, f"{key} is not a canonical setting name"
    # Modbus-only fields are declared, not silently promised.


def test_a_cloud_payload_leaves_the_supply_limits_null() -> None:
    """The cloud API does not expose them; a null is the honest answer."""
    cloud_values = {
        "sensor_mode": 4,
        "room_comp_factor": 5.0,
        "curve_type_heating": 1,
        "indoor_temperature_offset": 0,
        "tap_water_start": 45,
        "tap_water_stop": 50,
        "stop_heating": 17,
    }

    plant = plant_summary(cloud_values)

    assert plant["indoor_temperature_offset"] == 0
    assert plant["max_heating_supply"] is None


def test_the_firmware_keeps_only_the_display_component() -> None:
    """One build must not appear in the pool under two spellings.

    The device registry holds ``display/cc/inv`` when the cloud wrote it and the
    display version alone when the Modbus probe did, because cc/inv exist only
    in the cloud metadata. Measured: ``1.12.8/436/239`` and ``1.12.8`` are the
    same pump.
    """
    device = SimpleNamespace(
        manufacturer="Qvantum",
        model="QE-6",
        sw_version="1.12.8/436/239",
        hw_version=None,
    )

    assert device_summary(device)["firmware"] == "1.12.8"

    device.sw_version = "1.12.8"
    assert device_summary(device)["firmware"] == "1.12.8"

    device.sw_version = None
    assert device_summary(device)["firmware"] is None


def test_the_curve_block_reports_how_long_the_cap_has_been_binding() -> None:
    """The export never carried the trims, so a saturated one was invisible.

    ``counters.trim_updates`` says how often the table changed, never that the
    integrator ran out of room. The age is a duration, not the date the
    diagnostics carry — the counters block is counts only.
    """
    now = dt_util.utcnow().timestamp()
    coordinator = SimpleNamespace(
        active=True,
        data=None,
        _model=None,
        _daily_model=None,
        _baseline=None,
        _trims={"curve_0": 2.0, "curve_10": 1.4},
        _trim_cap_since={"curve_0": now - 4 * 86400},
    )

    curve = curve_summary(coordinator)

    assert curve["trim_max_abs_c"] == 2.0
    assert curve["trim_cap_days"] == pytest.approx(4.0, abs=0.01)

    # Nothing at the cap reads 0 rather than null: "not stuck" is a fact.
    coordinator._trim_cap_since = {}
    assert curve_summary(coordinator)["trim_cap_days"] == 0.0


def test_the_ready_invitation_is_exported_with_whether_it_can_be_asked() -> None:
    """`ready: true` in shadow is three different installations, not one.

    The invitation is only raised where the curve can write, so a shadow install
    that passes the gate is either unaskable (no Modbus write option, a plain
    cloud account) or has answered — and "asked and waiting" is the third
    state. Without the pair, the pool reads a missing write option as a declined
    invitation.
    """
    unaskable = build(curve=curve_coordinator(writable=False))
    assert unaskable["curve"]["writable"] is False
    assert unaskable["curve"]["ready_issue_declined"] is False

    declined = build(
        curve=curve_coordinator(writable=True, _ready_issue_declined=True)
    )
    assert declined["curve"]["writable"] is True
    assert declined["curve"]["ready_issue_declined"] is True


def test_the_fitted_block_carries_the_coverage_behind_its_windows() -> None:
    """A SCOP over seven scattered days must not read like one over thirty.

    ``scop_coverage_days`` is the snapshot's ``coverage_days``: the weakest
    counter's observed days in the 30-day window.
    """
    snapshot = SimpleNamespace(
        scop_total=3.08,
        efficiency_health_grade="D",
        coverage_days=6.98,
        building_coverage_days=11.4,
    )

    fitted = fitted_summary(snapshot)

    assert fitted["scop_coverage_days"] == 6.98
    assert fitted["building_coverage_days"] == 11.4
    # A snapshot without them still exports the keys, as null.
    assert fitted_summary(None)["scop_coverage_days"] is None


def test_the_fitted_block_carries_the_per_unit_compressor_activity() -> None:
    """Two-unit QG only: the 30-day aggregates travel beside the SCOP figures.

    They exist to answer whether the legacy `compressorenergy` counter sees one
    unit or both. The default fixture row is a QE (no optional block), so its
    four fields are `null`; these values are asserted here instead of being
    filled into a row shape no QE installation can produce.
    """
    snapshot = SimpleNamespace(
        ep10_compressor_hours_30d=312.0,
        ep10_compressor_rpm_mean_30d=2150.0,
        ep11_compressor_hours_30d=301.5,
        ep11_compressor_rpm_mean_30d=2080.0,
    )
    fitted = fitted_summary(snapshot)

    assert fitted["ep10_compressor_hours_30d"] == 312.0
    assert fitted["ep10_compressor_rpm_mean_30d"] == 2150.0
    assert fitted["ep11_compressor_hours_30d"] == 301.5
    assert fitted["ep11_compressor_rpm_mean_30d"] == 2080.0
    qe = build()["fitted"]
    assert qe["ep10_compressor_hours_30d"] is None
    assert qe["ep10_compressor_rpm_mean_30d"] is None
    assert fitted_summary(None)["ep11_compressor_hours_30d"] is None


def test_the_fitted_block_carries_the_counters_behind_the_scop() -> None:
    """A ratio is auditable only beside the deltas it divides.

    Measured on the pool 2026-11-27: a row published SCOP 1.13 with a 17.8 %
    auxiliary share, which pins the compressor's own COP at 1.16 — a figure no
    heat pump produces. With only the two ratios the row cannot say which of the
    four counters produced it, and a ``heatingenergy`` counter that stopped
    stepping looks exactly like a window the element really carried.
    """
    fitted = build()["fitted"]

    assert fitted["scop_heating_kwh"] == 412.6
    assert fitted["scop_dhw_kwh"] == 88.1
    assert fitted["scop_compressor_kwh"] == 176.4
    assert fitted["scop_additional_kwh"] == 12.8
    recomputed = (412.6 + 88.1) / (176.4 + 12.8)
    assert recomputed == pytest.approx(fitted["scop_total"], rel=0.01)
    # …and the same deltas rearranged into the compressor's own share, so a
    # pair that contradicts itself is visible in the row rather than inferable.
    implied = (412.6 + 88.1 - 12.8) / 176.4
    assert fitted["scop_compressor_implied"] == pytest.approx(implied, rel=0.01)
    assert fitted["scop_compressor_implied_flag"] is None


def test_a_contradictory_counter_pair_is_flagged_in_the_row() -> None:
    """The flag speaks of possibility only, and only when it must.

    Measured on the pool 2026-12-02: four rows imply 10.01, 6.02, 1.15 and 0.83.
    0.83 is at or below resistive heating over a month, and 10.01 and 6.02 are
    past the identity bound `heat ≤ 6 × compressor + element` — the four deltas
    cannot have produced those three. 1.15 lies inside the band and stays
    unflagged, as does any merely high figure such as 5.4: the number is the
    diagnostic.
    """
    for value, expected in ((0.83, "low"), (1.0, "low"), (10.01, "high"), (6.02, "high")):
        snapshot = SimpleNamespace(
            scop_total=2.4,
            scop_compressor_implied=value,
            scop_compressor_implied_flag=implied_compressor_cop_flag(value),
        )
        fitted = fitted_summary(snapshot)
        assert fitted["scop_compressor_implied"] == pytest.approx(value)
        assert fitted["scop_compressor_implied_flag"] == expected


def test_the_health_letter_travels_with_its_component_scores() -> None:
    """The letter is a weighted mean, so the weight needs the parts.

    The 0.5 weight on a 30-day SCOP scored against a seasonal range is the open
    question; removing that component moved 18 of 29 installations up a letter
    (pool, 2026-11-27). Re-scoring is only possible from rows that carry them.
    """
    fitted = build()["fitted"]

    assert fitted["efficiency_health_scop_score"] == 0.9
    assert fitted["efficiency_health_cycling_score"] == 0.36
    # A component the grade could not score exports null, not 0.0: the missing
    # share is renormalised away, and the two claims are not the same.
    assert fitted["efficiency_health_aux_share_score"] is None


def test_a_snapshot_without_component_scores_exports_them_as_null() -> None:
    fitted = fitted_summary(SimpleNamespace(scop_total=2.66))

    assert fitted["efficiency_health_scop_score"] is None
    assert fitted["efficiency_health_aux_share_score"] is None
    assert fitted["efficiency_health_cycling_score"] is None


def test_a_cloud_sensor_mode_name_is_exported_as_the_register_value() -> None:
    """Cloud reports the indoor source as a name, Modbus as the integer.

    Measured on the pool: among 31 cloud rows every other plant field arrived as
    a number, and ``sensor_mode`` alone was null on all 31 — the name was being
    dropped by the numeric coercion rather than missing from the transport.
    """
    assert (
        plant_summary({"sensor_mode": "ext_room_sensor"})["sensor_mode"]
        == int(SensorMode.EXTERNAL)
    )
    assert plant_summary({"sensor_mode": "bt2"})["sensor_mode"] == int(SensorMode.BT2)
    # Case and surrounding space come from the payload, not from us.
    assert (
        plant_summary({"sensor_mode": " Ext_Room_Sensor "})["sensor_mode"]
        == int(SensorMode.EXTERNAL)
    )
    # An integer from Modbus passes straight through.
    assert plant_summary({"sensor_mode": 0})["sensor_mode"] == 0
    # The fan_adapt sub-block coerces like the other plant fields.
    assert plant_summary(
        {},
        {
            "enabled": True,
            "base_pct": 65,
            "ceiling_pct": 80,
            "model": {"valid": True, "n": 300, "residual_sd": 1.2, "r2": 0.88},
            "step_effect": {
                "source": "learned",
                "trials_n": 5,
                "estimate_c": 0.6,
            },
            "rpm_guard": {"from_model": True, "max_rpm_delta": 55.6},
            "duty": {"active_min_24h": 120.0, "above_base_min_24h": 45.5},
            "vent": {
                "flow_m3h": 180.5,
                "vent_w_per_k": 60.5,
                "delta_k": 19.8,
                "coverage_h": 1.5,
            },
        },
    )["fan_adapt"] == {
        "enabled": True,
        "base_pct": 65,
        "ceiling_pct": 80,
        "model": {"valid": True, "n": 300, "residual_sd": 1.2, "r2": 0.88},
        "step_effect": {"source": "learned", "trials_n": 5, "estimate_c": 0.6},
        "rpm_guard": {"from_model": True, "max_rpm_delta": 55.6},
        "duty": {"active_min_24h": 120.0, "above_base_min_24h": 45.5},
        "vent": {
            "flow_m3h": 180.5,
            "vent_w_per_k": 60.5,
            "delta_k": 19.8,
            "coverage_h": 1.5,
        },
    }
    # Unknown source strings stay unset rather than travelling as free text.
    assert plant_summary(
        {},
        {
            "step_effect": {"source": "sensor.x", "trials_n": 2, "estimate_c": 0.4},
            "rpm_guard": {"from_model": "yes", "max_rpm_delta": 80},
        },
    )["fan_adapt"]["step_effect"] == {
        "source": None,
        "trials_n": 2,
        "estimate_c": 0.4,
    }
    assert plant_summary(
        {}, {"rpm_guard": {"from_model": "yes", "max_rpm_delta": 80}}
    )["fan_adapt"]["rpm_guard"] == {"from_model": False, "max_rpm_delta": 80}
    # An unknown name stays unknown rather than becoming a number.
    assert plant_summary({"sensor_mode": "bt3_pending"})["sensor_mode"] is None


def test_plant_carries_only_the_whitelisted_settings() -> None:
    plant = plant_summary(VALUES)

    assert set(plant) == set(PLANT_KEYS) | {"fan_adapt"}
    # The fan_adapt sub-block (schema 36, extended in 37 and 38) defaults to
    # disabled/unset.
    assert plant["fan_adapt"] == {
        "enabled": False,
        "base_pct": None,
        "ceiling_pct": None,
        "model": {"valid": False, "n": None, "residual_sd": None, "r2": None},
        "step_effect": {"source": None, "trials_n": 0, "estimate_c": None},
        "rpm_guard": {"from_model": False, "max_rpm_delta": 50.0},
        "duty": {"active_min_24h": None, "above_base_min_24h": None},
        "vent": {
            "flow_m3h": None,
            "vent_w_per_k": None,
            "delta_k": None,
            "coverage_h": None,
        },
    }
    assert plant["room_comp_factor"] == 5.0
    assert plant["sensor_mode"] == 4
    # Readings are not settings and must not ride along.
    assert "room_temp_external" not in plant
    assert "bt2" not in plant


def test_summary_degrades_without_a_curve_or_efficiency() -> None:
    payload = build(curve=None, efficiency=None)

    assert payload["curve"] is None
    assert payload["climate"] == {
        "outdoor_min_c": None,
        "outdoor_max_c": None,
        "heating_hours": None,
        "corrected": None,
        "observed_outdoor_min_c": None,
        "observed_outdoor_max_c": None,
    }
    assert set(payload["fitted"]) == set(FITTED_EFFICIENCY_KEYS)
    assert all(value is None for value in payload["fitted"].values())
    assert payload["verdicts"] == {}


def test_fitted_carries_both_scop_windows() -> None:
    """The 30-day SCOP and the 90-day one travel side by side.

    The health grade reads the 30-day figure while its scorer's range is a
    seasonal one, so a shoulder-season row and a poor installation produce the
    same letter. The pool can only separate them if both windows are in the row.
    """
    fitted = build()["fitted"]

    assert fitted["scop_total"] == 2.66
    assert fitted["scop_total_90d"] == 2.81
    assert fitted["scop_total_90d"] != fitted["scop_total"]


def test_fitted_carries_electricity_per_degree_hour() -> None:
    """The pool's comparison metric, exported instead of derived per consumer.

    The site computed it from the four counter deltas and the degree-hours, so
    two consumers could drift and nobody could say which base temperature the
    number used (the tooltip said 17 °C while the export counts with 15). It
    sits beside `weather_normalized_heating` — heat per degree-**day** — which
    is a different numerator and a different unit.
    """
    fitted = build()["fitted"]

    assert fitted["heating_degree_hours"] == 5000.0
    assert fitted["electricity_per_degree_hour_wh"] == pytest.approx(37.84)
    assert fitted["weather_normalized_heating"] == pytest.approx(1.98)
    assert fitted["weather_normalized_heating"] != fitted["electricity_per_degree_hour_wh"]


def test_fitted_expresses_scop_in_the_eu_labels_unit() -> None:
    """The label's unit is derived from the SCOP, so the two cannot drift.

    ηs = SCOP / 2.5 × 100 (Regulation 811/2013, CC = 2.5), and the class comes
    from ηs. It is deliberately separate from `efficiency_health_grade`: 2.66
    is a D on our 2.0-5.0 range and an A+ on the regulated one.
    """
    fitted = build()["fitted"]

    assert fitted["eta_s_percent"] == pytest.approx(106.4)
    assert fitted["eu_class"] == "A+"
    assert fitted["eta_s_percent_90d"] == pytest.approx(112.4)
    assert fitted["eu_class_90d"] == "A+"
    # The two letters are different scales, not a disagreement.
    assert fitted["efficiency_health_grade"] != fitted["eu_class"]


def test_fitted_carries_the_coverage_of_both_scop_windows() -> None:
    """A 90-day SCOP over nine observed days is not a season.

    The long figure has been exported since v11 without a coverage beside it, so
    it read exactly like one over ninety days — the mistake `scop_coverage_days`
    already prevents for the 30-day window.
    """
    fitted = build()["fitted"]

    assert fitted["scop_coverage_days"] == pytest.approx(27.5)
    assert fitted["scop_coverage_days_90d"] == pytest.approx(61.0)


def test_fitted_counts_the_standing_loss_evidence() -> None:
    """The coefficient is an EMA, so the row carries what it rests on.

    One tank-cooling night and twenty publish the same kWh/day figure, so a
    two-day-old entry read exactly like a mature installation until the count
    travelled beside it (``thermal_episodes`` already does this for the building
    fit).
    """
    fitted = build()["fitted"]

    assert fitted["dhw_standing_episodes"] == 3
    assert fitted["dhw_standing_hours"] == pytest.approx(21.5)


def test_climate_comes_from_the_curve_snapshot() -> None:
    """The observed span and heating hours are snapshot fields."""
    payload = build()

    assert payload["climate"] == {
        "outdoor_min_c": 3.4,
        "outdoor_max_c": 14.1,
        "heating_hours": 148,
        "corrected": False,
        "observed_outdoor_min_c": None,
        "observed_outdoor_max_c": None,
    }


def test_the_observed_outdoor_span_reads_the_statistics_columns() -> None:
    stats = {
        "sensor.bt1": [
            {"min": -7.2, "max": 4.1},
            {"min": -3.0, "max": 9.5},
        ],
        "sensor.other": [{"min": None, "max": None}],
    }
    assert outdoor_span_from_statistics(stats) == (-7.2, 9.5)
    assert outdoor_span_from_statistics({}) == (None, None)


async def test_observed_outdoor_span_reads_bt1_over_the_scop_window() -> None:
    statistics = {"sensor.bt1": [{"min": -7.2, "max": 12.4}]}
    with (
        patch(
            "custom_components.qvantum.summary.resolve_statistic_entity_ids",
            return_value={"bt1": "sensor.bt1"},
        ) as resolve,
        patch(
            "custom_components.qvantum.summary.async_statistics_during_period",
            new=AsyncMock(return_value=statistics),
        ) as fetch,
    ):
        span = await observed_outdoor_span(MagicMock(), "hpid")

    assert span == (-7.2, 12.4)
    resolve.assert_called_once()
    ids, start = fetch.call_args.args[1], fetch.call_args.args[2]
    assert ids == {"sensor.bt1"}
    assert dt_util.utcnow() - start >= timedelta(days=29, hours=23)
    assert fetch.call_args.kwargs["types"] == {"min", "max"}


async def test_observed_outdoor_span_degrades_without_a_registry() -> None:
    with patch(
        "custom_components.qvantum.summary.resolve_statistic_entity_ids",
        side_effect=RuntimeError("no registry"),
    ):
        assert await observed_outdoor_span(MagicMock(), "hpid") == (None, None)


def test_climate_carries_the_observed_span_when_given() -> None:
    """The 30-day span actually run in travels beside the baseline window."""
    payload = build(observed_outdoor=(-7.2, 12.4))
    assert payload["climate"]["observed_outdoor_min_c"] == -7.2
    assert payload["climate"]["observed_outdoor_max_c"] == 12.4


def test_the_gain_pair_travels_because_the_pool_needs_it() -> None:
    """Configured against fitted: the question the first pool answers."""
    curve = build(
        curve=curve_coordinator(
            _room_gain_fitted_measured_at=dt_util.utcnow().timestamp() - 48 * 3600.0
        )
    )["curve"]

    # Applied is the pump's factor; fitted is the measured slope. Reporting the
    # same number twice would hide exactly the comparison the pool needs.
    gain = curve["room_gain"]
    assert gain["configured_c_per_c"] == 5.0
    assert gain["applied_c_per_c"] == 5.0
    assert gain["applied_source"] == "room_temp_external"
    assert gain["fitted"]["c_per_c"] == 5.08
    assert gain["fitted"]["source"] == "room_temp_external"
    assert gain["fitted"]["window"] == "auto"
    # The Auto slope is dated (v29): two days old reads as two days old, so
    # the pool does not weigh it against a fresh configured factor blind.
    assert gain["fitted"]["age_hours"] == pytest.approx(48.0, abs=0.5)
    assert curve["daily_solar_b_m2"] == 1.875
    # v26: the t-gate's own shrinkage beside the applied `trust`. On a refused
    # window `trust` is 0.0, so without this field a row could say the model was
    # refused but not how much evidence the window carried — and the pool's
    # question is whether that evidence grows as the window lengthens.
    assert curve["daily_solar_trust"] == 0.706
    assert curve["daily_solar_trust_provisional"] == 0.706
    # v25: the applied fit's own slope and intercept. The diagnostic variants
    # exported theirs and the model that acts did not, so "does `a` land on the
    # identified envelope loss?" could not be asked of the fit that moves the
    # table — and without `c` a difference is indistinguishable from a shift.
    assert curve["daily_solar_a_w_per_k"] == 97.6
    assert curve["daily_solar_c_w"] == 52.0
    assert curve["daily_solar_days"] == 26
    # The evidence behind the day-block model: an invalid model zeroes `b` and
    # `trust`, so without the t, the R² and the note a row cannot say *which*
    # gate refused it — the difference between a strict gate and no evidence.
    assert curve["daily_solar_t_stat"] == 3.1
    assert curve["daily_solar_r2"] == 0.91
    assert curve["daily_solar_valid"] is True
    assert "t=3.10" in curve["daily_solar_notes"]
    # The wind refusals travel too: the counts behind the term say how much
    # weather the window held, never which test the fit failed. Measured on the
    # pool 2026-12-04: 0 of 26 rows had an identifiable `w` and the two v23
    # winter pairs were invalid with every number null, so the row could not
    # separate "the season has not arrived" from "the fit was refused".
    assert curve["daily_wind_valid"] is True
    assert curve["daily_wind_notes"].startswith("cold_hours=612")
    assert curve["daily_wind_winter_valid"] is False
    assert curve["daily_wind_winter_notes"] == "t 1.20 < 2.5"
    # Readiness: the blocker says *why* the gate is not met, the signed median
    # separates a level from noise, and the room error is what the pump's target
    # carries on top of its curve.
    assert curve["blocker"] == "median"
    assert curve["window_hours"] == 91.4
    assert curve["median_abs_c"] == 1.26
    assert curve["median_c"] == -1.11
    assert curve["room_error_median_abs_c"] == 0.2
    assert curve["room_error_median_c"] == 0.1
    assert curve["room_error_p90_abs_c"] == 0.3
    # The wind column of the same balance: the pool's "how often is a wind
    # term identifiable" question needs the coefficient, its t and the
    # evidence count, plus whether the gates let it act.
    assert curve["daily_wind_w_per_ms"] == 2.4
    assert curve["daily_wind_t_stat"] == 4.8
    assert curve["daily_wind_hours"] == 612
    assert curve["daily_wind_valid"] is True


def test_a_foreign_gain_source_is_dropped() -> None:
    coordinator = curve_coordinator(_room_gain_source="sensor.inomhustemperatur")

    payload = build(curve=coordinator)

    assert payload["curve"]["room_gain"]["applied_source"] is None
    assert "sensor.inomhustemperatur" not in strings_in(payload)


@pytest.mark.parametrize("value", [float("nan"), True, "5.0", None])
def test_non_numeric_settings_become_none(value) -> None:
    assert plant_summary({"room_comp_factor": value})["room_comp_factor"] is None


def test_device_metadata_keeps_names_and_versions() -> None:
    summary = device_summary(
        SimpleNamespace(
            manufacturer="NIBE Element",
            model="QE-6",
            sw_version="2026.10.4",
        )
    )

    assert summary["manufacturer"] == "NIBE Element"
    assert summary["model"] == "QE-6"
    # Version strings contain dots; the guard must not reject them.
    assert summary["firmware"] == "2026.10.4"
    # The model string wins over the metric inference.
    assert summary["family"] == "QE"


def test_device_metadata_scopes_the_lookup_to_the_entry() -> None:
    """The lookup is unambiguous: identifier *and* owning config entry."""
    with patch("custom_components.qvantum.summary.dr") as patched_registry:
        registry = MagicMock()
        registry.async_get_device_by_identifier.return_value = "device-entry"
        patched_registry.async_get.return_value = registry

        found = device_metadata(MagicMock(), "3010100111111111", ENTRY_ID)

    assert found == "device-entry"
    registry.async_get_device.assert_not_called()
    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, "qvantum-3010100111111111"), ENTRY_ID
    )


def test_device_metadata_survives_a_stripped_harness() -> None:
    """No registry: metadata is dropped rather than the export failing."""
    with patch("custom_components.qvantum.summary.dr") as patched_registry:
        patched_registry.async_get.side_effect = RuntimeError("no registry")

        assert device_metadata(MagicMock(), "3010100111111111", ENTRY_ID) is None


def test_device_summary_without_a_device() -> None:
    summary = device_summary(None)
    assert set(summary) == {
        "manufacturer",
        "model",
        "firmware",
        "family",
        "capabilities",
    }
    assert all(summary[key] is None for key in ("manufacturer", "model", "firmware", "family"))
    assert summary["capabilities"] == {
        "air_side": False,
        "ventilation": False,
        "fan": False,
        "compressor_units": 0,
        "brine": False,
    }


def test_family_is_inferred_from_the_answered_metrics() -> None:
    """Modbus reports no model; the register inventory is the evidence."""
    assert device_capabilities({})[0] is None
    assert device_capabilities({"ep10_compressor_rpm": 3000})[0] == "QG"
    # Two units is the QG-14 block; one is the smaller ground-source model.
    assert device_capabilities({"ep10_compressor_rpm": 1, "ep11_compressor_rpm": 1})[1]["compressor_units"] == 2
    assert device_capabilities({"ventilation_filter_time_left": 100})[0] == "QE"
    # BT14/BT15 alone are not family evidence: air on QE/QA, water on QG.
    family, capabilities = device_capabilities({"bt14": 5.0})
    assert family is None
    assert capabilities["air_side"] is True
    # An air-source fan without ventilation is the air/water family.
    assert device_capabilities({"bt14": 5.0, "bt15": 20.0, "fanrpm": 700})[0] == "QA"
    # A brine pump is ground-source even when the two-unit span is absent.
    assert device_capabilities({"brine_pump": 1})[0] == "QG"


def test_the_fan_speed_setting_is_not_ventilation_evidence() -> None:
    """`fan_speed_2` is a fan setting every family answers.

    Counting it made `ventilation` true on a QA-15 (166ff6) and a QG-14
    (00a766) in the pool — measured 2026-12-04 — so a model-less QA/QG was
    labelled QE. Its own register is `fan_speed_reduced`, not the ventilation
    selector.
    """
    family, capabilities = device_capabilities({"fan_speed_2": 65})

    assert capabilities["ventilation"] is False
    assert family is None


def test_a_null_register_is_not_an_answer() -> None:
    """The cloud echoes the names it was asked for; only a value is an answer.

    A pump without the register still carries the name in its payload (every
    install requests `ventilation_filter_time_left` for the filter calendar), so
    key presence alone would call it a ventilation unit.
    """
    family, capabilities = device_capabilities(
        {
            "ventilation_filter_time_left": None,
            "fanspeedselector": None,
            "fan_speed_2": 25,
            "fanrpm": 700,
            "bt14": 5.0,
            "bt15": 20.0,
        }
    )

    assert capabilities["ventilation"] is False
    assert capabilities["fan"] is True
    # On a full payload that shape is the air/water family.
    assert family == "QA"


def test_a_curated_payload_infers_no_family() -> None:
    """The cloud's fixed name list cannot separate the families.

    Measured 2026-12-04: the QA-15 and QG-14 rows carried the same capability
    vector as every QE row. A model-less cloud entry is therefore `null`, and
    the evidence still travels so the pool can see what the payload held.
    """
    values = {
        "ventilation_filter_time_left": 100,
        "fanspeedselector": "normal",
        "fan_speed_2": 25,
        "fanrpm": 700,
        "bt14": 5.0,
        "bt15": 20.0,
    }
    model_less = SimpleNamespace(
        model=None, manufacturer="Qvantum", sw_version=None, hw_version=None
    )

    summary = device_summary(model_less, values, curated_payload=True)

    assert summary["family"] is None
    assert summary["capabilities"]["ventilation"] is True
    # The model still decides, on either payload.
    assert device_summary(model_less, values)["family"] == "QE"


def test_the_summary_passes_the_transport_to_the_family_inference() -> None:
    """`build_summary` is where the curated-payload fact is known."""
    device = SimpleNamespace(
        model=None, manufacturer="Qvantum", sw_version=None, hw_version=None
    )

    assert build(transport="modbus", device=device)["device"]["family"] == "QE"
    assert build(transport="cloud", device=device)["device"]["family"] is None


def test_the_evidence_travels_beside_the_family() -> None:
    summary = device_summary(
        SimpleNamespace(model=None, manufacturer="Qvantum", sw_version=None, hw_version=None),
        {"ventilation_filter_time_left": 1, "fanrpm": 700, "bt14": 5.0},
    )
    assert summary["family"] == "QE"
    assert summary["capabilities"]["ventilation"] is True
    assert summary["capabilities"]["fan"] is True


def test_free_text_is_rejected_by_the_character_whitelist() -> None:
    summary = device_summary(
        SimpleNamespace(
            manufacturer="Tvättstugan temperatur",  # non-ASCII, user-shaped
            model="x" * 60,  # absurdly long
            sw_version="sensor.inomhustemperatur",  # entity id shaped
        )
    )

    assert summary["manufacturer"] is None
    assert summary["model"] is None
    # Dots are not the discriminator (versions have them); the entity-id prefix
    # is, so an id-shaped string is refused even from a source that should
    # never produce one.
    assert summary["firmware"] is None


def test_verdicts_can_be_attached_when_they_exist() -> None:
    payload = build(
        verdicts={"gain_vs_factor": {"delta": 0.08, "ci": [0.0, 0.16]}}
    )

    assert payload["verdicts"]["gain_vs_factor"]["delta"] == 0.08


def summary_request(*, entry: bool = True):
    """A mocked request whose app carries a hass with (or without) an entry."""
    hass = MagicMock()
    if not entry:
        hass.config_entries.async_entries.return_value = []
    else:
        runtime = SimpleNamespace(
            coordinator=SimpleNamespace(
                data={"values": VALUES},
                device_id="3010100111111111",
                modbus_enabled=True,
            ),
            efficiency_coordinator=SimpleNamespace(data=efficiency_snapshot()),
            curve_coordinator=curve_coordinator(),
        )
        hass.config_entries.async_entries.return_value = [
            SimpleNamespace(runtime_data=runtime, entry_id=ENTRY_ID)
        ]
    request = make_mocked_request("GET", SUMMARY_URL)
    request.app["hass"] = hass
    return request


async def test_the_summary_view_serves_a_download() -> None:
    """The browser downloads the same whitelist-built payload as the file."""
    with patch("custom_components.qvantum.summary.dr") as patched_registry:
        registry = MagicMock()
        patched_registry.async_get.return_value = registry
        response = await QvantumSummaryView().get(summary_request())

    # Scoped to the owning entry: identifiers are only unique per config entry,
    # so the deprecated unscoped ``async_get_device`` must not be used.
    registry.async_get_device.assert_not_called()
    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, "qvantum-3010100111111111"), ENTRY_ID
    )

    assert response.status == 200
    disposition = response.headers["Content-Disposition"]
    assert "attachment" in disposition
    assert SUMMARY_FILENAME in disposition
    payload = json.loads(response.text)
    assert payload["schema_version"] == SUMMARY_SCHEMA_VERSION
    assert payload["plant"]["room_comp_factor"] == 5.0
    assert payload["climate"]["heating_hours"] == 148
    for identifier in IDENTIFIER_STRINGS:
        assert identifier not in response.text


async def test_build_summary_exports_the_fan_self_calibration_fields():
    """The coordinator's step-effect and rpm-guard state reach plant.fan_adapt."""
    coordinator = SimpleNamespace(
        data={"values": VALUES},
        device_id="3010100111111111",
        modbus_enabled=True,
        fan_adapt_enabled=True,
        fan_adapt_base_pct=65,
        fan_adapt_ceiling_setting_pct=80,
        fan_adapt_model_summary=lambda: {
            "valid": True,
            "n": 300,
            "residual_sd": 1.2,
            "r2": 0.88,
        },
        fan_adapt_self_calibration_summary=lambda: {
            "step_effect": {
                "source": "learned",
                "trials_n": 5,
                "estimate_c": 0.6,
            },
            "rpm_guard": {"from_model": True, "max_rpm_delta": 55.6},
        },
        fan_adapt_vent_summary=lambda: {
            "flow_m3h": 180.5,
            "vent_w_per_k": 60.5,
            "delta_k": 19.8,
            "coverage_h": 1.5,
        },
        fan_adapt_duty_summary=lambda: {
            "active_min_24h": 120.0,
            "above_base_min_24h": 45.5,
        },
    )
    runtime = SimpleNamespace(
        coordinator=coordinator,
        efficiency_coordinator=None,
        curve_coordinator=None,
    )
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = [
        SimpleNamespace(runtime_data=runtime, entry_id=ENTRY_ID)
    ]
    with (
        patch("custom_components.qvantum.summary.dr") as patched_registry,
        patch(
            "custom_components.qvantum.summary.observed_outdoor_span",
            AsyncMock(return_value=(None, None)),
        ),
    ):
        patched_registry.async_get.side_effect = KeyError
        payload = await async_build_summary(hass)
    assert payload["plant"]["fan_adapt"] == {
        "enabled": True,
        "base_pct": 65,
        "ceiling_pct": 80,
        "model": {"valid": True, "n": 300, "residual_sd": 1.2, "r2": 0.88},
        "step_effect": {"source": "learned", "trials_n": 5, "estimate_c": 0.6},
        "rpm_guard": {"from_model": True, "max_rpm_delta": 55.6},
        "duty": {"active_min_24h": 120.0, "above_base_min_24h": 45.5},
        "vent": {
            "flow_m3h": 180.5,
            "vent_w_per_k": 60.5,
            "delta_k": 19.8,
            "coverage_h": 1.5,
        },
    }


async def test_the_summary_view_reports_a_missing_entry() -> None:
    """No configured entry: 404 rather than an empty summary."""
    response = await QvantumSummaryView().get(summary_request(entry=False))

    assert response.status == 404
    assert json.loads(response.text)["exception"] == "not_loaded"


def test_the_summary_view_requires_authentication() -> None:
    """The session carries the auth; no token in the URL."""
    assert QvantumSummaryView.requires_auth is True
    assert QvantumSummaryView.url == SUMMARY_URL


def test_the_fitted_gain_is_null_until_a_fit_has_run() -> None:
    """An install whose factor wins reports no fitted number, not the factor."""
    coordinator = curve_coordinator(_room_gain_fitted=None, _room_gain_fitted_source=None)

    curve = build(curve=coordinator)["curve"]

    gain = curve["room_gain"]
    assert gain["configured_c_per_c"] == 5.0
    assert gain["applied_c_per_c"] == 5.0
    assert gain["fitted"]["c_per_c"] is None
    assert gain["fitted"]["source"] is None
    assert gain["fitted"]["window"] == "auto"
    assert gain["fitted"]["valid"] is False
    # No fit was stored, so there is no stamp and no age — the key is still
    # present so a row's shape does not depend on which window was measured.
    assert gain["fitted"]["age_hours"] is None


def test_an_active_measurement_travels_with_its_evidence() -> None:
    """The active-hour slope wins, and says why it may not be trusted."""
    estimate = ActiveRoomGain(
        gain_c_per_c=4.33,
        hours=18,
        buckets=3,
        span_c=0.96,
        source="room_temp_external",
        std_err_c_per_c=0.40,
        r2=0.88,
        residual_std_c=0.15,
        leave_one_out_c_per_c=2.47,
        # Measured five days ago: the pool's identity check must be able to see
        # that the configured factor it is compared with is much newer.
        measured_at=dt_util.utcnow().timestamp() - 120 * 3600.0,
        valid=False,
        notes="one hour carries the estimate (leave-one-out 2.47 °C/°C > 0.50)",
    )

    fitted = build(curve=curve_coordinator(_room_gain_active=estimate))["curve"][
        "room_gain"
    ]["fitted"]

    assert fitted["window"] == "active"
    assert fitted["c_per_c"] == 4.33
    assert fitted["source"] == "room_temp_external"
    assert fitted["valid"] is False
    assert "leave-one-out" in fitted["notes"]
    assert fitted["hours"] == 18
    # The age, as a duration: the export carries no timestamp finer than a date.
    assert fitted["age_hours"] == pytest.approx(120.0, abs=1.0)
    assert fitted["buckets"] == 3
    assert fitted["r2"] == 0.88
    assert fitted["std_err_c_per_c"] == 0.40
    assert fitted["t_stat"] == pytest.approx(4.33 / 0.40)
    assert fitted["leave_one_out_c_per_c"] == 2.47


def test_the_curve_end_is_reported_as_which_end_and_how_structural():
    """Counts per bound, plus where the baseline's numbers came from.

    The pool had a single count it could not interpret: an installation with six
    clamped days said nothing about whether the warm end sat on the pump's floor
    or the cold end wanted more than its maximum — two states with different
    answers. ``baseline_source`` is the third piece: a frozen baseline carries no
    learning window, so the two counters that need one are ``null`` and no
    extrapolation question can be answered.
    """
    curve = curve_summary(curve_coordinator())

    assert curve["clamped_floor_points"] == 1
    assert curve["clamped_ceiling_points"] == 1
    assert curve["floor_pinned_points"] == 2
    assert curve["near_floor_points"] == 1
    assert curve["baseline_source"] == "learned"

    # A snapshot without a learning window is a frozen baseline: the pump's
    # seven points copied at activation, never fitted.
    frozen = curve_coordinator()
    frozen.data.baseline_learned_hours = None
    frozen.data.baseline_outdoor_min_c = None
    frozen.data.baseline_outdoor_max_c = None
    assert curve_summary(frozen)["baseline_source"] == "frozen"

    # No baseline at all (a fresh entry before the first poll): not a source.
    provider = curve_coordinator()
    provider._baseline = None
    assert curve_summary(provider)["baseline_source"] is None


def test_number_rejects_non_finite():
    """inf is not a measurement either, and must not travel as one."""
    from custom_components.qvantum.summary import _number

    assert _number(float("inf")) is None
    assert _number(float("-inf")) is None
    assert _number(float("nan")) is None
    assert _number(5) == 5
    assert _number(10**400) == 10**400
    assert _number(1.23456) == 1.235


def test_curve_summary_with_inf_vif_is_json_safe():
    coordinator = curve_coordinator()
    coordinator._daily_model.wind_vif = float("inf")

    curve = curve_summary(coordinator)

    assert curve["daily_wind_vif"] is None
    assert json.dumps(curve, allow_nan=False)


def test_a_lost_snapshot_carries_no_point_counts():
    """Absence is neither 0 nor "the limits did not bite"."""
    provider = curve_coordinator()
    provider.data = SimpleNamespace()

    curve = curve_summary(provider)

    assert curve["clamped_floor_points"] is None
    assert curve["clamped_ceiling_points"] is None
    assert curve["floor_pinned_points"] is None
    assert curve["near_floor_points"] is None


def test_counters_block_is_exported_and_absent_on_cloud():
    """How often the cold/warm end was exercised, as counts."""
    coordinator = SimpleNamespace(
        counters={
            "since": "2026-10-01",
            "reverts": 2,
            "trim_updates": 6,
            "days_clamped": 3,
            "days_extrapolated": 4,
            "days_at_curve_end": 5,
            "revert_reasons": {"write_failed": 2},
        }
    )

    counters = summary_counters_summary(coordinator)

    assert counters == {
        "since": "2026-10-01",
        "reverts": 2,
        "trim_updates": 6,
        "days_clamped": 3,
        "days_extrapolated": 4,
        "days_at_curve_end": 5,
        "revert_reasons": {
            "switched_off": 0,
            "write_failed": 2,
            "write_not_applied": 0,
            "points_unverified": 0,
            "point_not_stuck": 0,
            "writes_disabled": 0,
            "no_device_id": 0,
            "table_invalid": 0,
            "pump_left_user_defined": 0,
            "other": 0,
        },
    }
    # No curve coordinator (cloud mode) means no counters at all.
    assert summary_counters_summary(None) is None
    assert summary_counters_summary(SimpleNamespace()) is None


def test_a_null_counter_from_an_older_row_passes_through():
    """A row written by a version that could not count must stay ``null``.

    No coordinator publishes ``None`` for these two fields since v26 (the
    counters no longer depend on a learned baseline span), but rows from
    earlier versions do, and coercing those back to zero would turn "not
    measured" into "nothing happened" (measured 2026-12-04 on the pool).
    """
    coordinator = SimpleNamespace(
        counters={
            "since": "2026-12-01",
            "reverts": 0,
            "trim_updates": 3,
            "days_clamped": 6,
            "days_extrapolated": None,
            "days_at_curve_end": None,
            "revert_reasons": {},
        }
    )

    counters = summary_counters_summary(coordinator)

    assert counters["days_clamped"] == 6
    assert counters["days_extrapolated"] is None
    assert counters["days_at_curve_end"] is None


def test_revert_reasons_are_a_fixed_set_and_never_a_log():
    """An unknown code is dropped, and every known one is present.

    The pool groups by code, so a renamed or invented one would split a count in
    two; a missing one would read as "never happened" instead of zero.
    """
    coordinator = SimpleNamespace(
        counters={
            "since": "2026-10-01",
            "reverts": 3,
            "trim_updates": 0,
            "days_clamped": 0,
            "days_extrapolated": 0,
            "revert_reasons": {"table_invalid": 3, "invented_code": 9},
        }
    )

    reasons = summary_counters_summary(coordinator)["revert_reasons"]

    assert set(reasons) == set(REVERT_REASONS)
    assert reasons["table_invalid"] == 3
    assert "invented_code" not in reasons
    assert sum(reasons.values()) == 3


def test_schema_version_covers_the_counters_block():
    """``days_clamped`` now counts actionable clamps only, so the floor is 7.

    A floor pin on the pump's minimum supply no longer counts, which mixes v6
    and v7 counter semantics if a revert slips through; pinning the floor keeps
    that from passing CI.
    """
    from custom_components.qvantum.summary import SUMMARY_SCHEMA_VERSION

    assert SUMMARY_SCHEMA_VERSION >= 7


def test_schema_version_bumped_for_the_normalized_standing_loss():
    """``dhw_standing_loss`` changed meaning, so the pool must not mix versions.

    Version 5 held the raw daily figure at whatever tank temperature its window
    happened to see; the payload field now carries the coefficient quoted at a
    fixed tank-to-ambient difference. Both would pool under one key otherwise.
    """
    from custom_components.qvantum.summary import SUMMARY_SCHEMA_VERSION

    assert SUMMARY_SCHEMA_VERSION >= 7


def test_schema_version_bumped_for_the_curve_evidence():
    """v9 rows cannot say *why* a model was refused; v10 rows can.

    The day-block model's `t`/R²/`valid`/`notes`, the readiness blocker and
    window, the signed median and the room error are additive, but pooling them
    with v9 would read "field missing" as "no evidence" — the exact question
    the fields exist to answer.
    """
    from custom_components.qvantum.summary import SUMMARY_SCHEMA_VERSION

    assert SUMMARY_SCHEMA_VERSION >= 10


def test_schema_version_bumped_for_the_second_scop_window():
    """v10 rows carry one SCOP window; the health grade needs two to be read.

    The grade is built from the 30-day figure while its scorer's range is a
    seasonal one, so a shoulder-season row and a poor installation produce the
    same letter. `scop_total_90d` is additive, but pooling it with v10 would
    read "field missing" as "no longer window" — the question the field exists
    to answer.
    """
    from custom_components.qvantum.summary import SUMMARY_SCHEMA_VERSION

    assert SUMMARY_SCHEMA_VERSION >= 11


def test_schema_version_bumped_for_the_wind_column():
    """A schema without wind fields cannot be pooled with one that has them.

    The fields are additive, but ``daily_wind_valid`` is what makes "this
    installation has no identifiable wind term" expressible; pooling v7 rows
    with v8 would read a missing field as an answer.
    """
    from custom_components.qvantum.summary import SUMMARY_SCHEMA_VERSION

    assert SUMMARY_SCHEMA_VERSION >= 8


def test_the_curve_block_carries_both_sides_of_the_load_term() -> None:
    """`load_c: 0` must not read the same on a healthy and a biased counter.

    The load term refuses a thermal mean below 1.5× the compressor's input, so a
    pooled row needs both means and the coverage behind them: the question the
    pool answers is whether the counter under-reads on one pump or on the fleet.
    """
    coordinator = SimpleNamespace(
        active=True,
        data=None,
        _model=None,
        _daily_model=None,
        _baseline=None,
        _trims={},
        _trim_cap_since={},
        load_power_mean_w=1348.6,
        load_power_mean_electrical_w=1386.0,
        load_power_coverage_hours=2.2,
    )

    curve = curve_summary(coordinator)

    assert curve["load_power_mean_w"] == 1348.6
    assert curve["load_power_mean_electrical_w"] == 1386.0
    assert curve["load_power_coverage_hours"] == 2.2


def test_the_row_says_whether_the_counter_stalled() -> None:
    """Flat is 0.0 by design, so the export needs the second signal.

    A counter that did not move while the compressor was turning makes the ratio
    a lie; an idle window makes it zero. Without this field the row cannot tell
    them apart (found while adding the implied-COP identity).
    """
    assert fitted_summary(SimpleNamespace(compressor_counter_stalled=True))[
        "compressor_counter_stalled"
    ] is True
    assert fitted_summary(SimpleNamespace(compressor_counter_stalled=False))[
        "compressor_counter_stalled"
    ] is False
    assert fitted_summary(None)["compressor_counter_stalled"] is None
    assert fitted_summary(SimpleNamespace(cycling_counter_stalled=True))[
        "cycling_counter_stalled"
    ] is True
    assert fitted_summary(SimpleNamespace(cycling_counter_stalled=False))[
        "cycling_counter_stalled"
    ] is False
    assert fitted_summary(None)["cycling_counter_stalled"] is None


def test_internal_gain_summary_reports_validation_and_nulls_without_a_profile():
    curve = curve_coordinator(
        _internal_gain=InternalGainProfile(
            valid=True,
            buckets_c={19: 0.2, 22: 0.1},
            sample_days=30,
            t_max=6.5,
            fitted_at=time.time(),
            ghi_excluded_hours=12,
        ),
        terms={"internal_gain": True},
    )
    block = curve_summary(curve)["internal_gain"]
    assert block["valid"] is True
    assert block["sample_days"] == 30
    assert block["t_max"] == pytest.approx(6.5)
    assert block["buckets_c"] == [None] * 19 + [0.2, None, None, 0.1, None]
    # room_gain 5.0 × max bucket 0.2 = 1.0 K; clamps at 1.5 only above that.
    assert block["applied_max_c"] == pytest.approx(1.0)
    assert block["stale"] is False
    assert block["ghi_excluded_hours"] == 12
    assert block["enabled"] is True

    # Without a profile every result field is null — not zero.
    empty = curve_summary(curve_coordinator(_internal_gain=None))["internal_gain"]
    assert empty["valid"] is None
    assert empty["sample_days"] is None
    assert empty["buckets_c"] is None
    assert empty["applied_max_c"] is None
    assert empty["stale"] is None
    assert empty["enabled"] is False


def test_comfort_summary_exports_the_band_share_and_nulls_without_a_window():
    curve = curve_coordinator()
    block = curve_summary(curve)["comfort"]
    assert block == {
        "band_c": 0.5,
        "share_under": 12.5,
        "hours_under": 9,
        "hours_total": 72,
    }
    # Fewer than 24 usable hours / missing target -> the whole block is null.
    empty = curve_summary(
        curve_coordinator(
            data=SimpleNamespace(
                **{
                    **vars(curve.data),
                    "comfort_share_under": None,
                    "comfort_hours_under": None,
                    "comfort_hours_total": None,
                }
            )
        )
    )["comfort"]
    assert empty is None
