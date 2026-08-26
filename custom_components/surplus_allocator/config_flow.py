"""Config, options and subentry flows.

The whole configuration is done from the UI and nothing is read from YAML, so
these forms are the only description of a site the integration will ever have.
Two consequences shape the code below.

First, the same schema builder serves the initial form and the one used to come
back and change it. A field added to one and forgotten in the other is the
classic way a setting becomes impossible to correct without deleting the entry
-- and deleting the entry here means losing every load, its history and its
learned power.

Second, the only contact point with the companion `mining_economics`
integration is one optional `EntitySelector` per load. No import, no shared
domain, no assumption that it is installed: the field takes any sensor
publishing a break-even price in EUR/kWh, whether that comes from a mining
profitability model, a template, or a number typed into an `input_number`.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ADD_DEBOUNCE,
    CONF_ALLOW_DEEP_OFF,
    CONF_SHED_IS_SHUTDOWN,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_CONTROL_FROM,
    CONF_CONTROL_INTERVAL,
    CONF_CONTROL_UNTIL,
    CONF_EXPORT_ENTITY,
    CONF_EXTERNAL_ENTITY,
    CONF_GATE_ENTITY,
    CONF_GRID_CONVENTION,
    CONF_GRID_ENTITY,
    CONF_GRID_SETPOINT,
    CONF_LEARNED_POWER,
    CONF_MIN_OFF_MINUTES,
    CONF_MIN_ON_MINUTES,
    CONF_NOMINAL_POWER,
    CONF_POWER_ENTITY,
    CONF_POWER_LIMIT_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PRIORITY,
    CONF_PV_ENTITIES,
    CONF_RUN_OFF_BUTTON,
    CONF_RUN_ON_BUTTON,
    CONF_RUN_SWITCH,
    CONF_SHED_DEBOUNCE,
    CONF_SHED_THRESHOLD,
    CONF_SMOOTHING,
    CONF_STOP_BUTTON,
    CONF_VALUE_ENTITY,
    CONF_WAKE_BUTTON,
    CONF_WARMUP_SECONDS,
    DEFAULT_ADD_DEBOUNCE,
    DEFAULT_BATTERY_MIN_SOC,
    DEFAULT_CONTROL_INTERVAL,
    DEFAULT_GRID_SETPOINT,
    DEFAULT_MIN_OFF_MINUTES,
    DEFAULT_MIN_ON_MINUTES,
    DEFAULT_NOMINAL_POWER,
    DEFAULT_PRIORITY,
    DEFAULT_SHED_DEBOUNCE,
    DEFAULT_SHED_THRESHOLD,
    DEFAULT_SMOOTHING,
    DEFAULT_WARMUP_SECONDS,
    DOMAIN,
    GRID_CONVENTIONS,
    GRID_SIGNED,
    MIN_CONTROL_INTERVAL,
    SUBENTRY_TYPE_LOAD,
)

DEFAULT_TITLE = "Surplus allocator"

# Domains offered per field. Narrow enough to keep the picker usable, wide
# enough not to exclude a legitimate setup: a "run switch" is just as likely to
# be an `input_boolean` used for testing as a real `switch`.
_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["sensor", "input_number", "number"])
)
_SENSOR_MULTI = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain=["sensor", "input_number", "number"], multiple=True
    )
)
_SWITCH = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["switch", "input_boolean", "light", "fan"])
)
_BUTTON = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["button", "input_button", "scene", "script"])
)
_NUMBER = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["number", "input_number"])
)
_GATE = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain=[
            "binary_sensor",
            "input_boolean",
            "switch",
            "person",
            "device_tracker",
            "schedule",
            "calendar",
            "sensor",
        ]
    )
)
_EXTERNAL = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain=[
            "sensor",
            "binary_sensor",
            "switch",
            "input_boolean",
            "number",
            "input_number",
        ]
    )
)
_TIME = selector.TimeSelector()
_BOOL = selector.BooleanSelector()


def _watts(minimum: float = 0.0, maximum: float = 50000.0) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            unit_of_measurement="W",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _count(minimum: int, maximum: int) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum, max=maximum, step=1, mode=selector.NumberSelectorMode.BOX
        )
    )


def _minutes(maximum: int = 1440) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0,
            max=maximum,
            step=1,
            unit_of_measurement="min",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _suggest(key: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """Pre-fill a field without making it required.

    `suggested_value` rather than `default`: a field with a default comes back
    filled in even when the user clears it, which would make an optional entity
    impossible to remove once chosen. With a suggestion, clearing the box
    really does clear the setting.
    """
    value = defaults.get(key)
    if value in (None, ""):
        return {}
    return {"suggested_value": value}


def _hub_schema(defaults: dict[str, Any], *, with_name: bool) -> vol.Schema:
    """The site's form, shared by the initial flow and the options flow."""
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME, default=DEFAULT_TITLE)] = str

    fields.update(
        {
            vol.Required(
                CONF_GRID_ENTITY, description=_suggest(CONF_GRID_ENTITY, defaults)
            ): _SENSOR,
            vol.Required(
                CONF_GRID_CONVENTION,
                default=defaults.get(CONF_GRID_CONVENTION, GRID_SIGNED),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=GRID_CONVENTIONS,
                    translation_key="grid_convention",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_EXPORT_ENTITY, description=_suggest(CONF_EXPORT_ENTITY, defaults)
            ): _SENSOR,
            vol.Optional(
                CONF_PV_ENTITIES, description=_suggest(CONF_PV_ENTITIES, defaults)
            ): _SENSOR_MULTI,
            vol.Optional(
                CONF_BATTERY_SOC_ENTITY,
                description=_suggest(CONF_BATTERY_SOC_ENTITY, defaults),
            ): _SENSOR,
            vol.Optional(
                CONF_BATTERY_POWER_ENTITY,
                description=_suggest(CONF_BATTERY_POWER_ENTITY, defaults),
            ): _SENSOR,
            vol.Optional(
                CONF_BATTERY_MIN_SOC,
                default=defaults.get(CONF_BATTERY_MIN_SOC, DEFAULT_BATTERY_MIN_SOC),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_GRID_SETPOINT,
                default=defaults.get(CONF_GRID_SETPOINT, DEFAULT_GRID_SETPOINT),
            ): _watts(0, 5000),
            vol.Optional(
                CONF_SHED_THRESHOLD,
                default=defaults.get(CONF_SHED_THRESHOLD, DEFAULT_SHED_THRESHOLD),
            ): _watts(0, 10000),
            vol.Optional(
                CONF_ADD_DEBOUNCE,
                default=defaults.get(CONF_ADD_DEBOUNCE, DEFAULT_ADD_DEBOUNCE),
            ): _count(1, 60),
            vol.Optional(
                CONF_SHED_DEBOUNCE,
                default=defaults.get(CONF_SHED_DEBOUNCE, DEFAULT_SHED_DEBOUNCE),
            ): _count(1, 60),
            vol.Optional(
                CONF_SMOOTHING, default=defaults.get(CONF_SMOOTHING, DEFAULT_SMOOTHING)
            ): _count(1, 30),
            vol.Optional(
                CONF_CONTROL_INTERVAL,
                default=defaults.get(CONF_CONTROL_INTERVAL, DEFAULT_CONTROL_INTERVAL),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_CONTROL_INTERVAL,
                    max=3600,
                    step=1,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_PRICE_ENTITY, description=_suggest(CONF_PRICE_ENTITY, defaults)
            ): _SENSOR,
        }
    )
    return vol.Schema(fields)


