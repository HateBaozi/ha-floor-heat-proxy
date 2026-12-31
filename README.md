# Floor Heat Proxy

Home Assistant custom integration for floor-heating climate proxy entities.

This integration keeps your existing `climate.*` room entities and Lovelace cards, but moves actual heating control into Home Assistant helpers, templates, automations, and scripts.

## What It Does

- Exposes a thin `climate` entity for each room
- Reads `current_temperature`, `temperature`, `hvac_action`, `preset_mode`, and `hvac_mode` from helper-backed entities
- Writes target temperature, enable state, and preset changes back to helpers
- Lets existing climate cards keep working while you replace `generic_thermostat` with your own curve-based control logic

## Installation

### HACS

1. Add this repository as a custom integration repository in HACS.
2. Install `Floor Heat Proxy`.
3. Restart Home Assistant.

### Manual

Copy `custom_components/floor_heat_proxy` into your HA config directory and restart Home Assistant.

## YAML Configuration

Add entries to `climate.yaml`:

```yaml
- platform: floor_heat_proxy
  name: 主卧地暖
  unique_id: floor_heat_proxy_zhu_wo
  temperature_sensor: sensor.lumi_cn_lumi_158d00041f4592_v1_temperature_p_2_1
  target_temperature_entity: input_number.floor_heat_zhu_wo_target_temp
  enabled_entity: input_boolean.floor_heat_zhu_wo_enabled
  preset_entity: input_select.floor_heat_zhu_wo_preset
  predicted_temperature_entity: sensor.floor_heat_zhu_wo_predicted_temp
  heat_demand_entity: binary_sensor.floor_heat_zhu_wo_heat_demand
  hvac_action_entity: sensor.floor_heat_zhu_wo_hvac_action
  valve_switch_entity: switch.shuse_cn_2208034478_sskg6_on_p_3_1
  sensor_valid_entity: binary_sensor.floor_heat_zhu_wo_sensor_valid
```

See:

- [examples/climate.yaml](examples/climate.yaml)
- [examples/packages/floor_heat_curve.yaml](examples/packages/floor_heat_curve.yaml)

## Expected Helper Model

For each room the integration expects:

- `input_number.floor_heat_<room>_target_temp`
- `input_boolean.floor_heat_<room>_enabled`
- `input_select.floor_heat_<room>_preset`
- `sensor.floor_heat_<room>_predicted_temp`
- `binary_sensor.floor_heat_<room>_heat_demand`
- `sensor.floor_heat_<room>_hvac_action`
- `binary_sensor.floor_heat_<room>_sensor_valid`

The package example includes the complete helper, template, automation, and script structure for all 8 rooms.

## Presets

Default preset temperature mapping:

- `away`: `18.0`
- `comfort`: `23.0`
- `home`: `22.0`
- `sleep`: `21.0`
- `none`: leave target temperature unchanged

You can override those values per entity in YAML with `preset_temperatures`.

That room mapping is the only source of preset temperatures. Both `climate.set_preset_mode` and a change to the room's `input_select` apply it; there is no second package automation with global preset temperatures. For example:

```yaml
  preset_temperatures:
    away: 22.0
    comfort: 23.5
    home: 23.0
    sleep: 22.5
```

Startup, helper restoration, and attribute-only updates do not reapply a preset over a manually chosen target. To explicitly reapply the current preset, call `climate.set_preset_mode` again. Selecting the same option directly on an `input_select` does not emit a state change. `none` leaves the target unchanged. Preset writes are serialized and stale selection events are ignored.

## Automatic Control and Maintenance

The package exposes `input_boolean.floor_heat_automation_enabled`, named **地暖自动控制接管（维护）**. It starts `off` on its first installation. Complete Home Assistant configuration validation, check the room mappings and restored settings, and then explicitly turn it `on` to let the coordinator operate the hardware.

Turning this helper `off` pauses automatic control; it does **not** request shutdown of the boiler, pump, or valves. Use room climate controls to remove heating demand while the coordinator remains enabled when a coordinated shutdown is required. Once enabled, the maintenance helper restores its previous value across restarts.

Room targets, room enable states, presets, and adjustable control parameters no longer have YAML `initial` values that overwrite restored settings. Existing installations retain their helper state. A new installation has no saved values: set room target temperatures, enable the intended rooms, and review all control parameters before enabling automatic control.

