# Surplus Allocator — Home Assistant integration

Spends whatever electricity your site is giving away on loads you nominate,
without letting them pull from the grid. Priority-ordered, anti-cycling, and
deliberately slow to add while quick to shed.

It knows nothing about mining. A load is a switch, a pair of buttons, or a
power-limit number — so it drives a miner, a water heater, a pool pump or an EV
charger with the same code. Whether a load is *worth* running is a question it
asks another entity, not one it answers itself.

## The hard case, and why this exists

Most surplus controllers assume you can read your export. Many meters cannot
tell you.

A French Linky read over the TIC publishes `puissance apparente` in VA, and it
is a **consumption** meter: while the site exports, it sits at exactly 0 and
says nothing more. Every pure consumption meter behaves this way. The surplus is
then not merely unmeasured, it is **unmeasurable** — and 0 VA at midday under
full sun is indistinguishable from 0 VA at midnight.

So it is discovered by consuming:

- while the smoothed import stays at or below the setpoint for `add_debounce`
  consecutive cycles, the site is exporting an unknown amount — start one more
  load;
- while it exceeds `setpoint + shed_threshold` for `shed_debounce` consecutive
  cycles, stop the worst load;
- in between, do nothing.

`add_debounce` defaults higher than `shed_debounce` on purpose. Adding a load on
a cloud edge costs you a few minutes of import; shedding one you did not need to
costs a few minutes of harvest. Be quick to shed, slow to add.

Two details make the difference between this working and oscillating all
afternoon. The meter is **ignored entirely while a load ramps up** — otherwise
the warm-up itself triggers the shed that ends it. And after each start the real
consumption is **learned from the load's own wattmeter**, so the estimate stops
being a number somebody typed into a form.

## Meter conventions

Pick the one that matches your sensor. Getting this wrong inverts everything.

| Convention | Meaning | Typical source |
|---|---|---|
| `signed` | positive imports, negative exports | the Home Assistant 2025.12 "Grid Power" convention; Fronius, Enphase |
| `signed_inverted` | the same, other way round | SolarEdge |
| `import_only` | clamped at zero, never negative | Linky/TIC, any consumption meter |

If you also have an unsigned **export** sensor — Shelly 3EM, SMA, Kostal often
publish import and export separately — give it too. Two positive sensors
reconstruct the signed reading exactly, and an `import_only` installation
becomes fully measurable, which is strictly better than escalation.

## The battery trap

A battery charging at 2 kW absorbs the whole surplus. The grid then shows
nothing exported, and a naive allocator concludes there is nothing to allocate —
all afternoon, until the battery fills.

So: above `battery_min_soc`, the charge power is **added back** to the surplus.
Those watts are available; they are simply being spent on the battery, and the
setting is where you say from which state of charge your loads may outbid it.
Below that SoC, allocation is suspended entirely and the battery wins.

Discharge is never added back. A discharging battery is covering house load, not
hiding a surplus, and counting it would spend the battery's own energy on a
miner.

## There is no relay field, and that is deliberate

You will not find an "outlet switch" option. Cutting mains to a computer is
wrong twice over:

- it is an unclean shutdown — no filesystem sync, no graceful exit;
- and it **kills Wake-on-LAN**. A magic packet is answered by a network card
  drawing standby current. Open the relay and there is no standby rail, so the
  machine you just switched off is one you cannot switch back on.

