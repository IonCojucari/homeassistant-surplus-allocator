"""Constants, option keys and defaults for the surplus allocator.

Everything the config flow writes and the coordinator reads is named here, so
that a key can never be spelled two different ways in two files -- the classic
way an option silently stops being honoured.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "surplus_allocator"
MANUFACTURER: Final = "Surplus Allocator"

# Subentry type. One subentry = one controllable load = one device.
SUBENTRY_TYPE_LOAD: Final = "load"


# --------------------------------------------------------------------------
# Hub configuration
# --------------------------------------------------------------------------

CONF_GRID_ENTITY: Final = "grid_entity"
CONF_GRID_CONVENTION: Final = "grid_convention"
CONF_EXPORT_ENTITY: Final = "export_entity"
CONF_PV_ENTITIES: Final = "pv_entities"
CONF_BATTERY_SOC_ENTITY: Final = "battery_soc_entity"
CONF_BATTERY_POWER_ENTITY: Final = "battery_power_entity"
CONF_BATTERY_MIN_SOC: Final = "battery_min_soc"
CONF_GRID_SETPOINT: Final = "grid_setpoint"
CONF_SHED_THRESHOLD: Final = "shed_threshold"
CONF_ADD_DEBOUNCE: Final = "add_debounce"
CONF_SHED_DEBOUNCE: Final = "shed_debounce"
CONF_SMOOTHING: Final = "smoothing"
CONF_CONTROL_INTERVAL: Final = "control_interval"
CONF_PRICE_ENTITY: Final = "price_entity"

# How the grid meter reports the flow. This is *the* decisive setting: get it
# wrong and the allocator reads an export as an import, or believes a site that
# never exports is exporting all day.
#
# signed          positive = import, negative = export. The convention Home
#                 Assistant standardised on for "Grid Power" in 2025.12, and
#                 what Fronius/Enphase gateways publish.
# signed_inverted the same but the other way round (SolarEdge's modbus
#                 register, among others).
# import_only     the meter is clamped at zero and never goes negative. Every
#                 pure consumption meter behaves this way, and so does a Linky
#                 read over the TIC: its "puissance apparente" (in VA) simply
#                 sits at 0 for the whole time the site exports. The surplus is
#                 then *not measurable*; it can only be discovered by consuming
#                 and watching whether the meter lifts off zero.
GRID_SIGNED: Final = "signed"
GRID_SIGNED_INVERTED: Final = "signed_inverted"
GRID_IMPORT_ONLY: Final = "import_only"
GRID_CONVENTIONS: Final = [GRID_SIGNED, GRID_SIGNED_INVERTED, GRID_IMPORT_ONLY]

DEFAULT_GRID_SETPOINT: Final = 40.0
DEFAULT_SHED_THRESHOLD: Final = 150.0
# Adding is deliberately slower than shedding. Adding a load on a cloud edge
# costs an import spike and a start/stop cycle; shedding one costs nothing but
# a few watt-hours of missed harvest. The asymmetry is the whole anti-cycling
# strategy, so these two defaults must never be equalised "for symmetry".
DEFAULT_ADD_DEBOUNCE: Final = 6
DEFAULT_SHED_DEBOUNCE: Final = 2
DEFAULT_SMOOTHING: Final = 4
DEFAULT_CONTROL_INTERVAL: Final = 30
# Below this the loop stops being a control loop and becomes a load generator:
# every cycle re-reads a dozen states and can emit service calls. Ten seconds
# is already short compared with the response time of anything worth switching.
MIN_CONTROL_INTERVAL: Final = 10
DEFAULT_BATTERY_MIN_SOC: Final = 80.0


# --------------------------------------------------------------------------
# Load (subentry) configuration
# --------------------------------------------------------------------------

CONF_RUN_SWITCH: Final = "run_switch"
CONF_RUN_ON_BUTTON: Final = "run_on_button"
CONF_RUN_OFF_BUTTON: Final = "run_off_button"
CONF_STOP_BUTTON: Final = "stop_button"
CONF_WAKE_BUTTON: Final = "wake_button"
CONF_POWER_LIMIT_ENTITY: Final = "power_limit_entity"
CONF_POWER_ENTITY: Final = "power_entity"
CONF_NOMINAL_POWER: Final = "nominal_power"
CONF_GATE_ENTITY: Final = "gate_entity"
CONF_PRIORITY: Final = "priority"
CONF_VALUE_ENTITY: Final = "value_entity"
CONF_MIN_ON_MINUTES: Final = "min_on_minutes"
CONF_MIN_OFF_MINUTES: Final = "min_off_minutes"
CONF_WARMUP_SECONDS: Final = "warmup_seconds"
CONF_ALLOW_DEEP_OFF: Final = "allow_deep_off"
# Shedding this load shuts the machine down instead of pausing it. For a
# computer, "paused" is not a resting state: it keeps drawing tens of watts
# while producing nothing, which is the exact opposite of what an allocator
# is for. Off by default, because it trades that idle draw for a boot every
# time the surplus comes back.
CONF_SHED_IS_SHUTDOWN: Final = "shed_is_shutdown"
CONF_CONTROL_FROM: Final = "control_from"
CONF_CONTROL_UNTIL: Final = "control_until"
CONF_EXTERNAL_ENTITY: Final = "external_entity"

# Written by the coordinator, never by the user: the power actually observed
# the last time this load started. Lives in the subentry so that a restart does
# not throw away days of measurement and fall back to a hand-typed nominal.
CONF_LEARNED_POWER: Final = "learned_power"

DEFAULT_NOMINAL_POWER: Final = 500.0
DEFAULT_PRIORITY: Final = 50
DEFAULT_MIN_ON_MINUTES: Final = 30
DEFAULT_MIN_OFF_MINUTES: Final = 15
DEFAULT_WARMUP_SECONDS: Final = 120
# A machine that was shut down for real has to boot before it can mine, heat or
# whatever else it does. Its configured warm-up describes the ramp of a running
# machine, not a cold boot, so waking uses at least this instead.
WAKE_WARMUP_SECONDS: Final = 240


# Consecutive starts that produced nothing before a load is left alone. A start
# is a fire-and-forget service call: a host that is powered down, off the
# network or simply gone accepts it in silence, so the only evidence a start
# failed is that the load is still not running once its warm-up has elapsed.
# Three is enough to ride out one slow boot and one lost packet, and short
# enough that the decision sensor stops reading "started X" every four minutes
# all day. Observing the load running clears the tally.
MAX_FAILED_STARTS: Final = 3


# How long a clean shutdown is given to actually take the machine down. Until
# it elapses, a run switch still reporting `on` is lag rather than evidence
# that the shutdown failed -- and treating it as evidence would clear
# `deep_off` under a machine that is halfway through powering off, so the next
# start would send a resume where a wake was needed.
SHUTDOWN_GRACE_SECONDS: Final = 120


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------

MODE_OFF: Final = "off"
MODE_SURPLUS: Final = "surplus"
MODE_ECONOMIC: Final = "economic"
MODE_ALWAYS: Final = "always"
MODE_MANUAL: Final = "manual"
MODE_EXTERNAL: Final = "external"
MODES: Final = [
    MODE_OFF,
    MODE_SURPLUS,
    MODE_ECONOMIC,
    MODE_ALWAYS,
    MODE_MANUAL,
    MODE_EXTERNAL,
]
# A freshly installed allocator must not touch anything. The numbers it shows
# on day one are what tells the user whether the meter convention is right; if
# it started switching immediately, a wrong convention would be discovered by
# way of a heater running all night.
DEFAULT_MODE: Final = MODE_MANUAL


# --------------------------------------------------------------------------
# Reported states
# --------------------------------------------------------------------------

STATUS_IDLE: Final = "idle"
STATUS_ALLOCATING: Final = "allocating"
STATUS_SHEDDING: Final = "shedding"
STATUS_HOLDING: Final = "holding"
STATUS_NO_SIGNAL: Final = "no_signal"
STATUS_DISABLED: Final = "disabled"
STATUSES: Final = [
    STATUS_IDLE,
    STATUS_ALLOCATING,
    STATUS_SHEDDING,
    STATUS_HOLDING,
    STATUS_NO_SIGNAL,
    STATUS_DISABLED,
]

LOAD_RUNNING: Final = "running"
LOAD_STOPPED: Final = "stopped"
LOAD_LOCKED: Final = "locked"
LOAD_BLOCKED: Final = "blocked"
LOAD_UNMANAGED: Final = "unmanaged"
LOAD_UNKNOWN: Final = "unknown"
LOAD_STATES: Final = [
    LOAD_RUNNING,
    LOAD_STOPPED,
    LOAD_LOCKED,
    LOAD_BLOCKED,
    LOAD_UNMANAGED,
    LOAD_UNKNOWN,
]


# --------------------------------------------------------------------------
# Engine tuning that is deliberately not exposed in the UI
# --------------------------------------------------------------------------

# Below this, a measured delta is noise rather than a load starting. Used both
# to decide whether a start was actually observed and to reject absurd
# learned-power values.
POWER_NOISE_FLOOR: Final = 15.0
# Fraction of the estimated power above which a load with no readable run state
# is considered running, when only a wattmeter is available to tell.
RUNNING_POWER_FRACTION: Final = 0.25
# Fallback step for a power-limit number that does not declare one.
DEFAULT_POWER_LIMIT_STEP: Final = 50.0
# A learned value is only written back to the subentry when it moves by more
# than this, in watts. Storage writes are cheap but not free, and a value that
# wobbles by 3 W between two starts has taught us nothing new.
LEARN_PERSIST_DELTA: Final = 20.0
PLATFORMS_LOG_PREFIX: Final = "surplus"
