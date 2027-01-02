"""Tests for the adaptive fan regulation wiring on the main coordinator."""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo

from custom_components.qvantum.const import (
    DOMAIN,
    HP_STATUS_DEFROSTING,
    HP_STATUS_HEATING,
    HP_STATUS_HOT_WATER,
)
from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator
from custom_components.qvantum.switch import QvantumFanAdaptSwitch
from tests.conftest import make_client_mock


def _values(**overrides):
    values = {
        "hpid": "dev1",
        "bt14": 20.8,
        "bt15": 0.1,
        "fan_speed_2": 65,
        "fanspeedselector": "normal",
        "compressormeasuredspeed": 1500,
        "hp_status": HP_STATUS_HEATING,
        "time_to_defrost": 0,
    }
    values.update(overrides)
    return values


def _make_coordinator(values=None, model="QE-6"):
    with patch(
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__"
    ) as mock_super_init:
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        mock_hass.data = {DOMAIN: MagicMock()}
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "dev1"
        config_entry.entry_id = "entry1"
        client = make_client_mock(modbus=True)
        client.update_setting = AsyncMock(return_value={"status": "APPLIED"})
        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=client
        )
    coordinator.data = {"values": _values() if values is None else values}
    coordinator._device = {"id": "dev1", "model": model}
    coordinator.async_set_updated_data = MagicMock()
    coordinator.update_interval = timedelta(seconds=30)
    return coordinator


@pytest.fixture
def coordinator():
    return _make_coordinator()


class TestEnableDisable:
    @pytest.mark.asyncio
    async def test_enable_captures_base_and_default_ceiling(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)

        assert coordinator.fan_adapt_enabled is True
        assert coordinator.fan_adapt_base_pct == 65
        assert coordinator.fan_adapt_ceiling_pct == 90

    @pytest.mark.asyncio
    async def test_enable_refuses_when_ceiling_not_above_base(self, coordinator):
        coordinator._fan_adapt_ceiling_pct = 65
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_fan_adapt_enabled(True)
        assert coordinator.fan_adapt_enabled is False

    @pytest.mark.asyncio
    async def test_enable_without_fan_value_raises(self, coordinator):
        coordinator.data = {"values": _values(fan_speed_2=None)}
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_fan_adapt_enabled(True)

    @pytest.mark.asyncio
    async def test_reenable_recaptures_recommissioned_base(self, coordinator):
        # After a confirmed disable restore the register holds the pump's
        # commissioned speed again — possibly recommissioned in the app —
        # so a fresh enable captures that value instead of defending the
        # stale base captured by the previous enable.
        await coordinator.async_set_fan_adapt_enabled(True)
        await coordinator.async_set_fan_adapt_enabled(False)
        assert coordinator._fan_adapt_restore_pending is False
        coordinator.data["values"]["fan_speed_2"] = 70

        await coordinator.async_set_fan_adapt_enabled(True)

        assert coordinator.fan_adapt_base_pct == 70

    @pytest.mark.asyncio
    async def test_enable_during_pending_restore_keeps_captured_base(
        self, coordinator
    ):
        # While a restore is still pending the register may hold an adapted
        # value; re-enabling then must not capture it as the new base.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"]["fan_speed_2"] = 80
        coordinator.client.update_setting = AsyncMock(
            side_effect=RuntimeError("boom")
        )
        await coordinator.async_set_fan_adapt_enabled(False)
        assert coordinator._fan_adapt_restore_pending is True

        await coordinator.async_set_fan_adapt_enabled(True)

        assert coordinator.fan_adapt_base_pct == 65

    @pytest.mark.asyncio
    async def test_disable_writes_base_back(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"]["fan_speed_2"] = 80

        await coordinator.async_set_fan_adapt_enabled(False)

        assert coordinator.fan_adapt_enabled is False
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )


