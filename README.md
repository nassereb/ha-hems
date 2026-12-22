# HEMS for Home Assistant

HEMS monitors household electricity use and forecasts average grid import for
each 15-minute period. With compatible Marstek batteries, it can also support
household loads, reduce import peaks, and charge from the grid during off-peak
hours. You can start with just a meter.

## Install

In Home Assistant, open **Settings → Marketplace → Add from link**, enter
`https://github.com/nassereb/ha-hems`, and install HEMS from a published
[GitHub release](https://github.com/nassereb/ha-hems/releases). Restart Home
Assistant after installing or updating.

For a manual install, extract the published `hems.zip` so that
`manifest.json` is at `/config/custom_components/hems/manifest.json`, then
restart Home Assistant. Before replacing a manual installation, press
**Stop HEMS**, wait for any active top-up to release battery control, and back
up the old integration directory outside `custom_components`. Keep your
existing HEMS integration entry and replace the old code directory as a whole.

## Set up

1. Open **Settings → Devices & services → Add integration** and select **HEMS**.
2. Select **Grid power** (positive for import) and **Total electricity
   imported** (a cumulative energy counter) from the same meter.
3. For battery control, select one or more compatible Marstek devices from
   the Marstek Venus Modbus integration (`marstek_modbus`). Leave the battery
   selection empty for meter-only monitoring.
4. Use the integration options to add measured solar production or appliance
   readings if you want to monitor them.

Battery controls start off on first installation. Check your readings, then
enable the features you want on the HEMS device.

## Controls

| Control | What it does |
| --- | --- |
| **Automatic management** | Adjusts discharge limits for batteries in **Self Consumption** to support household demand. Ordinary discharge uses the **Peak protection reserve**, which defaults to **20%**. |
| **Capacity protection** | Lets automatic management reduce a forecast import peak, using a separate **Capacity protection minimum charge** that defaults to **10%**. |
| **Off-peak battery top-up** | Separately enables grid charging during the off-peak window when the meter shows enough import headroom. |
| **Stop HEMS** | Turns off automatic management and off-peak top-up, releases any active top-up, and keeps monitoring. |

The **Quarter-hour import target** defaults to **2,500 W** and applies to
average import over each fixed 15-minute period. A brief spike can still fit
within the target. Capacity protection and top-up both use this setting.

Marstek handles solar charging in **Self Consumption**. HEMS sets a discharge
limit, and the battery determines its actual output within that limit.
**Automatic management** and **Off-peak battery top-up** remember their switch
settings across restarts and wait for fresh readings before resuming.

### Off-peak top-up

Top-up runs from **22:00 to 07:00** on weekdays and all day on weekends, using
Home Assistant's local time. It charges one battery at a time, starting with
the lowest charge level. The charging power and target default to **800 W**
and **40%** and can be changed on the HEMS device.

For each battery, expose **Forcible Charge Power**, **RS485 control mode**, and
**Force mode** in the Marstek integration. HEMS sets the forcible wattage and
selects **Charge**. It watches the battery's state of charge, then stops the
charge at its target and returns the battery to **Self Consumption**. The
battery's **Max Charge Power** still caps charging and stays at its configured
value for solar charging. [Charging modes](ARCHITECTURE.md#venus-e-charging-modes)

Before upgrading from **0.8.9** or earlier, use **Stop HEMS** and wait for any
active top-up to finish handing control back. If an earlier version left the
battery's **Max Charge Power** at its top-up wattage, set it back to your normal
solar charging limit in the Marstek integration.

When top-up is enabled, ordinary discharge waits during the charging window
until all batteries reach the top-up target. It then uses the higher of the
top-up target and the ordinary reserve until the window ends. Capacity
protection can still use eligible batteries.

## Check what HEMS is doing

| Entity | What to look for |
| --- | --- |
| **Battery strategy** | The current control decision. |
| **Battery management** | What the controller is doing or waiting for. |
| **Capacity risk** and **Predicted final quarter average** | Whether the current quarter is forecast to exceed the target. |
| **Grid import power** and **Grid export power** | Current power at the meter. |
| **Battery discharging power** and **Battery charging power** | What the batteries are actually delivering or absorbing. |

If HEMS is waiting, check that the selected meter and battery entities are
reporting fresh readings and that the batteries are in **Self Consumption**.
For top-up, check the switch's status attribute for the reason it is waiting.

## Development

Read [How HEMS works internally](ARCHITECTURE.md) for a tour of the code with
diagrams of measurement, forecasting, and battery control.

Run the tests with Python 3.14.

```sh
python -B -m unittest discover -s tests -v
```

[GitHub Actions](.github/workflows/release.yml) validates changes and publishes
`hems.zip` on a version-tag push or a manual run from `main`. The tag must
match the version in [manifest.json](manifest.json) exactly.