## Heating Coordination

The first control revision changes how room demand, valves, the boiler, and the circulation pump agree on their state:

- Room demand uses separate start and stop conditions (hysteresis), retaining active demand while appropriate instead of reusing the start threshold on every evaluation. Opening a valve no longer immediately cancels demand merely because the prediction gains a residual-heat bias.
- Minimum valve on/off times use actual switch feedback and the recorded last transition, including manual switch/group operations. Sending a command alone does not start the timer.
- Boiler permission requires an enabled room with valid temperature data, sustained demand, and a valve whose `on` feedback has persisted for the configured opening delay. `input_number.floor_heat_boiler_start_delay_sec` now controls that delay. The previous installation used **180 seconds**; review or restore this value before activation. Switch feedback plus a delay is an estimate of actuator readiness, not physical flow measurement.
- The final usable valve is kept open until the boiler reports `off`, its external-pump signal reports `off`, and the circulation-pump switch reports `off`. An unknown or unavailable state does not count as confirmation. A valve can close while another demanded valve has already completed its opening delay.
- The circulation pump follows the boiler's external-pump signal and available open valves. The old unused 8-minute boiler-stop and 12-minute pump-stop helpers are removed; this revision adds no assumed hydraulic run-on delay.

`script.floor_heat_reconcile` is the single coordinator. Its automation responds to state changes, Home Assistant startup, and a 30-second periodic check so device recovery or a missed event can be reconciled. Both use `mode: single` to prevent overlapping executions; a trigger received during an active run is covered by a subsequent periodic check.

Each valve, boiler, or pump command uses `floor_heat_proxy.device_command`. Version 0.3.5 gives the service call and its feedback check a **shared five-second budget**, rather than waiting five seconds twice. The action returns the unused part of that budget to the YAML feedback wait. A timeout requests cancellation without waiting indefinitely for it; any still-pending call stays tracked and cannot be duplicated for that entity. Other devices continue through the coordinator. The next state change or 30-second periodic check reevaluates the required action. There is no integration reload, Home Assistant restart, retry limit, or new lockout policy.

`floor_heat_proxy.command_result` counts unconfirmed attempts by Home Assistant device ID, so the upstairs manifold's four switches share a notification. The fourth unresolved failure creates one persistent HA notification and a warning log; further failures continue retrying without creating duplicate notifications. A successful channel resets its own failure streak; it does not erase another channel's unresolved failures. Once all failed channels on a device have confirmed success, its notification clears. Counters are in memory and restart from zero when HA restarts. Missing registry entries fall back to the entity ID. Existing unavailable-device warnings remain separate.

Heating demand remains separate from valve state. With no usable room demand, the coordinator first requests boiler shutdown, follows the external-pump signal to stop the circulation pump, and only then closes the last valve. A failed valve close does not keep the boiler or pump running or create new heat demand. Subsequent coordination runs continue trying to close an on valve even when demand remains off. Unavailable entities are reevaluated on recovery; an unavailable state is never mistaken for confirmed closure. Hardware service return values alone are not physical flow measurements.

Before requesting a valve to close, the coordinator sets its persistent `input_boolean.floor_heat_<room>_closing` helper (关闭待确认). Until actual `off` feedback clears that flag, the valve cannot grant boiler permission or count as an alternative open path, even if its switch still reports `on`; other necessary valve paths remain open. Periodic checks also clear the flag when they observe `off`, covering feedback missed during a Home Assistant restart.

## Temperature Trend and Residual Heat

The package fits each room's current valve phase. A closed valve uses its recent falling room temperatures to decide when to request heat. An open valve uses temperature increases and confirmed heat delivery since that opening to decide when to release demand. The predicted value shown by the climate entity follows this same calculation. Inspect `sensor.floor_heat_<room>_model` and its `phase_forecast` attribute for the phase, forecast source, slope in °C/hour, effective response lag, learned cycle count, start request and temporary preheat hold. The source is `observed` when the model can only report the measured temperature.

**Valve closed.** At least two consecutive independent drops must total 0.2 °C and span 20 minutes to four hours. The last change must be within 90 minutes. The fit uses a linear regression on the timestamped readings and a held endpoint at the evaluation time. Repeated unchanged readings weaken the extrapolation as the room flattens. The room can request heat if its projected temperature at the end of its response lag falls below the current target. The projected drop is capped at 0.5 °C. At or above target, the latest lower step must persist for 20 minutes. Below target the main and children's bedrooms accept a qualified decline immediately, and the other rooms wait 20 minutes. The original deep-temperature threshold remains available if a sustained fit cannot yet be established.