class TestCeiling:
    @pytest.mark.asyncio
    async def test_ceiling_at_or_below_base_rejected(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_fan_adapt_ceiling(65)
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_fan_adapt_ceiling(60)

    @pytest.mark.asyncio
    async def test_ceiling_above_base_persists(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        await coordinator.async_set_fan_adapt_ceiling(75)
        assert coordinator.fan_adapt_ceiling_pct == 75


class TestRestore:
    @pytest.mark.asyncio
    async def test_restore_keeps_stored_base_not_register_value(self, coordinator):
        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={"enabled": True, "base_pct": 65, "ceiling_pct": 85}
        )
        # The register currently sits at an adapted value; the base must come
        # from the store, never be re-captured from the register.
        coordinator.data["values"]["fan_speed_2"] = 80

        await coordinator.async_restore_fan_adapt_state()

        assert coordinator.fan_adapt_enabled is True
        assert coordinator.fan_adapt_base_pct == 65
        assert coordinator.fan_adapt_ceiling_pct == 85


class TestStep:
    @pytest.mark.asyncio
    async def test_steps_up_when_bt15_starved(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(
            bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65
        )

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_no_write_during_defrost(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(bt15=-9.9, time_to_defrost=1)

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_defrost_signals_restore_base_instead_of_regulating(
        self, coordinator
    ):
        # A payload that answers neither time_to_defrost nor hp_status must
        # not let the tick regulate blind: restore the commissioned base once.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].pop("time_to_defrost", None)
        coordinator.data["values"].pop("hp_status", None)
        coordinator.data["values"]["fan_speed_2"] = 70
        coordinator.data["values"]["bt15"] = -9.9

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_hp_status_defrost_gates_without_the_flag(self, coordinator):
        # Cloud `/values` omits time_to_defrost but answers hp_status, which
        # reads 1 while defrosting. No write under it, and the settle window
        # starts when hp_status leaves 1.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = coordinator.data["values"]
        values.pop("time_to_defrost", None)
        values.update(
            hp_status=HP_STATUS_DEFROSTING,
            bt15=-9.9,
            compressormeasuredspeed=4483,
            fan_speed_2=70,
        )

        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_defrost_was_active is True

        # hp_status returns to heating: settle window blocks the step.
        values["hp_status"] = HP_STATUS_HEATING
        values["bt15"] = -7.5
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_q_uses_fanrpm_basis(self, coordinator):
        # Step at 65 % with fanrpm 2204: q is captured on fanrpm. If fanrpm
        # then drops to 1900 while BT15 rises 0.5 K, the extraction index
        # fell even though the setting percent rose -> revert.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(
            bt15=-2.7, compressormeasuredspeed=4483, fan_speed_2=65, fanrpm=2204
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_up_flow_basis == "rpm"

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -2.2
        values["fanrpm"] = 1900
        await coordinator._async_fan_adapt_step(values)  # rising -> wait
        await coordinator._async_fan_adapt_step(values)  # settled -> judge
        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_q_voided_when_flow_basis_changes(self, coordinator):
        # fanrpm disappears between capture and comparison: the two q values
        # would use different bases (rpm vs percent), so q is dropped and the
        # BT15 criterion alone confirms.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(
            bt15=-2.7, compressormeasuredspeed=4483, fan_speed_2=65, fanrpm=2204
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -2.2
        values.pop("fanrpm", None)
        await coordinator._async_fan_adapt_step(values)  # rising -> wait
        await coordinator._async_fan_adapt_step(values)  # settled -> confirm
        # Confirmed on BT15 alone, then the still-below-band BT15 steps on
        # to 75 with the percent basis captured.
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 75
        )
        assert coordinator._fan_adapt_last_up_flow_basis == "pct"

    @pytest.mark.asyncio
    async def test_no_write_when_defrost_flag_is_string(self, coordinator):
        # Cloud payloads are not guaranteed to carry the flag as int/bool;
        # a string "1" must gate exactly like _count_defrosts reads it.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(bt15=-9.9, time_to_defrost="1")

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_step_up_during_post_defrost_settle_window(
        self, coordinator, monkeypatch
    ):
        # The flag fell at t=0; BT15's post-defrost dip is a cold-evaporator
        # transient, not starvation — the regulation holds the base for the
        # settle window and steps only once it has passed.
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        coordinator.data["values"].update(bt15=-7.5, time_to_defrost=1)
        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        now[0] += 60.0
        coordinator.data["values"].update(time_to_defrost=0, bt15=-7.5)
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 599.0
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 2.0
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_no_write_when_compressor_still(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(bt15=-9.9, compressormeasuredspeed=0)

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_short_compressor_stop_keeps_adapted_level_then_long_stop_restores(
        self, coordinator, monkeypatch
    ):
        # A defrost/restart stop shorter than FAN_STOP_RESTORE_SECONDS keeps
        # the adapted level (holding 69 has no effect while the compressor
        # stands); only a genuinely long stop rewrites the base once.
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        coordinator.data["values"].update(
            compressormeasuredspeed=0, fan_speed_2=80
        )

        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 600.0
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 400.0
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )

        # data now says 65 (optimistic update applied); a second tick writes
        # nothing more.
        coordinator.client.update_setting.reset_mock()
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_keeps_adapted_level_across_defrost_stop(
        self, coordinator, monkeypatch
    ):
        # Defrost flag on -> falls with the compressor still stopped ->
        # restart inside the settle window: the adapted level 80 is kept
        # throughout, no base restore and no regulation write.
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        values = coordinator.data["values"]
        values.update(fan_speed_2=80, bt15=-2.0, time_to_defrost=1)

        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 60.0
        values.update(time_to_defrost=0, compressormeasuredspeed=0, bt15=0.1)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 300.0
        values.update(compressormeasuredspeed=1500)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        # After the settle window the kept level is still 80: the next
        # regulated tick steps from it (65→70→75 climb is gone).
        now[0] += 400.0
        values.update(bt15=-2.0)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 85
        )



    @pytest.mark.asyncio
    async def test_ceiling_lowered_below_current_writes_down_next_poll(
        self, coordinator
    ):
        await coordinator.async_set_fan_adapt_enabled(True)
        await coordinator.async_set_fan_adapt_ceiling(75)
        coordinator.data["values"].update(fan_speed_2=85, bt15=0.0)

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 75
        )

    @pytest.mark.asyncio
    async def test_dhw_mode_regulates_too(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(
            hp_status=HP_STATUS_HOT_WATER, bt15=-9.3, compressormeasuredspeed=4800
        )

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_step_folds_write_into_inflight_values(self, coordinator):
        # The poll fetched fan_speed_2 before the step; the applied write
        # must land in that same dict, or the snapshot this poll publishes
        # would carry the pre-write value for a full interval.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)

        await coordinator._async_fan_adapt_step(values)

        assert values["fan_speed_2"] == 70

    @pytest.mark.asyncio
    async def test_disable_inside_stale_window_still_writes_base(self, coordinator):
        # After a step the published data can lag the register by one poll:
        # disabling then must not mistake the stale published base for the
        # register value. The last-written bookkeeping wins the comparison.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.reset_mock()
        # Simulate the stale published snapshot (pre-step value).
        coordinator.data["values"]["fan_speed_2"] = 65

        await coordinator.async_set_fan_adapt_enabled(False)

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )
        assert coordinator._fan_adapt_restore_pending is False

    @pytest.mark.asyncio
    async def test_bt14_drop_erases_the_step_effect(self, coordinator):
        # BT15 rises 0.5 K but BT14 falls 1.8 K: the air-side extraction
        # index flow × (BT14 − BT15) falls, so the step is not confirmed
        # and is reverted to the base.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-2.7, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -2.2
        values["bt14"] = 19.0
        # First tick: BT15 still rising -> wait, no judgement.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        # Settled: extraction fell -> not effective -> revert to 65.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_rising_bt15_waits_before_next_up_step(self, coordinator):
        # After a step, BT15 still climbing poll-to-poll must not trigger
        # another step even when the throttle has elapsed; once it settles
        # (not rising) the next step is allowed if still below the band.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-2.7, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -2.6  # +0.1 -> still rising
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        values["bt15"] = -2.4  # +0.2 -> rising; effect confirmed, tracker cleared
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_last_up_bt15 is None

        # Settled: same reading twice -> not rising -> next step allowed.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 75
        )

    @pytest.mark.asyncio
    async def test_ineffective_up_step_reverts_and_waits_for_deeper_bt15(
        self, coordinator
    ):
        # First step up at BT15 -9.9 applies; when BT15 barely moves by the
        # next eligible tick the step is reverted (70 -> 65) and the trial
        # level is kept so the retry waits for BT15 to fall 1 K below it.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_up_bt15 == -9.9

        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -9.8
        # First tick: +0.1 is still rising, so it waits instead of judging.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once()
        # Settled: same reading -> effect judged ineffective -> revert.
        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 65
        )
        assert coordinator._fan_adapt_last_up_bt15 == -9.9

        # Next tick: at base and not deeper enough -> no write, no oscillation.
        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        # Conditions deepened by >= 1 K: a fresh trial is allowed.
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -11.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_confirmed_effect_clears_tracker_so_later_decay_steps_up(
        self, coordinator
    ):
        # A step that worked (BT15 rose >= epsilon above the trial level)
        # must clear the tracker even without a write in the deadband —
        # otherwise a later decay would read as ineffective and block.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-1.1, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_up_bt15 == -1.1

        # Effect confirmed in the deadband (-0.5 >= -1.1 + 0.3): no write,
        # tracker cleared.
        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -0.5
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_last_up_bt15 is None

        # Later decay below -1 allows a fresh upward step to 75.
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -1.5
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 75
        )

    @pytest.mark.asyncio
    async def test_rpm_fall_holds_step_inconclusive_until_rpm_recovers(
        self, coordinator
    ):
        # The compressor falls > 50 rpm after the step: the BT15 rise is
        # confounded by lower load, so the step is neither confirmed nor
        # reverted — the tracker stays until the comparison is clean.
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-2.7, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_last_up_bt15 == -2.7
        assert coordinator._fan_adapt_last_up_rpm == 4483
        coordinator.client.update_setting.reset_mock()

        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = -2.4
        values["compressormeasuredspeed"] = 4400  # -83 rpm
        # First tick: BT15 still rising -> waits, updates prev.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        # Settled: rise qualifies but rpm fell -> inconclusive, hold.
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_last_up_bt15 == -2.7
        assert coordinator._fan_adapt_last_up_rpm == 4483

        # rpm recovers to the step level: the effect now confirms, tracker
        # clears and the next step to 75 is allowed.
        values["compressormeasuredspeed"] = 4483
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 75
        )
        assert coordinator._fan_adapt_last_up_bt15 == -2.4
        assert coordinator._fan_adapt_last_up_rpm == 4483

    @pytest.mark.asyncio
    async def test_numeric_selector_normal_regulates(self, coordinator):
        # The cloud `/values` payload returns fanspeedselector as the raw
        # integer 1 (Modbus maps it to "normal" in the client); it must
        # regulate the same way.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(
            bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65,
            fanspeedselector=1,
        )

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_non_qe_pump_is_inert_even_with_persisted_state(self, coordinator):
        # A persisted enabled store survives a reconfigure to another pump on
        # the same entry: on QG/QA BT15 is not extract air and the entities
        # are not created, so the tick must be inert too — and must not write
        # a pending base restore to the new pump.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._device = {"id": "dev1", "model": "QG-14"}
        coordinator.client.update_setting.reset_mock()
        coordinator.data["values"].update(bt15=-9.9, fan_speed_2=80)

        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

        coordinator._fan_adapt_restore_pending = True
        await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_downward_step_clears_effect_tracker(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_last_up_bt15 == -9.9

        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["bt15"] = 2.0
        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_with(
            "dev1", "fan_speed_2", 65
        )
        assert coordinator._fan_adapt_last_up_bt15 is None

    @pytest.mark.asyncio
    async def test_missing_bt15_restores_base_instead_of_freezing(self, coordinator):
        # A missing BT15 (entity disabled or register unanswered) must not
        # leave the fan holding the last adapted speed: restore the base.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].pop("bt15", None)
        coordinator.data["values"]["fan_speed_2"] = 80

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_selector_not_normal_restores_base(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(fanspeedselector="extra", fan_speed_2=80)

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )


class TestReviewFixes:
    """Regression tests for the pre-PR review findings."""

    @pytest.mark.asyncio
    async def test_first_poll_write_does_not_crash_on_missing_data(self, coordinator):
        # Persisted enabled state, first refresh: coordinator.data is still
        # None while the poll's fresh values carry a starved BT15. The write
        # must apply and bookkeep without the optimistic-update helper
        # dereferencing the missing data dict.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data = None
        values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)

        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_written_pct == 70

    @pytest.mark.asyncio
    async def test_no_poll_writes_without_write_access(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"].update(bt15=-9.9, compressormeasuredspeed=4483)
        with patch(
            "custom_components.qvantum.coordinator.write_access", return_value=False
        ):
            await coordinator._async_fan_adapt_step(coordinator.data["values"])
        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_disable_restore_is_retried_next_poll(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.data["values"]["fan_speed_2"] = 80
        coordinator.client.update_setting = AsyncMock(
            side_effect=[RuntimeError("boom"), {"status": "APPLIED"}]
        )

        await coordinator.async_set_fan_adapt_enabled(False)
        assert coordinator._fan_adapt_restore_pending is True

        await coordinator._async_fan_adapt_step(coordinator.data["values"])

        assert coordinator._fan_adapt_restore_pending is False
        assert coordinator.client.update_setting.await_count == 2


class TestGate:
    def test_qe_model_allowed(self, coordinator):
        assert coordinator.fan_adapt_allowed() is True

    def test_qg_model_never_allowed(self):
        coord = _make_coordinator(model="QG-14")
        assert coord.fan_adapt_allowed() is False

    def test_qa_model_never_allowed(self):
        coord = _make_coordinator(model="QA-15")
        assert coord.fan_adapt_allowed() is False

    def test_unknown_model_modbus_qe_values_allowed(self):
        coord = _make_coordinator(model=None)
        assert coord.fan_adapt_allowed() is True

    def test_unknown_model_with_brine_block_rejected(self):
        values = _values(ep10_compressor_rpm=2000)
        coord = _make_coordinator(values=values, model=None)
        assert coord.fan_adapt_allowed() is False


class TestPlatformSetup:
    """The gate decides entity creation on both platforms."""

    @pytest.mark.asyncio
    async def test_number_setup_creates_ceiling_only_when_allowed(self, hass):
        from homeassistant.helpers.device_registry import DeviceInfo

        from custom_components.qvantum import RuntimeData
        from custom_components.qvantum.number import (
            QvantumFanAdaptCeilingNumber,
            async_setup_entry,
        )

        coordinator = _make_coordinator()
        device = DeviceInfo(
            identifiers={("qvantum", "qvantum-dev1")},
            manufacturer="Qvantum",
            model="QE-6",
        )
        config_entry = MagicMock()
        config_entry.runtime_data = RuntimeData(
            coordinator=coordinator, device=device, client=coordinator.client
        )
        added = []
        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(
                hass, config_entry, lambda entities: added.extend(entities)
            )
        assert any(isinstance(e, QvantumFanAdaptCeilingNumber) for e in added)

        # A QG entry gets no ceiling number.
        qg_coordinator = _make_coordinator(model="QG-14")
        config_entry.runtime_data = RuntimeData(
            coordinator=qg_coordinator, device=device, client=qg_coordinator.client
        )
        added = []
        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(
                hass, config_entry, lambda entities: added.extend(entities)
            )
        assert not any(isinstance(e, QvantumFanAdaptCeilingNumber) for e in added)

    @pytest.mark.asyncio
    async def test_switch_setup_creates_fan_switch_only_when_allowed(self, hass):
        from homeassistant.helpers.device_registry import DeviceInfo

        from custom_components.qvantum import RuntimeData
        from custom_components.qvantum.switch import (
            QvantumFanAdaptSwitch,
            async_setup_entry,
        )

        coordinator = _make_coordinator()
        device = DeviceInfo(
            identifiers={("qvantum", "qvantum-dev1")},
            manufacturer="Qvantum",
            model="QE-6",
        )
        config_entry = MagicMock()
        config_entry.runtime_data = RuntimeData(
            coordinator=coordinator, device=device, client=coordinator.client
        )
        added = []
        with patch(
            "custom_components.qvantum.switch.finalize_platform_setup"
        ) as finalize:
            await async_setup_entry(
                hass, config_entry, lambda entities: added.extend(entities)
            )
        assert finalize.called
        assert any(isinstance(e, QvantumFanAdaptSwitch) for e in finalize.call_args[0][3])

        qg_coordinator = _make_coordinator(model="QG-14")
        config_entry.runtime_data = RuntimeData(
            coordinator=qg_coordinator, device=device, client=qg_coordinator.client
        )
        with patch(
            "custom_components.qvantum.switch.finalize_platform_setup"
        ) as finalize:
            await async_setup_entry(hass, config_entry, lambda entities: None)
        assert not any(
            isinstance(e, QvantumFanAdaptSwitch) for e in finalize.call_args[0][3]
        )


@pytest.mark.asyncio
async def test_failed_write_is_throttled_not_retried_every_poll(coordinator):
    # A rejected write (e.g. the cloud refusing fan_speed_2) must not be
    # retried on every poll: the attempt stamps the throttle.
    await coordinator.async_set_fan_adapt_enabled(True)
    coordinator.client.update_setting = AsyncMock(
        side_effect=RuntimeError("rejected")
    )
    values = _values(bt15=-9.9, compressormeasuredspeed=4483, fan_speed_2=65)

    await coordinator._async_fan_adapt_step(values)
    assert coordinator.client.update_setting.await_count == 1
    assert coordinator._fan_adapt_last_up_bt15 is None

    await coordinator._async_fan_adapt_step(values)
    assert coordinator.client.update_setting.await_count == 1


def _ff_model(pred_intercept=-14.5, base_pct=65):
    return {
        "base_pct": base_pct,
        "coef": {
            "intercept": pred_intercept,
            "rpm": -0.006,
            "bt14": 1.0,
            "outdoor": 0.0,
        },
        "n": 300,
        "days": 5,
        "residual_sd": 1.0,
        "r2": 0.9,
        "rpm_min": 800.0,
        "rpm_max": 4000.0,
        "bt14_min": 15.0,
        "bt14_max": 25.0,
        "outdoor_min": -15.0,
        "outdoor_max": 20.0,
        "fitted_at": time.time(),
    }


    @pytest.mark.asyncio
    async def test_dwell_returns_one_step_after_continuous_warm_band(
        self, coordinator, monkeypatch
    ):
        # BT15 sits above +0.5 °C continuously: after 15 min the elevated
        # level returns one step toward the base; before that it is held.
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        values = coordinator.data["values"]
        values.update(bt15=0.4, fan_speed_2=70, compressormeasuredspeed=1500)

        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 899.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 2.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_dwell_resets_on_edge(self, coordinator, monkeypatch):
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        values = coordinator.data["values"]
        values.update(bt15=0.4, fan_speed_2=70, compressormeasuredspeed=1500)
        await coordinator._async_fan_adapt_step(values)

        # Exactly at the edge resets the dwell; a new 900 s run is needed.
        now[0] += 500.0
        values["bt15"] = 0.3
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 500.0
        values["bt15"] = 0.4
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 500.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 401.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )



    @pytest.mark.asyncio
    async def test_long_hold_returns_one_step_inside_band(
        self, coordinator, monkeypatch
    ):
        # BT15 stays at +0.1 (inside the band, below the warm-band edge): after
        # 30 minutes above -0.5 the elevated level steps one level toward base
        # (the landing guard needs room for the 1.0 K low-rpm drop bound).
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        values = coordinator.data["values"]
        values.update(bt15=0.1, fan_speed_2=80, compressormeasuredspeed=1900)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_hold_return_since == 1000.0

        now[0] += 1799.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 2.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 75
        )
        # The dwell restarts after the write, so no second step here.
        assert coordinator._fan_adapt_hold_return_since is None

    @pytest.mark.asyncio
    async def test_long_hold_resets_below_edge(self, coordinator, monkeypatch):
        await coordinator.async_set_fan_adapt_enabled(True)
        now = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: now[0],
        )
        values = coordinator.data["values"]
        values.update(bt15=0.1, fan_speed_2=80, compressormeasuredspeed=1900)
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_hold_return_since == 1000.0

        now[0] += 1000.0
        values["bt15"] = -0.6
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_hold_return_since is None
        coordinator.client.update_setting.assert_not_awaited()

        now[0] += 1.0
        values["bt15"] = 0.1
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_hold_return_since == 2001.0
        # A full dwell from the restart is required.
        now[0] += 1799.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        now[0] += 2.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 75
        )