def _load_schema(defaults: dict[str, Any]) -> vol.Schema:
    """One load's form, shared by adding and reconfiguring.

    Note what is *not* offered: an "outlet switch" or "relay" field. Cutting
    mains to a machine is not a way to stop it -- it is an unclean shutdown,
    and it also takes Wake-on-LAN away, since a network card cannot listen for
    a magic packet without standby power. The deep lever is therefore a clean
    shutdown button plus a wake button, and the README says so at length. A
    Shelly in front of a miner belongs in `power_entity`, as a wattmeter.
    """
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, vol.UNDEFINED)): str,
            vol.Optional(
                CONF_RUN_SWITCH, description=_suggest(CONF_RUN_SWITCH, defaults)
            ): _SWITCH,
            vol.Optional(
                CONF_RUN_ON_BUTTON, description=_suggest(CONF_RUN_ON_BUTTON, defaults)
            ): _BUTTON,
            vol.Optional(
                CONF_RUN_OFF_BUTTON, description=_suggest(CONF_RUN_OFF_BUTTON, defaults)
            ): _BUTTON,
            vol.Optional(
                CONF_STOP_BUTTON, description=_suggest(CONF_STOP_BUTTON, defaults)
            ): _BUTTON,
            vol.Optional(
                CONF_WAKE_BUTTON, description=_suggest(CONF_WAKE_BUTTON, defaults)
            ): _BUTTON,
            vol.Optional(
                CONF_POWER_LIMIT_ENTITY,
                description=_suggest(CONF_POWER_LIMIT_ENTITY, defaults),
            ): _NUMBER,
            vol.Optional(
                CONF_POWER_ENTITY, description=_suggest(CONF_POWER_ENTITY, defaults)
            ): _SENSOR,
            vol.Optional(
                CONF_NOMINAL_POWER,
                default=defaults.get(CONF_NOMINAL_POWER, DEFAULT_NOMINAL_POWER),
            ): _watts(0, 50000),
            vol.Optional(
                CONF_GATE_ENTITY, description=_suggest(CONF_GATE_ENTITY, defaults)
            ): _GATE,
            vol.Optional(
                CONF_PRIORITY, default=defaults.get(CONF_PRIORITY, DEFAULT_PRIORITY)
            ): _count(0, 1000),
            vol.Optional(
                CONF_VALUE_ENTITY, description=_suggest(CONF_VALUE_ENTITY, defaults)
            ): _SENSOR,
            vol.Optional(
                CONF_EXTERNAL_ENTITY,
                description=_suggest(CONF_EXTERNAL_ENTITY, defaults),
            ): _EXTERNAL,
            vol.Optional(
                CONF_MIN_ON_MINUTES,
                default=defaults.get(CONF_MIN_ON_MINUTES, DEFAULT_MIN_ON_MINUTES),
            ): _minutes(),
            vol.Optional(
                CONF_MIN_OFF_MINUTES,
                default=defaults.get(CONF_MIN_OFF_MINUTES, DEFAULT_MIN_OFF_MINUTES),
            ): _minutes(),
            vol.Optional(
                CONF_WARMUP_SECONDS,
                default=defaults.get(CONF_WARMUP_SECONDS, DEFAULT_WARMUP_SECONDS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=3600,
                    step=5,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_ALLOW_DEEP_OFF,
                default=defaults.get(CONF_ALLOW_DEEP_OFF, False),
            ): _BOOL,
            vol.Optional(
                CONF_SHED_IS_SHUTDOWN,
                default=defaults.get(CONF_SHED_IS_SHUTDOWN, False),
            ): _BOOL,
            vol.Optional(
                CONF_CONTROL_FROM, description=_suggest(CONF_CONTROL_FROM, defaults)
            ): _TIME,
            vol.Optional(
                CONF_CONTROL_UNTIL, description=_suggest(CONF_CONTROL_UNTIL, defaults)
            ): _TIME,
        }
    )


