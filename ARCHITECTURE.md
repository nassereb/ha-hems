# How HEMS works internally

HEMS reads the electricity meter, estimates how much the home will import this
quarter-hour, and publishes that estimate to Home Assistant. If battery control
is enabled, HEMS can also adjust a Marstek discharge limit or start an off-peak
charge. The batteries report back what happened, and the next evaluation uses
those readings.

```mermaid
flowchart TD
    Read["Read the meter and any configured batteries"] --> Forecast["Forecast this quarter's grid import"]
    Forecast --> Publish["Show measurements, forecast, and status"]
    Forecast -. Battery control enabled .-> Control["Adjust a discharge cap or supervise a charge"]
    Control -->|Marstek reports the result| Read
```

Meter-only operation follows the first three boxes. Automatic management adds
one native discharge cap at a time. Off-peak top-up adds a separate sequence
because HEMS temporarily takes RS485 control of one battery and must verify
the handoff before another charge can start. Most of the charging code deals
with this handoff, interrupted writes, and changing conditions during a step.

[Household policy](planning/) decides how much power the house needs and when
it can charge. [FleetBMS](control/fleet.py) owns battery selection, allocation,
and which units HEMS may control. The [executor](control/executor.py) applies
one discharge cap and reports the result. The
[Marstek adapter](control/marstek_adapter.py) handles Home Assistant device
services. The [coordinator](coordinator.py) saves Home Assistant preferences and
passes requests, limits, and feedback between the layers. [Diagnostics](diagnostics.py)
turns their state into dashboard text.

```mermaid
flowchart LR
    subgraph HEMS["Household control"]
        Meter["Grid meter"] --> Forecast["Quarter-hour forecast"]
        Meter --> Policy["Discharge and charging policy"]
        Forecast --> Policy
        Settings["Household settings"] --> Policy
    end
    Policy -->|"Discharge target or time-limited charge request"| Fleet["FleetBMS"]
    Fleet -->|"Battery power reports and charge activity"| Policy
    Fleet --> Executor["Execute a cap change or a charge step"]
    Executor --> Adapter["Marstek adapter"]
    Adapter <-->|"Commands and readbacks"| Batteries["Venus batteries"]
```