class TestFeedForward:
    @pytest.mark.asyncio
    async def test_feed_forward_steps_before_bt15_falls(self, coordinator):
        # The model predicts BT15 = -2.0 at the base for this load, so the
        # step is taken while measured BT15 is still inside the band.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        values = _values(
            bt15=0.4,
            compressormeasuredspeed=1500,
            fan_speed_2=65,
            bt1=2.8,
        )

        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_up_bt15 == 0.4
        assert coordinator._fan_adapt_model_last["action"] == "stepped"

    @pytest.mark.asyncio
    async def test_feed_forward_declines_futile_high_rpm_but_reactive_steps(
        self, coordinator
    ):
        # At 3100 rpm the model's step-effect prior says a 5 % step buys ~0 K,
        # so the feed-forward declines — the reactive loop still takes and
        # judges its own trial (the prior is not a gate on reactive steps).
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        values = _values(
            bt15=-5.0,
            compressormeasuredspeed=3100,
            fan_speed_2=65,
            bt1=2.8,
        )

        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_model_last["action"] == "stepped"

    @pytest.mark.asyncio
    async def test_feed_forward_ineffective_step_reverts_inside_band(
        self, coordinator
    ):
        # An FF step taken at BT15 +0.4 that does not lift BT15 reverts even
        # though BT15 never leaves the deadband.
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        values = _values(
            bt15=0.4,
            compressormeasuredspeed=1500,
            fan_speed_2=65,
            bt1=2.8,
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["fan_speed_2"] = 70

        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_feed_forward_does_not_rearm_after_band_down_step(
        self, coordinator
    ):
        # Measured BT15 at the high edge: the FF declines; after a band
        # down-step clears the tracker the next tick at BT15 > 1.0 must not
        # re-fire the FF (the oscillation the optimistic model would cause).
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        values = _values(
            bt15=1.2,
            compressormeasuredspeed=1500,
            fan_speed_2=70,
            bt1=2.8,
        )
        coordinator._fan_adapt_last_up_bt15 = 0.4
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )
        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["fan_speed_2"] = 65

        await coordinator._async_fan_adapt_step(values)

        coordinator.client.update_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_feed_forward_not_applied_in_dhw(self, coordinator):
        # The model is heating-only: a valid model must not step the fan
        # during DHW charging (the reactive loop stays in charge there).
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        values = _values(
            bt15=0.4,
            compressormeasuredspeed=1500,
            fan_speed_2=65,
            bt1=2.8,
            hp_status=HP_STATUS_HOT_WATER,
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()

        # Below the band the reactive loop still steps as before.
        values["bt15"] = -5.0
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )

    @pytest.mark.asyncio
    async def test_confirmed_trial_records_lift_once(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_store.async_save = AsyncMock()
        values = _values(bt15=-2.7, compressormeasuredspeed=1500, fan_speed_2=65)
        values.pop("bt14", None)  # BT14 missing: q comparison falls back to BT15
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 70
        )
        assert coordinator._fan_adapt_last_up_rpm == 1500.0
        assert coordinator._fan_adapt_last_up_pct == 65

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["fan_speed_2"] = 70
        values["bt15"] = -0.5  # rose 2.2 K above the trial level (in band)
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_step_trials == [[1500.0, 2.2]]
        assert coordinator._fan_adapt_last_up_bt15 is None
        coordinator._fan_adapt_store.async_save.assert_awaited()

        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_step_trials) == 1

    @pytest.mark.asyncio
    async def test_reverted_trial_records_zero_lift_once(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_store.async_save = AsyncMock()
        values = _values(bt15=-2.7, compressormeasuredspeed=1500, fan_speed_2=65)
        await coordinator._async_fan_adapt_step(values)
        assert coordinator._fan_adapt_last_up_bt15 == -2.7

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        values["fan_speed_2"] = 70
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_awaited_once_with(
            "dev1", "fan_speed_2", 65
        )
        assert coordinator._fan_adapt_step_trials == [[1500.0, 0.0]]
        assert coordinator._fan_adapt_last_up_bt15 == -2.7
        assert coordinator._fan_adapt_revert_recorded is True

        coordinator.client.update_setting.reset_mock()
        coordinator._fan_adapt_last_write_ts = time.monotonic() - 400
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert len(coordinator._fan_adapt_step_trials) == 1

    @pytest.mark.asyncio
    async def test_base_change_clears_step_trials(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_step_trials = [[1500.0, 0.4]]
        await coordinator.async_set_fan_adapt_enabled(False)
        coordinator.data["values"]["fan_speed_2"] = 60
        await coordinator.async_set_fan_adapt_enabled(True)
        assert coordinator._fan_adapt_step_trials == []
        assert coordinator.fan_adapt_base_pct == 60

    @pytest.mark.asyncio
    async def test_restore_drops_trials_without_matching_base(self, coordinator):
        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={
                "enabled": True,
                "base_pct": None,
                "ceiling_pct": 80,
                "step_trials": [[1500.0, 0.4]],
            }
        )
        await coordinator.async_restore_fan_adapt_state()
        assert coordinator._fan_adapt_step_trials == []

        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={
                "enabled": True,
                "base_pct": 65,
                "ceiling_pct": 80,
                "step_trials": [[1500.0, 0.4]],
            }
        )
        await coordinator.async_restore_fan_adapt_state()
        assert coordinator._fan_adapt_step_trials == [[1500.0, 0.4]]

    @pytest.mark.asyncio
    async def test_feed_forward_uses_learned_step_estimate(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        coordinator._fan_adapt_step_trials = [
            [1500.0, 0.05],
            [1520.0, 0.06],
            [1480.0, 0.04],
        ]
        values = _values(
            bt15=0.4,
            compressormeasuredspeed=1500,
            fan_speed_2=65,
            bt1=2.8,
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator.client.update_setting.assert_not_awaited()
        assert coordinator._fan_adapt_step_effect_info["source"] == "learned"
        assert coordinator._fan_adapt_step_effect_info["estimate_c"] == 0.05

    @pytest.mark.asyncio
    async def test_self_calibration_summary_for_export(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        summary = coordinator.fan_adapt_self_calibration_summary()
        assert summary == {
            "step_effect": {"source": None, "trials_n": 0, "estimate_c": None},
            "rpm_guard": {"from_model": False, "max_rpm_delta": 50.0},
        }
        coordinator._fan_adapt_step_trials = [[1500.0, 0.5], [1520.0, 0.6]]
        coordinator._fan_adapt_step_effect_info = {
            "source": "learned",
            "estimate_c": 0.55,
            "rpm": 1510.0,
        }
        summary = coordinator.fan_adapt_self_calibration_summary()
        assert summary["step_effect"] == {
            "source": "learned",
            "trials_n": 2,
            "estimate_c": 0.55,
        }
        assert summary["rpm_guard"] == {
            "from_model": False,
            "max_rpm_delta": 50.0,
        }
        coordinator._fan_adapt_model = _ff_model()
        summary = coordinator.fan_adapt_self_calibration_summary()
        assert summary["rpm_guard"]["from_model"] is True
        assert summary["rpm_guard"]["max_rpm_delta"] == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_model_samples_collected_only_at_base_in_heating(
        self, coordinator
    ):
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(
            bt15=0.0,
            compressormeasuredspeed=1500,
            fan_speed_2=65,
            bt1=2.8,
        )
        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_samples) == 1

        # DHW charging has a different relation: not sampled.
        values["hp_status"] = HP_STATUS_HOT_WATER
        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_samples) == 1

        # An adapted fan is not the base: not sampled either.
        values["hp_status"] = HP_STATUS_HEATING
        values["fan_speed_2"] = 70
        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_samples) == 1

    @pytest.mark.asyncio
    async def test_samples_spaced_by_wall_time_not_by_poll(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        values = _values(
            bt15=0.0, compressormeasuredspeed=1500, fan_speed_2=65, bt1=2.8
        )
        await coordinator._async_fan_adapt_step(values)
        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_samples) == 1

        # An old enough last sample allows the next one.
        coordinator._fan_adapt_samples[0][0] -= 200.0
        await coordinator._async_fan_adapt_step(values)
        assert len(coordinator._fan_adapt_samples) == 2

    @pytest.mark.asyncio
    async def test_model_restore_drops_stale_base(self, coordinator):
        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={
                "enabled": True,
                "base_pct": 65,
                "ceiling_pct": 80,
                "model": _ff_model(base_pct=60),
                "samples": [[1.0, 0.0, 1500.0, 20.0, 2.0]],
            }
        )
        await coordinator.async_restore_fan_adapt_state()
        assert coordinator._fan_adapt_model is None
        # Samples survive when the restored base matches (collection resumes).
        assert len(coordinator._fan_adapt_samples) == 1

        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={
                "enabled": True,
                "base_pct": 65,
                "ceiling_pct": 80,
                "model": _ff_model(base_pct=65),
                "samples": [[1.0, 0.0, 1500.0, 20.0, 2.0]],
            }
        )
        await coordinator.async_restore_fan_adapt_state()
        assert coordinator._fan_adapt_model is not None
        assert len(coordinator._fan_adapt_samples) == 1

    @pytest.mark.asyncio
    async def test_model_restore_keeps_samples_without_model(self, coordinator):
        # A restart during the initial collection resumes it instead of
        # blanking the samples.
        coordinator._fan_adapt_store.async_load = AsyncMock(
            return_value={
                "enabled": True,
                "base_pct": 65,
                "ceiling_pct": 80,
                "model": None,
                "samples": [[1.0, 0.0, 1500.0, 20.0, 2.0]],
            }
        )
        await coordinator.async_restore_fan_adapt_state()
        assert coordinator._fan_adapt_model is None
        assert len(coordinator._fan_adapt_samples) == 1

    @pytest.mark.asyncio
    async def test_samples_persisted_on_a_cadence_during_collection(
        self, coordinator
    ):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_samples = [
            [1.0 + i, 0.0, 1500.0, 20.0, 2.0] for i in range(49)
        ]
        coordinator._fan_adapt_model_new_samples = 49
        coordinator._fan_adapt_store.async_save = AsyncMock()
        values = _values(
            bt15=0.0, compressormeasuredspeed=1500, fan_speed_2=65, bt1=2.8
        )
        await coordinator._async_fan_adapt_step(values)
        coordinator._fan_adapt_store.async_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_fan_adapt_store_migrates_v1_without_losing_state(coordinator):
    # A Store version bump without a migrate function raises
    # NotImplementedError on load (hit live 2026-12-30): the store is v2 with
    # a no-op migration, so v1 data (no model/samples) loads unchanged.
    store = coordinator._fan_adapt_store
    assert store.version == 2
    data = {
        "enabled": True,
        "base_pct": 65,
        "ceiling_pct": 80,
        "restore_pending": False,
    }
    assert await store._async_migrate_func(1, 1, data) == data