def _validate_load(user_input: dict[str, Any]) -> dict[str, str]:
    """Refuse configurations the engine could only half-honour."""
    errors: dict[str, str] = {}
    has_switch = bool(user_input.get(CONF_RUN_SWITCH))
    on_button = bool(user_input.get(CONF_RUN_ON_BUTTON))
    off_button = bool(user_input.get(CONF_RUN_OFF_BUTTON))

    if not has_switch and not (on_button and off_button):
        errors["base"] = "no_run_control"
    elif on_button != off_button:
        # Half a pair means the load can be started and never stopped, or the
        # reverse. Both are worse than refusing the form.
        errors["base"] = "incomplete_buttons"

    if user_input.get(CONF_ALLOW_DEEP_OFF) and not (
        user_input.get(CONF_STOP_BUTTON) and user_input.get(CONF_WAKE_BUTTON)
    ):
        # Without a wake button, a deep off is a one-way trip: the machine goes
        # down cleanly and nothing in Home Assistant can bring it back.
        errors["base"] = "deep_off_needs_buttons"

    if user_input.get(CONF_SHED_IS_SHUTDOWN) and not user_input.get(
        CONF_ALLOW_DEEP_OFF
    ):
        # Shedding straight to a shutdown is a deep off by another name, and it
        # would strand the machine without the wake button that option requires.
        errors["base"] = "shutdown_needs_deep_off"

    return errors


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    """Drop the keys the user left empty, so clearing a field really clears it."""
    return {k: v for k, v in user_input.items() if v not in (None, "", [])}


class SurplusAllocatorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one site."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            # Two entries watching the same meter would fight each other on the
            # same loads, each reading the other's effects as its own signal.
            self._async_abort_entries_match(
                {CONF_GRID_ENTITY: user_input[CONF_GRID_ENTITY]}
            )
            data = _clean(user_input)
            title = data.pop(CONF_NAME, DEFAULT_TITLE)
            return self.async_create_entry(title=title, data=data)

        return self.async_show_form(
            step_id="user", data_schema=_hub_schema({}, with_name=True)
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SurplusAllocatorOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Loads are subentries, so each one gets its own device.

        A device per load is not cosmetic: it is what puts a load's state,
        its learned power and its `managed` switch on one page, and what lets
        the user delete a load without touching the rest of the site.
        """
        return {SUBENTRY_TYPE_LOAD: LoadSubentryFlowHandler}


class SurplusAllocatorOptionsFlow(OptionsFlow):
    """Replay every site setting without deleting the entry.

    Deleting and re-adding would also delete the subentries -- every load, its
    history and everything the engine has learned about it. So all of it is
    editable here, not just the handful of knobs one usually exposes.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=_clean(user_input))

        defaults = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(
            step_id="init", data_schema=_hub_schema(defaults, with_name=False)
        )


class LoadSubentryFlowHandler(ConfigSubentryFlow):
    """Add or edit one controllable load."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_load(user_input)
            if not errors:
                data = _clean(user_input)
                title = data.pop(CONF_NAME)
                return self.async_create_entry(title=title, data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=_load_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = _validate_load(user_input)
            if not errors:
                data = _clean(user_input)
                title = data.pop(CONF_NAME)
                # The learned power is carried over by hand: it lives in the
                # same dict as the user's settings but is written by the
                # engine, and rebuilding the dict from the form would silently
                # discard days of measurement every time a name is corrected.
                if (learned := subentry.data.get(CONF_LEARNED_POWER)) is not None:
                    data[CONF_LEARNED_POWER] = learned
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=title, data=data
                )

        defaults = {**subentry.data, CONF_NAME: subentry.title}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_load_schema(user_input or defaults),
            errors=errors,
        )