The response lag is the estimated time from a valve opening to the coldest part of that heating cycle. A source sensor reports discrete changes. The observed time of the low and the first confirmed rise bound that turning point. Each qualifying cycle contributes the midpoint of this interval. The sensor retains up to seven completed cycles from the previous 30 days and uses their median. While fewer than three completed cycles are available, the room's starting value supplies the missing observations up to three. Confirmed cycles survive a restart. Incomplete cycles and phase-specific slope data restart with fresh evidence.

A rise of at least 0.1 °C above the observed low must begin while the valve is open. A further 0.1 °C rise while still open can confirm it immediately. Otherwise, the next valid observation at or after 20 minutes from the first rise can confirm that it held, even when the valve has already closed. A return below the rise threshold, a target change, invalid readings, or a gap longer than five minutes breaks the pending confirmation after closure.

| Room | Initial response lag |
| --- | ---: |
| 主卧 | 50 min |
| 儿童房 | 60 min |
| 老人房 | 50 min |
| 书房 | 50 min |
| 餐厅 | 70 min |
| 起居室 | 50 min |
| 大厅 | 60 min |
| 玩具房 | 50 min |

**Valve open.** A qualified preheat request can open the valve above target. Once open it keeps that admission until the room warms 0.1 °C from the low since opening, the target is lowered, a required input becomes invalid, or the expected response lag plus 15 minutes expires. Raising the target preserves an active admission. At or above target, this hold also expires after 90 minutes without a new lower reading, counted from valve opening or the most recent measured drop. A later ordinary cycle can continue heating below target. A retained valve whose demand has already been released cannot create another request while it is waiting for the plant to finish shutting down.

The warm fit uses at least three distinct rising temperatures reported during this opening's confirmed heat delivery, spanning at least 15 minutes and a total rise of at least 0.2 °C. It projects the median pairwise rise rate over the configured prediction horizon, up to 45 minutes and a 0.35 °C correction. While readings are sparse, `delivery_estimate` can use heat contributed by this same opening. Once minimum valve-on time is satisfied, ordinary demand ends when the projection reaches target, the measured temperature reaches the stop margin, or an observed rise brings the room within 0.2 °C of target. The main bedroom can also end demand when the heat delivered in this opening projects a temperature within 0.1 °C of target, room temperature is within 0.35 °C of target and a measured rise after confirmed delivery shows at least 0.06 °C/hour. Actual room temperature reaching target ends ordinary demand immediately. Room setpoint changes reevaluate the current physical trend against the new target. A change during a valve-to-trough calibration cycle discards that incomplete timing observation. Each room's valve off time, boiler opening delay and final-valve protections continue to apply.

After a heated cycle closes its valve, `coasting_after_close` can hold off a new request for up to 60 minutes. A new lower room reading, a change to the target, or a deficit greater than 0.5 °C releases the hold.

### Comfort forecast and outdoor temperature

The eight example room sensors expose a separate `comfort_forecast` attribute. In Home Assistant, open Developer Tools → States and select a room model such as `sensor.floor_heat_er_tong_fang_model`. Observe its `action` and `reason` alongside the room's actual heat demand and valve feedback.

All eight rooms support live predictive control through per-room helpers `input_boolean.floor_heat_<room>_predictive_control` (for example, `input_boolean.floor_heat_er_tong_fang_predictive_control`, 儿童房地暖预测实控). Turning a room's helper on selects the comfort forecast for new heat requests below that room's target. Turning it off selects the original policy immediately. The `control_policy` attribute on `binary_sensor.floor_heat_<room>_heat_demand` shows the selected policy (`comfort`, `legacy`, or `unavailable`). These helpers restore their selection across restarts. All eight rooms share the same valve, pump and boiler coordinator.

When a room runs in predictive (`comfort`) mode, a room reading over four hours (`14400` seconds) old or a model heartbeat over three minutes old withdraws that room's demand. Recovery requires valid feedback and a fresh, consistent decision. A valve retained open for a safe plant shutdown cannot generate a new heat request from a forecast to keep heating. To evaluate comfort control at a 22 °C target, compare the time below 21.7 °C per valid observation hour and the observed peak after each confirmed valve closure against 22.3 °C. Record missing follow-up separately from closures with an observed peak.