class TestFanAdaptSwitchAttributes:
    @pytest.mark.asyncio
    async def test_switch_exposes_model_and_self_calibration_state(
        self, coordinator
    ):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator._fan_adapt_model = _ff_model()
        coordinator._fan_adapt_step_trials = [[1500.0, 0.5], [1520.0, 0.6]]
        coordinator._fan_adapt_step_effect_info = {
            "source": "learned",
            "estimate_c": 0.55,
            "rpm": 1510.0,
        }
        entity = QvantumFanAdaptSwitch(
            coordinator,
            DeviceInfo(
                identifiers={("qvantum", "qvantum-test")},
                manufacturer="Qvantum",
                model="QE-6",
            ),
        )
        attrs = entity.extra_state_attributes
        assert attrs["base_pct"] == 65
        assert attrs["ceiling_pct"] == 90
        assert attrs["model"] == {
            "valid": True,
            "n": 300,
            "residual_sd": 1.0,
            "r2": 0.9,
        }
        assert attrs["step_effect"] == {
            "source": "learned",
            "trials_n": 2,
            "estimate_c": 0.55,
        }
        assert attrs["rpm_guard"]["from_model"] is True
        assert attrs["rpm_guard"]["max_rpm_delta"] == pytest.approx(50.0)
        assert attrs["duty"] == {"active_min_24h": 0.0, "above_base_min_24h": 0.0}
        assert attrs["vent"] == {
            "flow_l_s": None,
            "vent_w_per_k": None,
            "delta_k": None,
            "coverage_h": None,
        }