The deep lever is therefore a pair of buttons: `stop_button`, which asks the
machine to shut down or suspend properly, and `wake_button`, which sends the
magic packet. That is the shape
[homeassistant-xmrig](https://github.com/IonCojucari/homeassistant-xmrig)
and [Braiins-OS-HA](https://github.com/aleixps/Braiins-OS-HA) already expose.

A smart plug is still welcome — as `power_entity`. Measuring is what it is good
at.

## Levers, in the order they are tried

1. **`power_limit_entity`** — a `number` in watts, which an autotuning ASIC
   exposes (`number.<title>_power_limit` in hass-miner, step 100 W). Trimmed and
   raised on the entity's own step grid, so a load can follow the surplus
   continuously instead of all-or-nothing.
2. **`run_switch`**, or **`run_on_button`/`run_off_button`** — start and stop the
   *work*, machine left running. Instant, and for a paused XMRig it keeps the
   pool connection and the RandomX dataset alive.
3. **`stop_button`/`wake_button`** — the machine itself. Only when
   `allow_deep_off` is on, because coming back costs real time.

## Modes

`select.<hub>_mode`:

| Mode | Behaviour |
|---|---|
| `manual` | observes and explains, commands nothing. **The default.** |
| `off` | everything stopped, unconditionally |
| `surplus` | run only on surplus |
| `economic` | surplus, plus grid power for any load whose `value_entity` exceeds the current price |
| `always` | everything running, whatever it costs |
| `external` | obey another optimiser through each load's `external_entity` |

`off` and `always` ignore the minimum on/off timers — a deliberate command is
not an oscillation. `external` respects them, because an optimiser that replans
every five minutes is exactly what they exist to absorb.

In `economic` mode the watts you have knowingly agreed to import are subtracted
from the shed trigger. Without that correction the mode would shed precisely
what it just started: running from the grid *is* importing above the setpoint.

`external_entity` is per load, not per hub, because that is the shape the
optimisers publish — EMHASS emits one `sensor.p_deferrableX_state` per
deferrable load.

## Entities

**Hub:** `select.mode`, `switch.dry_run`, `sensor.surplus` (unknown rather than
zero behind a clamped meter), `sensor.allocated_power`, `sensor.grid_power`
(smoothed and normalised to positive-imports), `sensor.status`,
`sensor.last_decision`.

**Per load:** `sensor.state`, `sensor.learned_power`, `sensor.on_time_today`,
`switch.managed`, `binary_sensor.should_run` — whose `reason` attribute says in
one sentence why it decided what it decided.

## How to verify this alone

No solar, no miner, no risk. Everything below is built from helpers.

1. **Settings → Devices & Services → Helpers**: create a `input_number` called
   *Fake grid* (0–5000 W, step 1), and an `input_boolean` called *Fake load*.
2. Add the integration: grid entity = *Fake grid*, convention **`import_only`**,
   control interval **10 s**, everything else default.
3. Add a load: `run_switch` = *Fake load*, nominal power 500 W, minimum on and
   off times 1 minute.
4. Leave `switch.dry_run` **on** and set `select.mode` to `surplus`.
5. Set *Fake grid* to `0`. Watch `sensor.last_decision`: it counts confirmations
   (`add 1/6`, `add 2/6`…) and then announces it would start the load. Nothing
   is actually called — that is what dry run means.
6. Set *Fake grid* to `800`. Within two cycles it announces a shed.
7. Turn `dry_run` off and repeat. Now `input_boolean.fake_load` really moves.

`binary_sensor.<load>_should_run`'s `reason` attribute is the thing to read
throughout. Every refusal names itself: outside its control window, gate closed,
waiting out a minimum off-time, not worth the current price.

## Tests

```
pip install -r requirements_test.txt
pytest
```

The suite runs against a real Home Assistant core (`pytest-homeassistant-custom-component`, pinned to the release this integration is deployed against), not against a mock of one. That is the point: nearly everything that breaks a custom integration breaks at a seam a mocked `hass` never touches -- a selector core refuses, a subentry field that moved, an entity registered against the entry instead of its subentry.

What is covered, and why each part earns its place:

| Module | What it pins down |
|---|---|
| `test_helpers.py` | Unit conversion on foreign entities, and the rule that unreadable is `None` and never `0`. A Shelly publishing kilowatts is otherwise a factor of a thousand in a switching decision. |
| `test_models.py` | A subentry written by an older version, or hand-edited in `.storage`, still yields a usable load. Nothing here may raise: one malformed load must not take the site down at start-up, where the UI that would fix it never loads either. |
| `test_grid.py` | The three meter conventions, the clamped meter reporting an unknown surplus rather than zero, the battery trap, and the deliberately optimistic headroom bound. |
| `test_escalation.py` | The controller itself: the add debounce, the shed debounce, the three ways a streak resets, the warm-up freeze, anti-cycling, gates and windows, every mode, and the economic allowance that stops economic mode shedding the load it just started. |
| `test_config_flow.py` | Every schema can be *built* -- see below -- plus the hub flow, the duplicate-meter abort, the options flow preserving loads, and the refusals in `_validate_load`. |
| `test_init.py` | A full setup: platforms forwarded, one device per load, entities attached to their subentry, and the reload listener ignoring a learned-power write-back. |

The first test in `test_config_flow.py` does nothing but construct every schema. It looks trivial and is not: a selector with an argument core refuses raises while `config_flow.py` is being *imported*, so the integration simply never appears in the "add integration" list, with nothing in the log to say why. That exact bug shipped in the companion integration -- a `NumberSelector` with a step below the 0.001 core allows -- and cost an afternoon.

## Install

HACS → *Custom repositories* → this URL, category *Integration*. Or copy
`custom_components/surplus_allocator/` into your `config/custom_components/`.

Then *Settings → Devices & Services → Add Integration → Surplus Allocator*.
Loads are added afterwards from the entry's *Add load* button.

## Notes and limits

- **VA is not W.** A Linky's `puissance apparente` includes reactive power, so
  it reads slightly high. For "is the site importing or not" that is harmless;
  for a precise setpoint it means the setpoint is in VA too. Set it a little
  higher than you would in watts.
- **One move per cycle.** The allocator starts or stops at most one load each
  time it runs, then waits for the meter to settle. It converges in a few
  cycles rather than jumping to an answer it cannot verify.
- **The minimum on/off timers are not restored across a restart.** Assuming a
  lock would forbid shedding for half an hour after every Home Assistant
  update, while the site imports.
- Behind a clamped meter with no PV sensor, the headroom is unknown and loads
  are added one at a time on the meter's evidence alone. Giving `pv_entities`
  lets it size the first move instead of discovering it.

## Companion

[mining-economics](https://github.com/IonCojucari/homeassistant-mining-economics)
publishes, per miner, the electricity price below which that miner pays for
itself. Point a load's `value_entity` at that sensor and `economic` mode has
everything it needs. Neither integration imports the other; the contract is one
entity in currency per kWh.

## License

MIT — see [LICENSE](LICENSE).
