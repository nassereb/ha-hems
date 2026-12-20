# HEMS - monitor energy and control batteries

HEMS reads household energy measurements and can control Marstek battery
settings. Enable **Automatic management** for load balancing. Enable **Capacity
protection** to also reduce quarter-hour import peaks. Off-peak top-up has its own
switch. Marstek handles solar charging directly in Self Consumption.

Version **0.8.4** uses one discharge evaluation for the displayed plan and the
scheduled command. The executor still verifies the command with fresh readings
before writing to a battery. Discharge commands carry only the battery, requested
watts, and whether the command is for peak protection. Top-up uses the saved
switch setting to resume and the release failure count to manage its alert.
Top-up commands that require fresh battery readings check only the battery
being commanded.
Discharge commands wait for the latest capacity assessment to be published.
A rejected command after reload leaves the executor available for fresh reports
and off-peak top-up.

Version **0.8.3** simplifies top-up recovery and removes unused controller code.

Version **0.8.2** removes the per-battery acknowledgement buttons. After a
disconnect or interrupted discharge command, HEMS automatically reassesses
control once fresh battery readings return.

Version **0.8.1** gives enabled off-peak top-up priority over ordinary discharge
for the entire charging window, including between charging steps.

Version **0.8.0** removes the Advanced battery safety approval forms and the
per-battery control switches. See [Solar charging](#solar-charging) for what
happens to existing battery settings on upgrade.

**Battery strategy** shows the current real controller decision. **Battery
management** explains what it is doing or waiting for. Measured battery power
shows the physical result. Appliances provide optional measurements.

The **Battery strategy** sensor is enabled by default. Its unique ID ends in
`_live_battery_strategy`; the default entity name ends in `_battery_strategy`.
Delete obsolete entities manually from Home Assistant's entity registry and update
dashboards or automations that referenced them.

Version **0.7.25** keeps peak protection available when a battery is offline,
unavailable, charging or still owned by top-up recovery. Other eligible batteries
can discharge within their own reserves, native limits and remaining site
allowance. Missing peer discharge limits reserve the full 800 W unit ceiling;
HEMS never treats missing power readings as measured zero.

Version **0.7.24** adds a fallback for batteries that reject direct RS485-off:
select Standby, explicitly write Self Consumption (`anti_feed`) even if already
selected, then retry RS485-off. Fresh device reports must confirm the handoff;
HEMS never enters Manual, and failed fallback attempts retain ownership and retry.

Version **0.7.23** lets a confirmed active top-up bridge up to five seconds of
missing meter evidence at a quarter-hour boundary, subject to fresh grid power
and demand headroom. New charges still require a usable capacity assessment.

Version **0.7.22** releases RS485 directly when fresh readings confirm native
charging has stopped in Self Consumption. HEMS never selects Manual during
top-up release, because that can activate an onboard charging schedule. Fresh
RS485-off, Self Consumption and stopped-power reports are required before
restoring a temporary charge limit or starting another battery.

Off-peak charging steps use Marstek's native **Charge to SOC** command, with
supervision of native completion and retries for interrupted releases.
Enable **Charge to SOC** on each
battery in the Marstek integration. Missing or unconfirmed targets pause charging;
HEMS does not fall back to unbounded forced charging.
Capacity status shows that peak support remains available on other eligible
batteries during a handoff. Regression tests verify partial-fleet dispatch.

Release **0.7.20** replaces Winter energy preservation and the ordinary discharge
threshold with a fixed **Peak protection reserve**, defaulting to **20%**.
Batteries support small household loads above that reserve; quarter-hour peak
protection can use the protected energy down to its separate minimum, defaulting
to **10%**. Retired controls are removed automatically when HEMS loads.

Release **0.7.19** adds 200 W of fleet-wide headroom for native self consumption,
preferring batteries with higher charge levels while respecting unit and site
limits.

Release **0.7.18** keeps automatic battery management enabled after external
battery setting edits and temporary reading loss. Batteries are retried
when they become available, and HEMS re-evaluates changed settings before issuing
its next command.

Release **0.7.17** removes the redundant **Operating mode** sensor. Use **Battery
strategy** for the current decision and **Battery management** for its explanation.
Delete the old entity from Home Assistant's registry if it remains after updating;
its unique ID ends in `_mode`. Update any dashboard or template references to it.

| Strategy | Raw sensor state | Meaning |
| --- | --- | --- |
| Native self consumption | `self_consumption` | Allow battery support for household demand above the protected charge reserve. |
| Preserve charge | `preserve` | Keep the peak reserve or wait for household demand. |
| Solar capture | `solar` | Marstek handles solar charging in Self Consumption. |
| Capacity protection | `capacity` | Plan battery support to reduce quarter-hour import. |
| Off-peak top-up | `top_up` | The top-up controller has confirmed charging. |
| Releasing top-up control | `releasing_top_up` | The top-up controller is handing back control. |
| Waiting | `waiting` | A controller is preparing or waiting for readings. |
| Inactive | `inactive` | HEMS has no active battery control authority. |
| Batteries not configured | `not_configured` | The active planner has no batteries to evaluate. |
| Insufficient or conflicting measurements | `degraded` | Readings or measured battery flows do not meet the planner's checks. |

The strategy is a controller decision, not proof of delivered power. Its attributes
include the decision reason, top-up status, live planned targets, blockers, and
actual battery readbacks. Top-up ownership takes priority over discharge strategy.

Home Assistant can display the translated label while Developer Tools and
templates show the raw state. For example, `preserve` means **Preserve charge**.
An enabled top-up switch can still be waiting without owning control. In that
case, the strategy follows native control, or shows `inactive` if none is armed;
check the top-up switch's status attribute for its waiting reason.

Read [how HEMS works](#how-hems-works), [everyday controls](#everyday-controls),
or [setup and updates](#setup-and-updates).

## How HEMS works

HEMS reads measurements, forecasts the quarter-hour result, and evaluates the
controls you enabled. The native battery controller determines actual power
within the permitted settings. Measured power feeds the next evaluation.

```mermaid
flowchart LR
    Home["Home energy measurements"] --> HEMS["HEMS<br/>Understand demand and choose battery use"]
    HEMS --> Battery["Batteries<br/>Store energy or supply the home"]
    Battery --> Home
    HEMS --> Status["Home Assistant<br/>Show the decision and actual power"]
```

Monitoring continues when controls are off. Appliance readings are optional
observations; HEMS does not pause or resume appliances. While top-up owns battery
control or is releasing it, ordinary discharge waits; peak protection can use
other eligible batteries.

### What HEMS tries to achieve

HEMS balances peak protection, household support, and keeping energy for
later. Marstek handles charging from solar surplus in Self Consumption. HEMS
uses fresh battery and meter readings for its discharge decisions.

```mermaid
flowchart TD
    HEMS["HEMS chooses how to use battery energy"]
    HEMS -->|Import peak needs support| Peak["Protect the quarter-hour target"]
    HEMS -->|Sustained household demand| Supply["Help supply the home"]
    HEMS -->|Energy should be kept| Preserve["Preserve charge"]
```

Peak protection takes priority over ordinary household support.
Off-peak top-up is a separate charging process, described below.

Before a live plan exists, the sensor reports `waiting`; an active planner with
no configured batteries reports `not_configured`. Peak support already owned by
HEMS can be retained or reduced after the forecast recovers. Turning off capacity
protection removes that path from the planner.

Ordinary demand includes the support already supplied by batteries: HEMS adds
measured battery discharge back to grid import, and subtracts battery charging.
For example, **800 W grid import + 500 W battery discharge = 1,300 W net household
demand**. Solar remains included in that net figure. This prevents battery support
from making the house appear to need less support on the next evaluation.

## Monitor: understand what is happening

HEMS reads entities already available in Home Assistant:

- **Grid meter:** current import/export and the total imported energy counter.
- **Batteries:** charge percentage, AC power, operating mode, and native limits.
- **Solar:** measured production, if configured.
- **Appliances:** optional power and operating-state sensors.

A **reading** is a value plus the time the source reported it. Old, missing, or
invalid readings stay unavailable; HEMS does not replace them with zero.

HEMS reacts to changes in the selected entities and reassesses every five
seconds. That timer checks freshness; it does not poll the hardware itself.

#### Which sensors do I need?

Setup requires just two meter inputs: **Grid power** and **Total electricity
imported**. The import counter measures energy used during each quarter-hour;
keep that source configured. Native demand, monthly peak, and tariff readings
are optional. Solar and appliance observations are optional too.

HEMS does not create copies of grid power, total imported energy, meter tariff,
monthly peak, or the capacity target. Read the original meter entities and use
the editable quarter-hour import target instead. Upgrading removes these five
retired HEMS entities; update any dashboards or automations that referenced them.
Their original meter inputs and the target setting remain available.

HEMS enables battery strategy, battery management, power, battery charge, capacity risk,
forecast, and required reduction sensors by default. Detailed calculations and
intermediate quarter-hour calculations are optional
diagnostics, disabled by default for new entities. Enable any you need from
**Settings → Devices & services → HEMS → Entities**.

The remaining diagnostic entities retain their enabled state after an upgrade,
so disable unwanted HEMS diagnostics there once.

#### What is a quarter-hour peak?

The **Quarter-hour import target** tells HEMS the average grid import you want
to stay below during each fixed 15-minute period, such as 12:00-12:15. The
default is **2,500 W**. Change it on the **HEMS device under Configuration**.
Capacity protection and off-peak top-up use this target.

For example, during 12:00-12:15:

| Time | Average grid import during that part |
| --- | --- |
| 12:00-12:05 | 4,000 W |
| 12:05-12:15 | 1,000 W |
| **Whole 15-minute period** | **2,000 W average: below the 2,500 W target** |

You can briefly import more than 2,500 W and still finish below the target.
HEMS forecasts the result as the quarter progresses. If the average is heading
above the target, battery support can help bring it down.

| Capacity risk | Plain meaning |
| --- | --- |
| Within target | The forecast fits the quarter's budget. |
| At risk | Import needs to fall to stay within the target. |
| Target already exceeded | Even stopping further import cannot undo energy already imported. |
| Waiting | A baseline or sufficiently stable data is still needed. |
| Stale | Required meter readings are missing or too old. |
| Meter conflict | Available meter evidence disagrees. |

A forecast is an estimate, not a guarantee that batteries can meet the target.

## Battery discharge control

**Automatic management** enables HEMS to adjust the discharge caps of configured
batteries already in **Self Consumption**. Enable **Capacity protection** to
also use eligible battery energy to reduce a forecast quarter-hour peak. HEMS
checks fresh readings, the supported discharge range and the applicable reserve
before each command.

HEMS normally adjusts native battery limits. A limit of 500 W allows discharge
up to 500 W; it does not force the battery to deliver exactly 500 W. The native
battery controller determines actual power.

For **Native self consumption**, HEMS allocates household demand plus **200 W of
headroom across the fleet**, preferring batteries with higher charge levels.
Marstek regulates actual output within those limits. For example, with 800 W per
battery and sufficient site allowance, 600 W demand allows one battery up to
800 W; 1,200 W demand allows 800 W from one and 600 W from another. The headroom
is a fixed fleet-wide allowance. Native and configured unit limits, combined
site limits and reserves still apply. No headroom is added when net demand is zero or negative, or to capacity
protection.

```mermaid
flowchart LR
    Decision["Strategy<br/>What HEMS decides"] --> Setting["Confirmed setting<br/>What the battery has accepted"]
    Setting --> Power["Measured power<br/>What the battery actually delivers"]
```

These are three different observations. A discharge limit permits power up to
that limit; measured power tells you how much the battery is actually supplying.

HEMS rechecks conditions just before each command and waits for the battery to
report the applied limit. If a command goes unconfirmed, HEMS waits 30 seconds
and makes a new decision from fresh readings. **Automatic management** stays on
through connection drops and external setting changes. Turn it off before
taking manual control.

#### Example: a large appliance starts

1. Grid import rises when an appliance starts using more power.
2. The live planner allows support for positive household demand, including small
   base loads, while keeping the **Peak protection reserve** (default **20%**).
3. The safety gate checks authority, charge levels, readings, and power limits.
4. If allowed, HEMS changes a battery discharge limit and checks the readback.
5. Measured battery power shows whether the battery is actually helping.

For example, **2,778 W total import** counts as **2,778 W** of household demand,
regardless of which appliances use that power. A quarter-hour forecast of **1,165 W** does
not prevent ordinary discharge. Battery charge levels and power limits still
determine how much support is available.

If the quarter-hour forecast exceeds the target, separate peak protection can
request support using its emergency reserve. Once the forecast recovers, existing
peak support can stay or decrease. This works the same for every source of demand.
If battery support is insufficient, HEMS may still exceed the target.

| Situation | Battery decision, subject to reserves and limits |
| --- | --- |
| Positive household demand, battery above its reserve | Allow ordinary discharge, including small loads. |
| Battery reaches its reserve, or no positive household demand | End ordinary discharge; use grid power as needed. |
| Quarter-hour forecast exceeds the target | Request peak protection discharge. |
| Solar surplus | Marstek charges in Self Consumption using its native settings. |
| Off-peak top-up enabled and eligible | Charge toward the configured top-up target if there is import headroom. |

## Everyday controls

| Control | What it does |
| --- | --- |
| **Automatic management** | Enables automatic battery discharge control. Turning it off leaves the separate top-up feature alone. |
| **Peak protection reserve** | The normal floor for ordinary discharge, default 20%. Enabled off-peak top-up can raise this floor. Peak protection uses its separate minimum. |
| **Capacity protection** | Allows managed batteries to help limit quarter-hour import. Turning it off keeps monitoring running. |
| **Off-peak battery top-up** | Separately enables overnight/weekend charging, subject to its own checks. |
| **Stop HEMS** | Disarms native controls and disables/releases HEMS top-up. Monitoring continues. |

Turning on a battery control requires a direct Home Assistant administrator
action.

**Automatic management and Off-peak battery top-up remember their on/off choices
across Home Assistant restarts and integration reloads.** Both start off on first
installation. Previously enabled controls wait for fresh readings and their
normal checks before resuming. The switches remain on while waiting. Top-up
also releases existing RS485 overrides and verifies normal operation before
following the configured off-peak window, power, and charge target.

Turning a switch off cancels its pending resume. **Stop HEMS** saves both off.
Changing the meter or battery fleet clears these saved choices. While Automatic
management is on, HEMS retries batteries automatically when their readings return.

Stopping HEMS relinquishes its authority. It is not a physical battery shutdown
and does not promise to undo every previously confirmed native setting.

### Peak protection reserve

**SOC** means state of charge: how full a battery is. **Peak protection reserve**
replaces Winter energy preservation, its five scheduled reserves, and the ordinary
power threshold and buffer. The normal reserve defaults to **20%**. Change it in
**HEMS device > Configuration**.

After the off-peak window ends, batteries topped up to 50% can supply household
demand, including small base loads, until they reach the normal 20% reserve.
Ordinary consumption then uses the grid. Solar surplus can recharge the batteries.
The existing fleet-wide 200 W cap headroom still applies; native controllers decide
actual output. Small charge-level margins and command settling avoid repeated switching.

**Capacity protection minimum charge** remains separate and defaults to **10%**.
Peak protection can use the energy between 20% and 10% when needed.
Once peak support ends, ordinary discharge returns to its applicable reserve.
During enabled off-peak hours, top-up can recharge any battery that falls below
its target when grid headroom allows.
The minimum charge cannot be set above the peak reserve. On upgrade, an existing
minimum above 20% is retained and becomes the initial peak reserve as well.

Manufacturer floors, observed native cutoffs, and unit/site power
limits still apply. The reserve is enforced by HEMS planning and discharge-stop
commands; it is not automatically written as a matching battery cutoff register.
It cannot guarantee an exact physical 20% floor during communication loss or
battery response delays. Sufficient energy and output power are both needed to
stay within the quarter-hour target. Appliance pausing is not implemented.

Retired winter and threshold options and their switch/number entities are removed
when the integration loads. The battery strategy attribute is now
`peak_protection_reserve_pct`, replacing `winter_reserve_pct`; update any templates
that used the old attribute.

### Solar charging

Leave the batteries in **Self Consumption** for native solar charging. Set each
battery's **Maximum charging power** in Marstek to **2,500 W** where that is your
intended native limit. HEMS leaves that setting and the native charge cutoff to
Marstek during normal operation. Off-peak top-up can temporarily lower the charge
limit and restore the previous value after handback.

Version 0.8 removes the Advanced battery safety approval forms and per-battery
switches on upgrade. HEMS carries forward previously saved numerical discharge
limits and minimum charge levels. Existing on/off choices are retained. The
upgrade leaves native battery settings as stored, so check the Marstek charge
limit once if the old solar controller had lowered it.

### Optional off-peak top-up

Top-up is a separate charging controller with its own switch and checks.
HEMS sets policy and supervises; Marstek performs the charging and stopping.
Ordinary household supply continues to use native Self Consumption with HEMS's
discharge limits.
Its current rules are:

- Weekdays: **22:00-07:00**; weekends: all day, using Home Assistant's local time.
- Configurable **100-2500 W** (default **800 W**), one battery at a time, starting
  with the lowest charge percentage. A stricter native charge limit still applies.
- Up to **5 percentage points** per step, toward the configurable **10-100%**
  target (default **40%**). Each step is armed as a native **Charge to SOC**
  command, rounded down to that battery's supported whole-percent range.
- Requires the expected controls on all three batteries, an idle eligible fleet,
  reliable readings, and enough quarter-hour import headroom.

While top-up is enabled and the off-peak window is open, HEMS stops ordinary
discharge until every configured battery reports charge at or above the top-up
target. The hold covers pauses between steps and waits for grid headroom. Once
all batteries reach the target, ordinary discharge uses the higher of the normal
reserve and the top-up target until the window ends. If a battery falls below the
target again, the hold resumes. Capacity protection keeps its separate minimum
and can still use eligible batteries to address a quarter-hour peak.

A confirmed active step may continue for less than **5 seconds from the quarter
boundary** while waiting for the first new-quarter energy evidence. The previous
quarter's last assessment must have passed the normal headroom check, and fresh
grid import including the active charge plus the **100 W** margin must stay below
the unchanged demand target. This allowance never starts a new charge or assumes
missing import energy is zero. New-quarter evidence immediately restores the
normal remaining-energy-budget checks. Stale or conflicting data, insufficient
headroom, or the fixed deadline stops the step through the normal release path;
the deadline is checked even when no further meter reports arrive.

```mermaid
flowchart LR
    Check["Off-peak time<br/>and room to charge?"] -->|Yes| Charge["Set the lowest battery's<br/>native SOC target and power"]
    Charge --> Reassess["Verify native stop<br/>release and reassess"]
    Reassess --> Check
    Check -->|No| Wait["Wait"]
    Wait --> Check
```

Charging also requires the switch to be enabled, batteries to be ready, and a
battery below the target charge. HEMS watches conditions throughout each step.
Turning top-up off stops the active step and releases control. If a stop cannot
be confirmed, HEMS retains ownership and retries after **30, 60, 120, then 300 seconds**,
continuing at five-minute intervals. Release retries continue when top-up is off
and outside off-peak hours. No other battery starts charging until fresh physical
reports confirm RS485 is off, Self Consumption (`anti_feed`) is restored, and
forced charging has stopped. Three failed release attempts create a Home Assistant
notification, cleared after recovery; failures are also logged. Command faults
that release successfully pause for 30 seconds before reassessing charging.
The **Off-peak battery top-up** switch attributes give
the detailed status when the strategy sensor reports `waiting`.

Capacity protection continues while a top-up handoff is pending. The battery
owned by top-up remains excluded from discharge commands until release is
verified, while other eligible batteries can provide peak support immediately.
Offline, unavailable, stale or charging batteries are also excluded individually;
this applies to any battery position and configured fleet size. The measured grid
already includes their physical flows. HEMS uses fresh eligible AC readings for
compensation and reserves site discharge allowance for excluded peers: their
known cap (or 800 W when unknown), increased for any higher fresh measured
discharge. Each responding battery must meet its SOC reserve, native discharge range and
cutoff checks. The combined installation limit still applies. Capacity status reports availability on the remaining eligible
batteries. Top-up retains ownership and retries its own release independently;
it cannot start another charge while any battery is discharging.

Temporary charge-power limits are restored only while their current readback
still matches the value HEMS set. A newer manual setting is preserved and reported
in a notification and the log. Unreadable limits keep recovery pending. On restart,
HEMS can release an existing override when saved top-up is enabled, but does not
guess the previous temporary power limit. When fresh readings show Self
Consumption and stopped charging, release goes directly to RS485-off.
Interrupted or unconfirmed charges still receive a standby stop before
RS485-off. If a direct Off command fails or fresh device reports cannot confirm
it, HEMS selects Standby, verifies idle AC power, explicitly writes Self
Consumption even when already selected, verifies that write, and retries Off.
This fallback requires fresh telemetry, the verified battery bindings, Standby,
idle AC power and a zero discharge limit. Recovery can also restore Self
Consumption from an idle Manual mode left by an earlier handover. HEMS never
selects Manual or modifies onboard schedules.
Every release requires fresh RS485-off, Self Consumption and idle AC readbacks
after the stop's settling period. HA's immediate post-write state cannot confirm
the handoff. RS485-off alone cannot confirm a stop. If
charging resumes or any required reading cannot be verified, HEMS retains
ownership, blocks the next top-up and retries recovery. These checks also apply
while restoring the temporary charge limit.

Marstek exposes two different SOC controls:

- `charging_cutoff_capacity` (44000) is the general charge cutoff, normally
  80-100% where supported. It cannot provide a 40% or 50% overnight limit.
- `charge_to_soc` (42011) is a separate RS485 charge/discharge-to-target command,
  exposed by Marstek Venus Modbus. The protocol says it stops at the requested
  SOC and switches out of the ordinary forced-charge/discharge mode. It is not
  a passive cutoff that can safely be assumed to remain active after writing
  `force_mode=charge` (42010).

See the [integration's register definitions](https://github.com/ViperRNMC/marstek_venus_modbus/blob/main/custom_components/marstek_modbus/venus/components.py)
and the [vendor protocol, page 3](https://duravolt.nl/wp-content/uploads/Duravolt-Plug-in-Battery-Modbus.pdf#page=3).
A [Venus E v3 firmware report](https://github.com/sphings79/marstek-modbus-suite/issues/10)
also describes `force_mode` reading standby after a target write while power
continues flowing. A standby register alone therefore does not prove a stop.

For Venus E v2 and v3, enable **Charge to SOC** in the Marstek integration on
each battery, alongside **RS485 control mode**, **Set charge power** and
**Force mode**. The existing native maximum charge/discharge controls must also
be available. Missing or stale target controls pause new charging, while stop
and recovery remain available. No unbounded forced-charge fallback is used.

At the start of each step, HEMS sets and verifies the native power ceiling,
enables RS485, verifies standby, sets charge power, then sends `charge_to_soc`
as the final start command. It does not send `force_mode=charge` afterward or
continually rewrite the target. A fresh target readback and measured charging
are required. The battery stops at the programmed step target; HEMS checks
that power has settled before handing back control. A watchdog stops/releases
the battery if native completion is unconfirmed within the readback timeout
(35 seconds), or earlier if charging conditions become unsafe.

The target command is not restored to an old value after release: writing a
previous 100% target would be another charging command, not a harmless rollback.
Changing a target or other managed control externally triggers release and
reassessment. If a target is below the battery's advertised minimum (often
12% or 13%), HEMS reports the unsupported range instead of silently raising it.
Lowering the household target below an armed step immediately releases that
step, even if SOC has not yet reached the new target.

The switch's `native_target_charge_pct` attribute shows the active native step.
Actual target-stop behavior still depends on the installed firmware. Local
simulations verify controller behavior and command ordering, not physical E v2/v3
firmware. HEMS retains active supervision and release retries for that reason.

The time window is currently defined in code. The meter's tariff
register does not prove that these hours match your electricity contract.
Set **Off-peak top-up charging power** on the HEMS device to change the requested
charging power. The value is saved across restarts. If a charging step is already
active, it finishes or releases control using its original power; the next step
uses the new setting. The top-up switch attributes show the configured and active
power separately. Changing this setting does not enable top-up or disarm ordinary
automatic battery management.
Set **Off-peak top-up target charge** on the HEMS device to change the charge
percentage. It is saved across restarts. Lowering it during charging wakes the
controller and releases control if the battery is already at or above the new
target. Raising it leaves the current five-point step unchanged and allows later
steps toward the higher target. Native battery cutoffs are not raised by this
setting. Changing the target does not enable top-up or disarm ordinary discharge.
Ordinary discharge commands wait while HEMS top-up owns battery control or is
releasing it. Peak protection can still dispatch to other eligible batteries.

## What to look at first in Home Assistant

Start with these entities; the display language and any custom names may differ.

| Entity | Use it to answer |
| --- | --- |
| **Battery strategy** | What has the real controller decided? |
| **Battery management** | What is real control doing or waiting for? |
| **Capacity risk** | Is this quarter forecast to exceed the target? |
| **Predicted final quarter average** | What average import is currently forecast? |
| **Grid import power / Grid export power** | What is happening at the meter now? |
| **Battery discharging power / Battery charging power** | Are the batteries actually supplying or absorbing power? |

**A strategy decision, a confirmed setting, and measured power are different things.**
For example, a confirmed discharge cap without measured discharge means the
setting was accepted, but the battery is not yet observed supplying that power.
The **Managed discharge limit** sensor shows the combined cap available to HEMS.

## Setup and updates

HEMS uses existing Home Assistant integrations and entities. It does not open its
own Modbus connection. Typical inputs come from HomeWizard P1, `marstek_modbus`,
and Home Connect or appliance power sensors.

The grid power sensor and cumulative import-energy sensor are required. Other
meter diagnostics, solar, and load inputs are optional, but missing inputs can
block decisions that depend on them. Battery configuration currently accepts
no batteries for meter monitoring, or exactly **three** compatible Marstek devices.
Capacity planning and dispatch handle any configured fleet size, including
partial availability. Setup and top-up remain specific to the three-device
Marstek installation; this is not yet a general controller for other brands.

In HEMS setup/options, select the meter entities and configure the battery, solar,
and appliance inputs you have. Verify readings before enabling live control.
Use the household switches on the HEMS device when you want to enable control.

### Are entity IDs hardcoded?

Some IDs, such as `sensor.p1_meter_power` and household appliance plug IDs, are
setup suggestions. Runtime meter/appliance/solar reads use the configured IDs.
Marstek entities are resolved from selected devices and registry metadata.

If you rename a configured meter, solar, or appliance entity, check its HEMS
selection afterward: those mappings are stored as entity-ID strings. Marstek
bindings are discovered again at integration setup. HEMS's own entity unique IDs
identify each output independently of its display name. The live strategy has
its own unique ID, ending in `_live_battery_strategy`.

The removed strategy and load-coordination outputs need manual registry and
dashboard cleanup if they are still present. Startup cleanup covers only the
older duplicate meter outputs and former car-monitoring bindings/entities;
entities belonging to other integrations are left in place.

### Install or update through Marketplace

After a GitHub release is published, open **Settings > Marketplace > Add from
link** and enter `https://github.com/nassereb/ha-hems`. Connect GitHub if prompted,
then install HEMS. The repository must be public. Marketplace installs the
`hems.zip` release asset; tests, development scripts, and GitHub workflows are
not part of that installation. Restart Home Assistant after updating HEMS.

For an existing manual installation, first press **Stop HEMS**, let top-up release
control, and back up the Home Assistant configuration and deployed HEMS folder.
Move the old code folder outside `custom_components`, install the release through
Marketplace, and restart. Keep the existing HEMS integration entry and `.storage`
configuration. Check logs, readings, and settings before re-enabling control.

Later releases appear through Marketplace's update entity. Install the update,
restart Home Assistant, and check readings. The two household control switches
resume their saved choices when the normal checks pass.

### Deploy manually

The integration belongs at `/config/custom_components/hems/`. If you use a
Windows network share, open the equivalent folder on your Home Assistant host.

1. Press **Stop HEMS** and allow any active top-up to release control.
2. Back up the deployed `hems` directory outside `custom_components`.
3. Replace its contents with this repository's integration files and folders.
   Exclude `.git`, `tests`, and `__pycache__`. Include the subfolder `__init__.py`
   files and `manifest.json`; avoid creating an extra `hems/hems` directory.
4. Restart Home Assistant, then check HEMS logs, measurements, and control status.
5. Re-enable the controls you use once readings and battery settings are understood.

A clean replacement matters: old root modules such as `models.py` have moved into
packages. Keep the existing Home Assistant integration entry; replacing the code
does not require deleting its saved configuration or adding it again.

## If HEMS is waiting or paused

| What you see | First thing to check |
| --- | --- |
| Monitoring only | Is Automatic management enabled, and is a battery reporting in Self Consumption? |
| Meter data stale / waiting | Are the selected meter sensors reporting, and has a usable quarter baseline formed? |
| Waiting for Self Consumption | Is a battery in Manual or Trade mode? HEMS does not automatically take over those modes for ordinary discharge. |
| Waiting for fresh battery readings | HEMS will resume automatically when the battery reports its current setting and power. |
| Peak support cap confirmed, no discharge measured | The cap is accepted; check actual battery power and native operating conditions. |
| Top-up waiting | Check its time window, fleet state, control entities, and available import headroom. |

## For developers: where to start reading

Follow this path first:

```text
HemsCoordinator.refresh_snapshot()
  -> HemsTelemetry.read(now)             Collect one TelemetrySnapshot
  -> CapacityEngine.observe()            Forecast the quarter
  -> LiveControlPipeline.observe()       Produce LiveControlResult, when armed
  -> OffPeakTopUp.observe()               Assess separate charging process
  -> Publish HemsState                   Update Home Assistant entities
```

Control uses the collected inputs during an evaluation. Before a native
write, `NativeExecutor` calls `HemsCoordinator._live_frame()` to collect **new**
readings, then rechecks the allowed change. It does not trust a cached dashboard
snapshot as authority to write.

| File or directory | Responsibility |
| --- | --- |
| [coordinator.py](coordinator.py) | Connect the components, entity listeners, lifecycle, and state publication. |
| [telemetry/collector.py](telemetry/collector.py) | `HemsTelemetry`: one collection entry point. |
| [telemetry/meter.py](telemetry/meter.py), [telemetry/marstek.py](telemetry/marstek.py), [telemetry/loads.py](telemetry/loads.py) | Read and normalize the respective sources. |
| [planning/capacity.py](planning/capacity.py) | `CapacityEngine`: import budget and forecast. |
| [planning/live_battery.py](planning/live_battery.py) | Battery reserves, discharge cap allocation, and selection of the next native command. |
| [control/manager.py](control/manager.py) | `BatteryControlManager`: operator actions and status. |
| [control/executor.py](control/executor.py) | `NativeExecutor`: serialized writes and confirmation; `MarstekServiceAdapter`: HA service translation. |
| [control/top_up.py](control/top_up.py) | `OffPeakTopUp`: separate charging ownership and recovery. |
| [models/telemetry.py](models/telemetry.py), [models/state.py](models/state.py) | Input snapshot and published live results. Other `models/` files define shared data. |
| `sensor.py`, `number.py`, `switch.py`, `button.py` | Home Assistant entity presentation and operator controls. |
| `__init__.py`, `manifest.json`, `config_flow.py` | Integration loading, metadata, setup, and options. |

In `HemsState`, `state.live` contains the real planner result and control authority.

### Run the tests

From this directory, with Python 3.14 or newer:

```sh
python -B -m unittest discover -s tests -v
```

Tests cover the planners, appliance-independent battery decisions, reserves, manual settings changes,
automatic recovery after a failed write or restart, Stop HEMS, telemetry freshness, coordinator
wiring, and real control diagnostics. Home Assistant services, storage, and selected
framework boundaries are stubbed; the tested policy, telemetry, manager, and
executor code is real.

**These tests do not establish full Home Assistant startup or hardware behavior.**
Verify those in the deployed installation before relying on live operation.

### Publish a release

The workflow in [release.yml](.github/workflows/release.yml) validates every push
to `main` and pull request. It runs the unit tests and builds an integration-only
ZIP. Publishing is a separate job that runs only after validation succeeds.
Release ZIPs are generated by GitHub Actions; do not build or distribute local
release ZIPs. See [AGENTS.md](AGENTS.md) for the repository's agent instructions.

To publish the first release:

1. Push the release setup commit to GitHub: `git push origin main`.
2. Open **Actions > Validate and release HEMS > Run workflow**.
3. Select **main** and run it.
4. Wait for validation and publishing to finish. The workflow creates the tag and
   GitHub release using the version in `manifest.json`, attaches
   `hems.zip`, and generates release notes. Review those notes for onboarding or
   migration instructions before asking others to install.

For each later release, update `manifest.json` to a new `X.Y.Z` version, commit,
push, and run the workflow again. Existing releases are left unchanged; rerunning
the same version does not replace its files. Normal pushes to `main` only validate
the code and do not publish a release.

Alternatively, push a version tag such as `0.7.17` on the version-bump commit.
The tag must match `manifest.json` exactly, without a `v` prefix. The workflow
tests that tagged code and publishes its release automatically.

The workflow uses GitHub's built-in `GITHUB_TOKEN` with release-write permission
only in the publishing job; no personal access token or extra repository secret
is needed. GitHub Actions must be enabled and permitted by your repository or
organization settings. Actions are pinned to specific commits.

Run the unit tests locally as described above; package tests use temporary
archives for validation only. The GitHub workflow creates `dist/hems.zip` for
the release. That generated directory is ignored by Git.

Brand assets are `brand/icon.png` (256x256) and `brand/icon@2x.png` (512x512),
with transparent backgrounds. Packaging checks their sizes and includes both
files. Installed Home Assistant branding and the Marketplace catalog's branding
are separate; a custom repository added by link may still show a placeholder in
the Marketplace listing.