- [Follow one evaluation](#follow-one-evaluation) to see how measurements reach the dashboard.
- [Follow a discharge command](#follow-a-discharge-command) to see how a plan becomes a verified setting.
- [Follow an off-peak charge](#follow-an-off-peak-charge) to see how HEMS starts, supervises, and releases charging.
- [Find your way around the code](#code-map) for a file-by-file reference.
- [Trace a surprising result](#trace-a-surprising-result) to find the relevant status and tests.

## Setup, settings, and control authority

`HemsConfigFlow` stores meter entity IDs in the Home Assistant config entry's
`data`. The required inputs are signed **Grid power** and the cumulative
**Total electricity imported** counter. Optional meter inputs include native
quarter-hour demand, monthly peak, and tariff. The config entry's `options`
hold selected battery device IDs, optional solar and appliance bindings, and
household settings. Setup accepts meter-only monitoring or any selection of
distinct Marstek devices with the required bindings.

`async_setup_entry()` cleans up retired configuration, constructs the
coordinator, stores it in `entry.runtime_data`, and publishes an initial snapshot.
It then loads the sensor, number, switch, and button platforms and starts the
coordinator's listeners. On unload, HEMS stops the listeners and closes the
controller tasks. **Stop HEMS** is a separate operator action that saves both
control switches as off, disarms discharge, and starts releasing any active
top-up while monitoring continues.

| Action | What changes inside HEMS |
| --- | --- |
| Enable **Automatic management** | The fleet arms ready batteries. Arming requires fresh battery power and charge readings, Self Consumption mode, a range that supports a 0 W cap, and a verified write binding. The coordinator saves the switch as on once at least one battery is armed. The fleet retries other batteries as readings return. |
| Set **Capacity protection** | The preference defaults to on. It affects discharge planning only while the fleet has armed batteries. The capacity forecast runs independently of this preference. |
| Enable **Off-peak battery top-up** | The coordinator saves the separate enable choice after `TopUpController` checks RS485 controls for every configured battery. Starting a charge has additional checks, including a usable **Charge to SOC** entity. |
| Edit a HEMS number | [number.py](number.py) sends edits to the coordinator. It saves the value and applies it to the forecast or the fleet. The quarter-hour target can change without losing the energy measured so far. |
| Change meter bindings or battery selection | The config flow reloads with the new bindings and saves both controls as off. |

Turning on a battery control requires a direct Home Assistant administrator
action. The saved automatic-management and top-up choices survive a restart or
reload. The coordinator asks the fleet to restore them through the normal readiness checks. Turning
off Automatic management alone leaves the separate top-up setting in effect.

For example, the code can set `coordinator.set_number(TOP_UP_TARGET, 50)` and call
`coordinator.enable_top_up()` to charge toward 50% off-peak. The fleet works on the
lowest-charged eligible battery first. `fleet.resume_self_consumption()` stops
top-up and verifies the handoff of any battery HEMS was charging. The internal
`coordinator.set_max_discharge(1000)` command sets a combined 1,000 W ceiling for
automatic discharge. Lower installation and per-battery limits still apply.
`fleet.arm_discharge()` arms batteries already in Self Consumption.

## Follow one evaluation

Start at `HemsCoordinator.refresh_snapshot()` in [coordinator.py](coordinator.py).
The coordinator listens to selected source entities and schedules one refresh for
changes received together. A five-second timer also schedules a refresh so data
can become stale even when values stop changing. Both paths read the Home
Assistant state machine. Hardware polling belongs to the source integrations.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant C as HemsCoordinator
    participant T as MeterTelemetry
    participant F as CapacityEngine
    participant B as FleetBMS
    participant P as Household policy
    HA->>C: Selected entity changes or five-second timer fires
    C->>C: Coalesce refresh requests
    C->>T: read(now)
    T->>HA: Read current states and source report times
    T-->>C: MeterSnapshot
    C->>F: observe(now, meter)
    F-->>C: CapacityAssessment
    C->>B: Read fleet snapshot
    B->>HA: Read configured batteries
    C->>B: Restore enabled controls
    B->>B: Resume saved controls where ready
    B-->>C: Fleet power reports
    C->>P: Calculate discharge using meter, forecast, and fleet power
    P-->>C: Discharge goal
    C->>B: Apply discharge goal and limits
    B-->>C: Charge activity after discharge scheduling
    C->>P: Calculate charge request
    P-->>C: Charge request or stop
    C->>B: Apply current charge request
    C->>HA: Publish HemsState to subscribed entities
```

### How to read the data

| Record | What it represents |
| --- | --- |
| `Reading[T]` | A value and its source's `last_reported` timestamp. A repeated value can still be fresh. |
| `LiveControlResult` | The current discharge plan and the combined limit available to HEMS. |
| `CapacityAssessment` | The current quarter's energy evidence, risk, projected import, and available budget. |
| `FleetPower` and `ChargeActivity` | Power readbacks, eligibility, and active charge information supplied to household policy. |
| `DischargeGoal` and `ChargeRequest` | A fleet watt target with allocation constraints, or a charge target with power and deadlines. An absent charge request tells the fleet to release any active charge. |
| `FleetStatus` | Facts about battery control used by the Home Assistant status display. Household reasons for waiting stay with household policy. |
| `FleetSnapshot` and `TopUpFrame` | Battery readbacks and the control inputs used inside the fleet. |
| `BatteryPlan` and `DischargeCommand` | The plan describes the strategy, per-battery targets, and blockers. A command proposes a single battery, cap in watts, and peak-protection flag. |
| `HemsState` | The published evaluation, including telemetry, the forecast, the live discharge result, and recent setting changes. |

Telemetry converts grid and battery power to watts and import energy to
watt-hours. Positive grid power means import and negative means export.
Positive battery AC power means discharge and negative means charging. A
missing, restored, invalid, or stale value becomes unavailable. Zero remains a
valid measurement. Meter readings have a 20-second age limit. Battery
readings have a 25-second age limit, and discharge compensation also checks
that the grid and battery timestamps span at most 15 seconds.

The meter, solar, and appliance selections are stored as entity IDs. For
Marstek, [telemetry/marstek.py](telemetry/marstek.py) resolves enabled entities
from the selected device and registry translation keys such as `ac_power` and
`max_discharge_power`. The service adapter rechecks bindings before writes.
Optional solar and appliance measurements feed monitoring. Battery policy uses
the grid meter and battery power to infer net demand, which already reflects solar
production and all household appliances.

## How the quarter-hour forecast works

[CapacityEngine](planning/capacity.py) tracks fixed 15-minute windows using UTC
keys so repeated local times at the daylight-saving transition stay distinct.
The import budget is the target in watts multiplied by 0.25 hours. At the
default **2,500 W** target, each quarter has a **625 Wh** budget. If the house
imports 4,000 W for five minutes and 1,000 W for ten minutes, the total is
500 Wh, equivalent to a **2,000 W** average for the quarter.

```mermaid
flowchart TD
    Counter["Cumulative import counter<br/>Find a baseline at or across the boundary"] --> Evidence["Select energy evidence<br/>Prefer counter, use native demand if needed"]
    Native["Optional native quarter demand<br/>Convert full-quarter demand to Wh"] --> Evidence
    Evidence -->|Check disagreement when both are available| Project["Compare measured and projected energy<br/>with the quarter's Wh budget"]
    Grid["Signed grid power<br/>Estimate sustained positive import"] --> Project
    Project --> Risk["CapacityAssessment<br/>Risk, forecast, remaining allowance, required reduction"]
    Risk --> Discharge["Discharge can reduce import"]
    Risk --> Charge["Top-up checks room for additional import"]
```

1. The engine estimates how much energy entered the house in this quarter. An
   exact boundary reading gives a single baseline. Readings on either side give
   a range, since the engine cannot know which quarter received the intervening
   import. An optional native quarter demand sensor can supply evidence once its
   reset guard passes. The engine checks for disagreement if both sources are usable.
2. The engine estimates sustained import using a time-weighted median of recent
   power, capped by current import so a load drop is reflected promptly. It also
   accounts for delayed meter reports and allows for up to 40 seconds of response
   time before projecting the sustained rate over the remainder.
3. If the lower energy bound already exceeds the budget, the risk is
   `unavoidable`. If the projection exceeds the budget, it is `at_risk`.
   Usable evidence and a sustained projection at or below budget give `within_target`.
   Otherwise the engine reports `waiting`, `stale`, or `meter_conflict` according
   to which inputs are missing or disagreeing.

The discharge pipeline uses this assessment to decide whether to enter peak
protection. Top-up uses the remaining average allowance as well as current grid
power to decide whether it can add a charging load.

## Follow a discharge command

`discharge_goal()` in [planning/household.py](planning/household.py) calculates
the fleet-wide request. With **800 W** of grid import and **500 W** of battery
discharge, the estimated demand before battery support is **1,300 W**. If the
same battery were charging at 500 W, its AC reading would be **−500 W**,
yielding **300 W** of underlying demand. The fleet calls
`allocate_discharge()` in [control/discharge_allocation.py](control/discharge_allocation.py)
to turn the request into individual battery targets.

| Decision | How the planner handles it |
| --- | --- |
| Ordinary Self Consumption | Positive net demand gets up to 200 W of extra allowance once across the fleet. HEMS usually prefers higher-charge batteries, with a bias toward already active units. At zero demand it preserves charge. With net export it leaves solar charging to Marstek. |
| Peak protection | When enabled and the assessment is at risk or already over budget, HEMS can use the separate minimum charge. Once the forecast recovers, it can retain or reduce peak caps it confirmed earlier. |
| A battery is unavailable, charging, or owned by top-up | Peak protection can use independently eligible peers. It reserves part of the site allowance for excluded batteries based on their known caps or the 800 W unit ceiling, and accounts for higher fresh measured discharge. Ordinary increases require a coherent view of the fleet. |
| Off-peak top-up is enabled and a battery is below target or has unknown charge | In the off-peak window, ordinary planning holds discharge and can request a 0 W cap where it has sufficient readbacks. Once all charges are known and at target, ordinary discharge uses the greater of the top-up target and the ordinary reserve in that window. Active top-up also blocks ordinary writes. |

The ordinary reserve defaults to 20% and the peak minimum to 10%. A supported
native cutoff or stricter saved minimum can raise a battery's effective reserve.
Allocations respect native increments and default ceilings of 800 W per battery
and 2,400 W across the site. The planner reduces existing caps before proposing
an increase. A single evaluation produces both the displayed plan and the
candidate for the next command. Battery strategy, management status, and sensor
attributes all read the plan from the published `HemsState`.

```mermaid
sequenceDiagram
    participant P as Household policy
    participant C as FleetBMS
    participant E as NativeExecutor
    participant M as Marstek through Home Assistant
    C->>P: Fleet power reports
    P-->>C: Aggregate discharge goal
    C->>E: Schedule one eligible DischargeCommand
    E->>C: Read fresh battery reports
    C->>P: Revalidate goal using fresh power reports
    P-->>C: Current goal from fresh meter inputs and latest forecast
    C-->>E: Recomputed candidate, if any
    alt Candidate matches and fresh readback still matches the previous cap
        E->>M: Set native maximum discharge power
        M-->>E: Report discharge cap and measured AC power
        E-->>C: Confirmed or unconfirmed cap
        C->>C: Update fleet ownership and queue another evaluation
    else Precheck rejects the command
        E->>E: Clear pending request without a write
    end
```

The [executor](control/executor.py) queues one discharge write at a time. Its
background task yields once so the coordinator can publish the current assessment.
The fleet rereads battery reports and asks household policy for an updated goal.
The policy rereads the meter and checks the assessment and its timestamps.
The fleet then recomputes the candidate using the updated goal, battery limits,
and top-up ownership.

To confirm the setting, the executor reads the target battery's cap and measured
AC power after the driver echo window. A readback is a value reported by
the device through Marstek. Waiting past the echo window gives the device time
to report the applied setting after Home Assistant's immediate update. The
power must be within the reported cap plus a small tolerance. A failed
confirmation triggers a 30-second wait for fresh reads. A rejected precheck
clears the task, leaving later evaluations free to decide again. A confirmed
**800 W cap** can accompany **0 W measured power** when the battery has no
demand to supply.

The discharge executor and the Marstek charge session send settings through
[MarstekServiceAdapter](control/marstek_adapter.py). It limits calls to the bound
Home Assistant entities and actions. Discharge uses `number.set_value`. Top-up
also uses switch services for RS485 and `select.select_option` for mode changes.

## Follow an off-peak charge

[ChargingPolicy](planning/charging.py) checks the off-peak window in Home
Assistant's local time, usable meter evidence, and import headroom. It puts the
deadline in the charge request so a charge expires even without another meter
event. [TopUpController](control/top_up.py) waits for all configured batteries to
be idle in Self Consumption with zero discharge caps. It picks the battery with
the lowest state of charge (SOC) and asks a
[MarstekChargeSession](control/marstek_charge.py) to charge it. Each step is up to
five percentage points, rounded down to the battery's range and bounded by the
household target. The configured defaults are **800 W** and **40% SOC**. The
requested power is fixed for the active step, subject to the battery's native
ceiling.

```mermaid
sequenceDiagram
    participant C as FleetBMS
    participant U as TopUpController
    participant S as MarstekChargeSession
    participant M as Marstek through Home Assistant
    C->>U: Supply battery state and charge request
    U->>S: Charge the selected battery toward its step target
    opt Native charge ceiling is higher than requested power
        S->>M: Lower and confirm the temporary charge ceiling
    end
    S->>M: Enable RS485 and select Standby
    S->>M: Send native Charge to SOC target
    M-->>S: Report target and measured AC power
    loop Until native completion or a stop condition
        C->>U: Update battery reports and charge request
        U->>S: Check the target, power, and device controls
        U->>U: Check fleet conditions and deadline
    end
    U->>S: Release the battery
    S->>M: Select Standby, reassert Self Consumption, turn RS485 off
    M-->>S: Confirm RS485 off, Self Consumption, and idle power
    opt Max Charge Power differs from the Self Consumption limit
        S->>M: Set and confirm 2,500 W or the highest supported lower value
    end
    S-->>U: Confirm handoff
```

A confirmed active step can bridge up to five seconds of missing energy
evidence just after a quarter boundary, subject to fresh grid and battery
reports and available headroom. Starting a step requires valid evidence for
the current quarter.

### Venus E charging modes

A manual test on a Venus E V3 confirmed how each RS485 charging mode uses the
two power settings.

| Mode | Observed charging power |
| --- | --- |
| **Charge to SOC** (`42011`) | Charges at **Max Charge Power** (`44002`, `marstek_venus_modbus_max_charge_power`). The **Forcible Charge Power** setting has no effect in this mode. |
| **Force mode → Charge** (`42010`) | Uses **Forcible Charge Power** (`42020`, `marstek_venus_modbus_set_forcible_charge_power`), capped by **Max Charge Power** (`44002`). |

The Venus E V2 register map describes the same two modes and power settings,
so the same behavior is expected on V2. The observations above come from the
V3 hardware test. [Venus E Gen 2 register map](https://modbusconnect.com/configurations/marstek-venus-e-gen1-gen2)

HEMS uses **Charge to SOC** for off-peak top-up. It lowers **Max Charge Power**
before sending the SOC target if the current ceiling exceeds the requested
top-up wattage. **Charge to SOC** is a separate command from the battery's
general charging cutoff. [Modbus register guide](https://www.forwardme.de/wp-content/uploads/2025/04/MODBUS-REGISTER-SPEICHER.pdf#page=3)

### What ownership means

Top-up owns a battery from step preparation through verified release. If peak
protection runs during that time, the discharge pipeline excludes the owned
battery and can still use eligible peers. Top-up waits for the fleet to be idle
before it can start a new step.

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> Waiting: Top-up enabled or resumed
    Waiting --> Off: Disabled while idle
    Waiting --> Starting: Window, headroom, and fleet checks pass
    Waiting --> Releasing: Existing RS485 override detected
    Starting --> Charging: Native target and power confirmed
    Starting --> Releasing: Pause or fault after a setting change
    Starting --> Waiting: Pause before a setting change
    Charging --> Releasing: Target reached, disabled, or conditions change
    Releasing --> Waiting: Handoff verified, top-up enabled
    Releasing --> Off: Handoff verified, top-up disabled
    Releasing --> Retrying: Handoff unconfirmed, keep ownership
    Retrying --> Releasing: Retry delay expires
```

To end top-up, HEMS selects **Standby**, reasserts **Self Consumption**, then
turns **RS485 off**. When RS485 is already off and the battery is in Self
Consumption, HEMS skips the mode commands. HEMS waits for fresh reports of
**RS485 off**, **Self Consumption**, and **idle AC power** before it sets
**Max Charge Power** to **2,500 W**, or the highest supported lower value. This allows
normal solar charging at the supported power after grid top-up.

On an unconfirmed release, HEMS keeps ownership and retries after 30, 60,
120, then 300 seconds, continuing at five-minute intervals. The third failure
raises a Home Assistant notification, which clears on recovery. Retries can
continue with the switch off. After a reload, enabled top-up can release a
detected RS485 override and apply the same Self Consumption charge limit.

## Code map

| File | Responsibility |
| --- | --- |
| [\_\_init\_\_.py](__init__.py), [config_flow.py](config_flow.py) | Load the integration and validate its configured sources. |
| [coordinator.py](coordinator.py) | Own the running components and saved control preferences. Listen to source entities and publish evaluations. |
| [telemetry/](telemetry/), [models/](models/) | Resolve Home Assistant entities, normalize readings, and define the records shared across the integration. |
| [planning/capacity.py](planning/capacity.py), [planning/household.py](planning/household.py), [planning/charging.py](planning/charging.py) | Forecast grid import, calculate a fleet discharge goal, and authorize charging. |
| [control/discharge_allocation.py](control/discharge_allocation.py) | Turn requested fleet watts into per-battery caps and choose the next safe cap change. |
| [control/executor.py](control/executor.py), [control/marstek_adapter.py](control/marstek_adapter.py) | Execute and verify a single cap change. The adapter translates device operations into Home Assistant service calls. |
| [control/top_up.py](control/top_up.py) | Select the next battery to charge, supervise the fleet conditions and deadline, and schedule handoff retries. |
| [control/marstek_charge.py](control/marstek_charge.py) | Start and confirm native charging on one battery, return it to Self Consumption, and set its normal charge limit. |
| [control/fleet.py](control/fleet.py) | Own battery selection, balancing, control authority, and confirmed cap ownership. |
| [settings.py](settings.py) | Validate configured targets and limits. |
| [sensor.py](sensor.py), [diagnostics.py](diagnostics.py) | Present measurements, controller decisions, and diagnostic context. |

## Trace a surprising result

| Question | Where to look |
| --- | --- |
| Why is the forecast waiting or stale? | **Capacity risk** and **Live readiness** show the assessment and source age. Follow the meter readings into `CapacityEngine.observe()` to see whether it has a current quarter baseline and sustained power history. |
| Why did HEMS choose this strategy? | **Battery strategy** shows `decision_reason`, `blockers`, and `planned_targets`. Follow `discharge_goal()` into `allocate_discharge()`. The fleet accounts for top-up ownership when reporting the strategy. |
| Was a requested limit applied? | **Battery management** shows the pending request, reported limit, and last confirmed limit for each unit. **Battery discharging power** shows measured output. `NativeExecutor._execute()` owns the confirmation logic. |
| Why is top-up on but idle? | The top-up switch's `status`, `active_charge_power_w`, and `native_target_charge_pct` give charging context. Follow `ChargingPolicy.observe()` for the request or waiting reason and `MarstekChargeSession.release()` for handoff checks. |

The tests are useful entry points for tracing behavior without a Home Assistant
installation. They exercise HEMS code with Home Assistant boundaries stubbed.

| To explore | Read |
| --- | --- |
| Missing data, units, and freshness, plus the coordinator's publication and reload ordering | [test_telemetry.py](tests/test_telemetry.py) |
| Discharge reserves and native cap allocation | [test_battery_planners.py](tests/test_battery_planners.py) |
| Top-up versus discharge, partial fleets, and fresh policy checks | [test_pipelines.py](tests/test_pipelines.py) |
| Control authorization, saved settings, and discharge recovery | [test_fleet.py](tests/test_fleet.py) |
| Native Charge to SOC, quarter boundaries, and release retries | [test_top_up.py](tests/test_top_up.py) |
| How a plan, requested limit, confirmed cap, and measured power appear in Home Assistant | [test_sensor.py](tests/test_sensor.py) |

From the repository root, run the suite with Python 3.14.

```sh
python -B -m unittest discover -s tests -v
```