The target is the center of the forecast range. Each sensor accepts `comfort_half_band`, in °C (default `0.3`), `comfort_max_report_age_seconds` (default `14400`, capped by `max_source_age_seconds`), and an optional per-room `residual_cap` (in °C, overriding the shared `residual_cap_entity` when calibrated per room). While the valve is closed, `trough_open_now` and `trough_if_wait` estimate the minimum room temperature if heating starts now or after `wait_minutes`. The wait is half the room's response lag, bounded to 10–30 minutes. Distinct cooling readings, recent warming, accumulated shortfall across fresh reports and post-close heat inform the recommendation. While the valve is open, `peak_close_now` uses the estimated heat already delivered. `peak_if_continue` includes additional delivery over the same wait while heating is confirmed. Missing estimates are null. Beyond 90 minutes without a temperature change, cooling-slope extrapolation and shortfall accumulation are suppressed while active heating and lower-bound protection remain available until `comfort_max_report_age_seconds` expires.

For this diagnostic, set `outdoor_temperature_entity` on a room sensor configured with a response lag. The example uses measured air temperature from Colorfulclouds for Beijing. A reading must have a recognized temperature unit and an update within three hours. The model compares indoor-only drift with drift conditioned on the indoor–outdoor temperature difference, using completed valve-off observation intervals for that room. It considers both falling and rising temperatures. Weather must improve predictions made before the observed outcomes and the current temperature difference must fall within the learned range. Inspect `outdoor_c`, `outdoor_status`, `weather.weather_validation_count` and `weather_used` to see the evidence and whether it contributed to a particular recommendation. Completed samples persist in a separate private Store per room.

### Existing thermal diagnostics

The thermal sensor also maintains the rolling 10/30-minute diagnostics and residual estimate described below. Installations using older packages and sensor configurations without a response lag continue publishing the original forecast. For the eight-room package, `phase_forecast` identifies the values the controller uses.

The second revision adds one read-only `floor_heat_proxy` sensor platform per room. `sensor.py` handles Home Assistant events, source validity, and persistence; `thermal_model.py` calculates the estimates. The existing `sensor.floor_heat_<room>_predicted_temp` and 10/30-minute slope entities retain their interfaces and read the new model. The 16 old snapshot helpers and three snapshot automations are removed from the package.

Temperature samples are admitted at most once per minute with their actual timestamps. Ordinary least-squares regression estimates the 10- and 30-minute slopes in °C/min, avoiding the previous fixed snapshot denominator and periodic reset. The short window needs at least six samples covering five minutes; the long window needs at least 16 samples covering 15 minutes. When both are available, the trend uses 70% of the short slope and 30% of the long slope; otherwise it uses the available window. A three-minute exponential moving average smooths that trend. The projected trend is bounded to ±0.05 °C/min.

During history warm-up, unavailable slopes stay unavailable instead of reporting zero. A valid current temperature can still produce a prediction using the current temperature plus any retained residual heat. Invalid, missing, non-finite (`NaN` or infinity), stale, or quarantined abrupt-jump measurements do not become a temperature of zero. They make the prediction unavailable, pause room demand, and make the climate entity's `control_ready` false. Existing coordinated shutdown and final-valve protections still apply. A sustained new temperature level can be accepted after the model's settling checks; transient spikes do not become a new trend.

Residual heat is a bounded temperature estimate, not a fixed bias added as soon as a valve opens. It accumulates only while all four observed states agree: this room's valve is `on`, the boiler is in `heat` mode, the boiler's external-pump signal is `on`, and the circulation-pump switch is `on`. During confirmed heating it approaches the configured residual cap exponentially with a 30-minute time constant. Otherwise it decays with a 60-minute time constant. After one time constant, the estimate has covered about 63% of the distance to its heating cap, or retained about 37% while cooling. These states provide evidence consistent with heat delivery; they do not measure burner operation or water flow.