class TestVentAndDuty:
    @pytest.mark.asyncio
    async def test_vent_estimate_from_steady_heating_polls(
        self, coordinator, monkeypatch
    ):
        now = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            lambda: now[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: now[0].timestamp(),
        )
        values = _values(
            bt14=20.8,
            bt15=0.8,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
            heatingenergy=10.0,
            compressorenergy=5.0,
        )
        coordinator._calculate_vent_estimate(values)
        assert coordinator.fan_adapt_vent_summary()["flow_m3h"] is None
        for _ in range(30):
            now[0] += timedelta(seconds=60)
            values["heatingenergy"] += 0.02  # 1200 W thermal
            values["compressorenergy"] += 0.01  # 600 W compressor
            coordinator._calculate_vent_estimate(values)
        summary = coordinator.fan_adapt_vent_summary()
        assert summary["coverage_h"] == pytest.approx(0.5)
        assert summary["delta_k"] == pytest.approx(20.0)
        # Residual 600 W over 20 K at rho*cp 1206 -> 89.55 m3/h, 30 W/K.
        assert summary["flow_m3h"] == pytest.approx(89.55, rel=1e-3)
        assert summary["vent_w_per_k"] == pytest.approx(30.0, rel=1e-3)

    @pytest.mark.asyncio
    async def test_vent_estimate_rejects_ineligible_polls(
        self, coordinator, monkeypatch
    ):
        now = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            lambda: now[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: now[0].timestamp(),
        )
        cases = [
            {"hp_status": HP_STATUS_HOT_WATER},
            {"hp_status": HP_STATUS_HEATING, "additiondemand": 1},
            {"hp_status": HP_STATUS_HEATING, "compressormeasuredspeed": 0},
            {"hp_status": HP_STATUS_HEATING, "bt14": 0.0, "bt15": 0.5},
        ]
        for case in cases:
            values = _values(
                bt14=20.8,
                bt15=0.8,
                compressormeasuredspeed=1500,
                hp_status=HP_STATUS_HEATING,
                heatingenergy=10.0,
                compressorenergy=5.0,
            )
            values.update(case)
            coordinator._calculate_vent_estimate(values)
            for _ in range(3):
                now[0] += timedelta(seconds=60)
                values["heatingenergy"] += 0.02
                values["compressorenergy"] += 0.01
                coordinator._calculate_vent_estimate(values)
            assert coordinator.fan_adapt_vent_summary()["flow_m3h"] is None
        # QG water temperatures are not an air-side balance.
        coordinator._device = {"id": "dev1", "model": "QG-14"}
        values = _values(
            bt14=20.8,
            bt15=0.8,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
            heatingenergy=10.0,
            compressorenergy=5.0,
        )
        coordinator._calculate_vent_estimate(values)
        now[0] += timedelta(seconds=60)
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        assert coordinator.fan_adapt_vent_summary()["flow_m3h"] is None

    @pytest.mark.asyncio
    async def test_duty_accumulates_and_survives_restore(
        self, coordinator, monkeypatch
    ):
        await coordinator.async_set_fan_adapt_enabled(True)
        mono = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: mono[0],
        )
        fixed_now = time.time()
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: fixed_now,
        )
        values = _values(
            bt15=0.5,
            fan_speed_2=70,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
        )
        await coordinator._async_fan_adapt_step(values)
        assert coordinator.fan_adapt_duty_summary() == {
            "active_min_24h": 0.0,
            "above_base_min_24h": 0.0,
        }
        mono[0] += 60.0
        await coordinator._async_fan_adapt_step(values)
        assert coordinator.fan_adapt_duty_summary() == {
            "active_min_24h": 1.0,
            "above_base_min_24h": 1.0,
        }
        mono[0] += 60.0
        values["fan_speed_2"] = 65
        await coordinator._async_fan_adapt_step(values)
        summary = coordinator.fan_adapt_duty_summary()
        assert summary == {
            "active_min_24h": 2.0,
            "above_base_min_24h": 1.0,
        }
        restored = _make_coordinator()
        restored._restore_fan_adapt_duty(coordinator._fan_adapt_duty_rows())
        assert restored.fan_adapt_duty_summary() == summary

    @pytest.mark.asyncio
    async def test_duty_not_booked_through_defrost(self, coordinator, monkeypatch):
        await coordinator.async_set_fan_adapt_enabled(True)
        mono = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.monotonic",
            lambda: mono[0],
        )
        fixed_now = time.time()
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: fixed_now,
        )
        values = _values(
            bt15=0.5,
            fan_speed_2=70,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
            time_to_defrost=0,
        )
        await coordinator._async_fan_adapt_step(values)
        mono[0] += 60.0
        values["time_to_defrost"] = 1
        await coordinator._async_fan_adapt_step(values)
        mono[0] += 60.0
        values["time_to_defrost"] = 0
        await coordinator._async_fan_adapt_step(values)
        assert coordinator.fan_adapt_duty_summary() == {
            "active_min_24h": 0.0,
            "above_base_min_24h": 0.0,
        }

    @pytest.mark.asyncio
    async def test_cop_snapshot_persists_vent_and_duty_and_restores(
        self, coordinator
    ):
        now_ts = time.time()
        hour = int(now_ts // 3600) * 3600
        coordinator._fan_adapt_duty = {hour: [120.0, 60.0]}
        coordinator._vent_balance.add(
            now_ts=now_ts,
            elapsed_s=60.0,
            residual_kwh=0.01,
            delta_k=20.0,
        )
        coordinator._cop_store.async_save = AsyncMock()
        coordinator._last_cop_persist_at = -1e9
        await coordinator._persist_cop_state()
        payload = coordinator._cop_store.async_save.call_args[0][0]
        assert payload["fan_adapt_duty"] == [[float(hour), 120.0, 60.0]]
        assert "vent_balance_window" in payload
        restored = _make_coordinator()
        restored._cop_store.async_load = AsyncMock(return_value=payload)
        await restored.async_restore_cop_state()
        assert restored._fan_adapt_duty_rows() == [[float(hour), 120.0, 60.0]]
        assert restored._vent_balance.buckets


    @pytest.mark.asyncio
    async def test_vent_balance_accumulates_signed_counter_steps(
        self, coordinator, monkeypatch
    ):
        now = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            lambda: now[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: now[0].timestamp(),
        )
        values = _values(
            bt14=20.8,
            bt15=0.8,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
            heatingenergy=10.0,
            compressorenergy=5.0,
        )
        coordinator._calculate_vent_estimate(values)
        # Alternate the 0.1 kWh counters: a heating-only step gives a positive
        # residual, the next compressor-only step a negative one. Dropping the
        # negative polls would double the mean residual.
        for i in range(60):
            now[0] += timedelta(seconds=60)
            if i % 2 == 0:
                values["heatingenergy"] += 0.03
            else:
                values["compressorenergy"] += 0.01
            coordinator._calculate_vent_estimate(values)
        summary = coordinator.fan_adapt_vent_summary()
        # Net +0.02 kWh over 120 s = 600 W mean residual, 20 K drop -> 89.55 m3/h.
        assert summary["flow_m3h"] == pytest.approx(89.55, rel=1e-3)
        assert summary["vent_w_per_k"] == pytest.approx(30.0, rel=1e-3)

    @pytest.mark.asyncio
    async def test_vent_balance_does_not_book_skipped_poll(
        self, coordinator, monkeypatch
    ):
        now = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            lambda: now[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: now[0].timestamp(),
        )
        values = _values(
            bt14=20.8,
            bt15=0.8,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_HEATING,
            heatingenergy=10.0,
            compressorenergy=5.0,
        )
        coordinator._calculate_vent_estimate(values)
        for _ in range(30):
            now[0] += timedelta(seconds=60)
            values["heatingenergy"] += 0.02
            values["compressorenergy"] += 0.01
            coordinator._calculate_vent_estimate(values)
        before = coordinator._vent_balance.coverage_seconds(now[0].timestamp())
        assert before == pytest.approx(1800.0)
        # One ineligible poll breaks the consecutive chain.
        now[0] += timedelta(seconds=60)
        values["hp_status"] = HP_STATUS_HOT_WATER
        coordinator._calculate_vent_estimate(values)
        # The next eligible poll must not book the skipped interval.
        now[0] += timedelta(seconds=60)
        values["hp_status"] = HP_STATUS_HEATING
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        assert coordinator._vent_balance.coverage_seconds(
            now[0].timestamp()
        ) == pytest.approx(before)

    @pytest.mark.asyncio
    async def test_vent_settle_tracked_with_adaptive_fan_disabled(
        self, coordinator, monkeypatch
    ):
        now = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
        mono = [1000.0]
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            lambda: now[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.calculations.time.monotonic",
            lambda: mono[0],
        )
        monkeypatch.setattr(
            "custom_components.qvantum.coordinator.time.time",
            lambda: now[0].timestamp(),
        )
        values = _values(
            bt14=20.8,
            bt15=0.8,
            compressormeasuredspeed=1500,
            hp_status=HP_STATUS_DEFROSTING,
            heatingenergy=10.0,
            compressorenergy=5.0,
        )
        assert coordinator.fan_adapt_enabled is False
        coordinator._calculate_vent_estimate(values)
        # Flag falls at mono=1000; the 10-minute settle must block booking.
        values["hp_status"] = HP_STATUS_HEATING
        now[0] += timedelta(seconds=60)
        mono[0] += 60.0
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        assert coordinator._vent_balance.buckets == {}
        now[0] += timedelta(seconds=60)
        mono[0] += 60.0
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        assert coordinator._vent_balance.buckets == {}
        # After the settle window an eligible pair books again.
        now[0] += timedelta(seconds=700)
        mono[0] += 700.0
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        now[0] += timedelta(seconds=60)
        mono[0] += 60.0
        values["heatingenergy"] += 0.02
        values["compressorenergy"] += 0.01
        coordinator._calculate_vent_estimate(values)
        assert coordinator._vent_balance.buckets


    @pytest.mark.asyncio
    async def test_switch_exposes_duty_and_vent_in_l_s(self, coordinator):
        await coordinator.async_set_fan_adapt_enabled(True)
        coordinator.fan_adapt_vent_summary = lambda: {
            "flow_m3h": 192.3,
            "vent_w_per_k": 64.4,
            "delta_k": 26.6,
            "coverage_h": 0.99,
        }
        coordinator.fan_adapt_duty_summary = lambda: {
            "active_min_24h": 265.1,
            "above_base_min_24h": 183.0,
        }
        entity = QvantumFanAdaptSwitch(
            coordinator,
            DeviceInfo(
                identifiers={("qvantum", "qvantum-test")},
                manufacturer="Qvantum",
                model="QE-6",
            ),
        )
        attrs = entity.extra_state_attributes
        assert attrs["duty"] == {
            "active_min_24h": 265.1,
            "above_base_min_24h": 183.0,
        }
        assert attrs["vent"] == {
            "flow_l_s": pytest.approx(53.4),
            "vent_w_per_k": 64.4,
            "delta_k": 26.6,
            "coverage_h": 0.99,
        }
