"""Repair flows.

Three issues are fixable, and all are two-choice menus so answering is a single
click: the telemetry consent question ("Bidra" / "Nej tack"), the invitation
to activate a ready adaptive curve ("Activate" / "Not now") and the invitation
to switch on an identified wind term ("Turn on" / "Not now"). The last two
exist because both write to the pump (or change what it is written with) and
the integration never turns either on by itself — the user has no other way to
know the evidence is there.
"""

from __future__ import annotations

import logging

from homeassistant import data_entry_flow
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .telemetry import async_set_consent, entry_id_from_issue_id

_LOGGER = logging.getLogger(__name__)

#: Prefix of the "the curve is ready" issue id; the entry id follows it.
CURVE_READY_PREFIX = "curve_ready_"
#: Prefix of the "the wind term is identifiable" issue id.
CURVE_WIND_PREFIX = "curve_wind_"


class TelemetryConsentFlow(RepairsFlow):
    """Ask for the anonymous-summary opt-in."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Offer the two answers; either one closes the issue."""
        return self.async_show_menu(step_id="init", menu_options=["grant", "decline"])

    async def async_step_grant(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Record a grant and create the local installation token."""
        await async_set_consent(self.hass, self._entry_id, True)
        _LOGGER.info("Anonymous summary sharing enabled for %s", self._entry_id)
        return self.async_create_entry(title="", data={})

    async def async_step_decline(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Record a refusal; the question is not asked again."""
        await async_set_consent(self.hass, self._entry_id, False)
        return self.async_create_entry(title="", data={})


class _CurveEntryFlow(RepairsFlow):
    """Shared lookup of the curve coordinator for an entry-scoped issue."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    def _curve(self):
        """The curve coordinator for this entry, or ``None``."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id != self._entry_id:
                continue
            runtime = getattr(entry, "runtime_data", None)
            return getattr(runtime, "curve_coordinator", None)
        return None


class CurveReadyFlow(_CurveEntryFlow):
    """Offer to activate the adaptive curve, or leave it in shadow."""

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Offer the two answers, with the numbers the gate used.

        A marginal pass (median 1.44 against 1.5) is not the same decision as a
        comfortable one, so the figures travel with the question.
        """
        curve = self._curve()
        snapshot = getattr(curve, "data", None)
        placeholders = {
            "median": f"{getattr(snapshot, 'median_abs_c', 0.0) or 0.0:.2f}",
            "p95": f"{getattr(snapshot, 'p95_abs_c', 0.0) or 0.0:.2f}",
            "hours": f"{getattr(snapshot, 'baseline_learned_hours', 0) or 0}",
        }
        return self.async_show_menu(
            step_id="init",
            menu_options=["activate", "decline"],
            description_placeholders=placeholders,
        )

    async def async_step_activate(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Turn the curve on — the same call the switch makes."""
        curve = self._curve()
        if curve is None:
            return self.async_abort(reason="not_loaded")
        await curve.async_set_control_mode("active")
        _LOGGER.info("Adaptive curve activated from the repair flow")
        return self.async_create_entry(title="", data={})

    async def async_step_decline(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Remember the answer so the question is not repeated this streak."""
        curve = self._curve()
        if curve is not None:
            curve.async_decline_ready_issue()
        return self.async_create_entry(title="", data={})


class CurveWindFlow(_CurveEntryFlow):
    """Offer to switch on the wind term when its coefficient is usable.

    The term is off by default — a heuristic whose local fit is blended with
    the fleet prior — and stays the user's choice. The flow carries the
    numbers the invitation rests on: the applied relative coefficient and the
    cold, windy hours and days behind it.
    """

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Offer the two answers, with the numbers the fit rests on."""
        curve = self._curve()
        snapshot = getattr(curve, "data", None)
        daily = getattr(snapshot, "daily_model", None)
        relative = getattr(snapshot, "wind_relative_per_ms", None)
        placeholders = {
            "wind": (
                f"{relative * 100.0:.2f}"
                if isinstance(relative, (int, float))
                else "—"
            ),
            "hours": f"{getattr(daily, 'wind_cold_hours', 0) or 0}",
            "days": f"{getattr(daily, 'wind_evidence_days', 0) or 0}",
        }
        return self.async_show_menu(
            step_id="init",
            menu_options=["enable", "decline"],
            description_placeholders=placeholders,
        )

    async def async_step_enable(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Turn the wind term on — the same setting the options box makes."""
        curve = self._curve()
        if curve is None:
            return self.async_abort(reason="not_loaded")
        await curve.async_set_terms(wind=True)
        _LOGGER.info("Wind term enabled from the repair flow")
        return self.async_create_entry(title="", data={})

    async def async_step_decline(
        self, user_input: dict | None = None
    ) -> data_entry_flow.FlowResult:
        """Remember the answer until the wind evidence lapses."""
        curve = self._curve()
        if curve is not None:
            curve.async_decline_wind_issue()
        return self.async_create_entry(title="", data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict | None
) -> RepairsFlow:
    """Create the flow for a fixable issue."""
    # The curve-ready id carries the entry id after its own prefix; the
    # telemetry helper only knows the consent prefix.
    if issue_id.startswith(CURVE_READY_PREFIX):
        entry_id = issue_id[len(CURVE_READY_PREFIX) :] or None
        if entry_id is None:
            raise ValueError(f"unknown repair issue: {issue_id!r}")
        return CurveReadyFlow(entry_id)
    if issue_id.startswith(CURVE_WIND_PREFIX):
        entry_id = issue_id[len(CURVE_WIND_PREFIX) :] or None
        if entry_id is None:
            raise ValueError(f"unknown repair issue: {issue_id!r}")
        return CurveWindFlow(entry_id)
    entry_id = entry_id_from_issue_id(issue_id)
    if entry_id is None:
        raise ValueError(f"unknown repair issue: {issue_id!r}")
    return TelemetryConsentFlow(entry_id)