To avoid counting the same warming twice, a positive trend projection and residual heat contribute their larger value rather than their sum. A falling trend is offset by retained residual heat. The complete correction to the current temperature is bounded to ±1 °C. The existing prediction-window and residual-cap helpers remain adjustable: this installation's starting values are 25 minutes and 0.25 °C. The latter helper keeps its entity ID, `input_number.floor_heat_residual_bias`, and is now labeled **地暖余热上限**.

Each room keeps its recent samples and residual estimate in its own private Home Assistant `Store`. On restoration, elapsed downtime only decays residual heat; the model never assumes heating continued while Home Assistant was stopped. If restored history is present and the temperature source has not yet recovered during Home Assistant startup, the sensor can wait up to 300 seconds without publishing a prediction. Source validity still uses the original `last_updated` age rule, with a five-hour default limit. Sampling the currently held value once per minute does not count as a new device report or refresh that timestamp.

The package includes eight sensor configurations. The main bedroom uses the following model settings.

```yaml
sensor:
  - platform: floor_heat_proxy
    name: floor_heat_zhu_wo_model
    unique_id: floor_heat_zhu_wo_model
    response_lag_minutes: 50
    warm_stop_advance: 0.1
    target_temperature_entity: input_number.floor_heat_zhu_wo_target_temp
    enabled_entity: input_boolean.floor_heat_zhu_wo_enabled
    automation_enabled_entity: input_boolean.floor_heat_automation_enabled
    temperature_sensor: sensor.lumi_cn_lumi_158d00041f4592_v1_temperature_p_2_1
    valve_switch_entity: switch.shuse_cn_2208034478_sskg6_on_p_3_1
    boiler_entity: climate.vaillant_plus_g9c9oxe7o9x7rp6h67ocnc_climate
    pump_entity: switch.lumi_cn_lumi_158d0001a5d316_v1_on_p_2_1
    pump_signal_entity: binary_sensor.wei_neng_wai_zhi_beng
    prediction_horizon_entity: input_number.floor_heat_prediction_horizon_min
    residual_cap_entity: input_number.floor_heat_residual_bias
    charge_minutes: 30
    decay_minutes: 60
    smoothing_minutes: 3
    max_correction: 1
    max_source_age_seconds: 18000
    cooling_hold_minutes: 0
```

Charge, decay, smoothing, and correction limits can be configured separately for each room. The 30/60/3-minute defaults are conservative, uncalibrated starting points. Normal heating data is still needed to tune them to the building and actuators; the model does not establish prediction accuracy or energy savings by itself.

## Local Heating Archive

The optional archive supports comparing the pre-heating baseline with normal heating cycles and later calibrating the trend and residual-heat model. Version 0.3.3 also supports recording a numeric outdoor-temperature sensor. The package example enables it with:

```yaml
floor_heat_proxy:
  telemetry:
    enabled: true
    retention_days: 30
    sample_interval_seconds: 60
    max_daily_mib: 128
    outdoor_temperature_entity: sensor.wo_de_jia_wen_du
```

Without this configuration, archiving is disabled. Back up the existing integration and package before installing an update, validate the Home Assistant configuration, and restart Home Assistant. Read back the archive status and the first new records after deployment; a successful configuration check alone does not prove that files are being written.

`outdoor_temperature_entity` is optional and accepts a `sensor.*` entity. Choose the actual outdoor air temperature, check its unit, and retain its source timestamps when joining historical observations. In this installation, `sensor.wo_de_jia_wen_du` is Colorfulclouds actual air temperature; the entity named “户外温度”, `sensor.wo_de_jia_gan_jue_wen_du`, is apparent temperature. Colorfulclouds is a weather reference, not an on-site probe. A `weather.*` entity cannot be used here because its state is a condition such as `sunny`, not a numeric temperature.

The archive runs inside Home Assistant and writes to the fixed `floor_heat_logs` directory below its configuration directory: `/config/floor_heat_logs` in this installation, shown as `/homeassistant/floor_heat_logs` in File editor. It needs neither Codex nor the user's computer to remain open. It does not upload data to an external service, change heating settings, call hardware services, or change Home Assistant's Recorder retention; this installation's existing 10-day Recorder history remains separate. The model's private `Store` contains only its short working history and does not replace this 30-day archive.

Files are named `floor-heat-YYYY-MM-DD.jsonl`, with one JSON record per line. Dates follow Home Assistant's configured timezone (`Asia/Shanghai` here). A 30-day retention window keeps today and the preceding 29 local calendar days. Older archive files are removed during archive maintenance; files dated in the future are not removed merely because the clock moves backward.

The archive captures:

- Full snapshots every 60 seconds and at archive startup and orderly shutdown.
- Relevant state changes for room temperatures, targets, presets, enable states, valve feedback, room demand, closing flags, recorded valve-transition times, and the boiler, circulation pump, external-pump signal, and common control flags.
- All configured `floor_heat_` helpers, each room's model diagnostics, and its fixed model parameters, so observations can be interpreted against the configuration in use at the time.
- The optional outdoor sensor under `environment.outdoor_temperature`, with its state, unit, and `last_changed`, `last_updated`, and `last_reported` timestamps. Missing or unavailable readings remain explicit; no zero or cached fallback is invented. Outdoor value, unit, and availability changes produce events. Repeated reports with unchanged values remain in minute snapshots without generating extra events.

Snapshots contain all eight rooms and shared state. After a full snapshot has been successfully written for the local day, state-change records contain the old/new state and relevant attributes, affected rooms, the common record header, and `baseline_snapshot_sequence` pointing to a successfully written snapshot. Until that daily baseline exists, events also carry a full snapshot. Normal changes to source age and calculated model values are captured by minute snapshots without producing a separate event for each update. Timestamps, a process boot ID, and sequence numbers support later reconstruction; event sequence gaps can also expose dropped records.

The outdoor field is an additive extension to archive schema version 1. Older records may lack `environment`, and an unconfigured archive has an empty environment. The archive configuration records weather observations. Configuring the same source on a room sensor enables its weather-aware comfort forecast. `archive_status` reports the configured archive entity for verification. Existing room source timestamps are also archived. An integration can republish a cached value and advance `last_reported`, so freshness checks use `last_updated`.

The writer uses a separate bounded queue of 256 records and serial background disk operations. An early Home Assistant shutdown job attempts to drain the queue within 15 seconds, before HA cancels background tasks. A slow or failing disk can lose pending observations, but archive failures do not change heating control. The read-only `floor_heat_proxy.archive_status` action returns the archive path, current status, write/drop counts, and recent errors. It takes no action data and requires a service response (`SupportsResponse.ONLY`); use a response-capable action call when inspecting it. Errors are also reported in Home Assistant's system log.

The directory is private (`0700`) and archive files are private (`0600`). Writes enforce a 128 MiB daily file limit and preserve at least 512 MiB of free disk space. Reaching the daily limit stops further recording for that date; heating continues normally. Thirty ordinary daily files therefore have a theoretical maximum of 3.75 GiB. Future-dated files retained after a clock rollback, recovery journals, and other files are additional to that budget. An offline size estimate for eight rooms, 48 helpers, one snapshot per minute, and 2,304 change events was approximately 78 MiB/day; this is an estimate, not a storage guarantee.

After an interrupted append, the writer can recover an incomplete trailing record as an `archive_recovery` record containing the original bytes in Base64. It manages an atomic temporary recovery journal itself. This preserves recoverable tail evidence but does not guarantee zero data loss after a power failure. For an incident or later calibration, copy the relevant daily files before they leave the retention window.

## Local Tests

From the repository directory, install the test dependencies listed in `requirements-test.txt` into your Python environment, then run:

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
```

The suite uses PyYAML and Jinja2 to execute the checked-in package templates and scripts against an in-memory service/state boundary. Preset and platform tests import the actual climate and sensor implementations with Home Assistant API substitutes. Thermal-model tests exercise real timestamped sequences, window warm-up, trend smoothing, residual charging and decay, invalid readings, abrupt jumps, correction bounds, and persistence across restarts. Platform lifecycle tests cover source events, periodic sampling, startup restoration, storage, and listener cleanup. Control regression tests check that model availability and predictions continue to work with demand hysteresis and heating coordination.

Archive tests cover snapshots and incremental events, local-date retention boundaries, restart append behavior, interrupted-tail recovery, file permissions, queue and disk limits, write failures and status readback, and bounded shutdown. They also verify that archiving remains read-only and calls no heating hardware service.

Tests access no live Home Assistant instance or heating hardware. They verify calculations, control decisions, and event ordering; Home Assistant configuration validation and live entity readback remain separate deployment checks. Simulated time-series tests do not replace calibration against normal heating observations.

