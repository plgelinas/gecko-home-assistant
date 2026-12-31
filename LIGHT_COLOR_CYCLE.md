# Click-to-Cycle Spa Light Color Control

Direct color selection, position tracking, hardware auto-resync, and desync detection for switched 2-wire Gecko spa lights (e.g., Gecko `in.yt` packs with a relay-switched 12 V `LI` output and no `in.mix 300` RGB module).

---

## 1. Hardware Context

Many spa LED controllers cycle through a fixed sequence of colors and light modes whenever power is briefly interrupted.

- **Relay output (`LI`):** 2-wire 12 V on/off relay (`UdLi = "HI" / "OFF"`), with no data bus to the LED controller.
- **`geckolib` (`1.0.17`) protocol:**
  - `async_turn_on()` / `async_turn_off()` on `LI` write `UdLi` idempotently (not a toggle) and wait for the spa pack `PACKS` ACK before updating local state.
  - Reference hardware used to measure default timings: **Bullfrog A7 (2024)** with Gecko `inYT 119 v65.0` (`SpaPack:v40.00 Config:82 Log:81`, `in.touch 2` `EN:70 v14.0 / CO:69 v11.0`, measured RF round-trip latency `~0.37 s` per command).
- **Local-only operation:** Control runs 100% locally over UDP (port 10022) via `in.touch 2` and does not depend on the Gecko cloud service.

---

## 2. Default 12-Mode Sequence (Bullfrog A7 2024)

The default sequence matches a 12-mode Bullfrog A7 (2024) LED controller in hardware cycle order and can be replaced with any comma-separated list of ≥ 2 unique names in the integration options.

| Index | Default Name | Physical Behavior |
|---:|---|---|
| 0 | `Rouge` | Solid red |
| 1 | `Vert` | Solid green |
| 2 | `Bleu` | Solid blue |
| 3 | `Vert lime` | Solid lime green |
| 4 | `Cyan` | Solid cyan |
| 5 | `Jaune` | Solid yellow |
| 6 | `Mauve` | Solid purple |
| 7 | `Blanc froid` | Solid cool white |
| 8 | **`Carrousel`** *(hardware reset target)* | Step color cycle |
| 9 | `Dégradé lent` | Slow fade transition |
| 10 | `Flash` | Strobe (interior + exterior) |
| 11 | `Dégradé rapide` | Fast fade transition |

---

## 3. Three-Zone Hardware Timing Model

Measured on the reference spa (actual confirmed `OFF` duration between `off` and `on` confirmations):

| Measured `OFF` Duration | Observed Hardware Result | Hardware Zone |
|---|---|---|
| `1.37 s`, `2.07 s`, `3.01 s` | Advances **`+1` mode** | **Zone 1: Step (`+1`)** |
| `3.37 s`, `5.37 s` | Jumps to **`Carrousel` (index 8)** from any color | **Zone 2: Hardware Reset / Sync** |
| `7.47 s`, `9.97 s`, `17.8 s` | Restores the **same color** | **Zone 3: Memory** |

### Default Classification Thresholds

| `OFF` Duration Band | Integration Action |
|---|---|
| `< 0.2 s` | Ignored (debounce) |
| `0.2 s – 3.0 s` (`light_cycle_window`) | Advances tracked index by **`+1`** |
| `3.0 s – 3.3 s` *(grey zone 1)* | Flags **`color out of sync`** |
| `3.3 s – 5.8 s` *(reset band)* | Sets tracked index to `light_reset_color` and clears `color out of sync` |
| `5.8 s – 7.4 s` *(grey zone 2)* | Flags **`color out of sync`** |
| `≥ 7.4 s` | Keeps previously tracked color |

If your LED controller only supports 2 zones (short off advances, long off restores memory without a medium-off reset), disable `light_reset_enabled` in the options flow.

---

## 4. Entities & State Attributes

When enabled, each switched spa light (`<light>`) gains Home Assistant `LightEntityFeature.EFFECT` support plus up to four companion entities:

| Entity | Category | Role |
|---|---|---|
| `light.<spa>_light` | Primary | Standard ON/OFF light exposing `effect_list` / `effect` for direct color selection. Stays `on` during internal cycling pulses to avoid UI flicker. |
| `button.<spa>_light_next_color` | Primary | Advances by **exactly `+1` step** (never uses the hardware reset shortcut). |
| `select.<spa>_light_sync_color` | Config | **Manual calibration:** sets the tracked color to match the physical light **without toggling the relay**, clearing `color out of sync`. |
| `button.<spa>_light_auto_resync_color` | Config | **Hardware auto-resync** *(present when `light_reset_enabled` is enabled)*: executes a medium `OFF` pulse (`light_reset_off_delay`) to physically re-home the LED controller to `light_reset_color`. |
| `binary_sensor.<spa>_light_color_out_of_sync` | Diagnostic (`problem`) | `on` when tracked position may be uncertain (unconfirmed command, pulse in a grey zone, external toggle during cycling, disconnect or restart mid-cycle). |

### Extra State Attributes

Exposed on `light.<spa>_light`, `select.<spa>_light_sync_color`, and `binary_sensor.<spa>_light_color_out_of_sync`:

| Attribute | Example / Values | Description |
|---|---|---|
| `tracked_color` | `"Bleu"` | Currently tracked color name (retained while light is `off`). |
| `color_index` | `2` | Zero-based index in the configured sequence. |
| `color_sync_status` | `"synced"`, `"cycling"`, `"uncertain"` | Current synchronization state. |
| `target_color` | `"Jaune"` or `null` | Requested destination color while cycling (`null` when idle). |
| `cycle_progress` | `"→ Jaune…"` | Present only while actively cycling to a target color. |
| `color_sync_warning` | `"Off pulse took up to …"` | Present only when `color_sync_status` is `"uncertain"`. |

---

## 5. State Machine Mechanics

1. **Confirmed steps & retries:** Each `OFF` and `ON` command waits for spa confirmation (`light_command_timeout`), retrying up to `light_max_retries` times with backoff.
2. **Worst-case OFF window check:** Each step verifies `ON confirmed − first OFF sent <= light_cycle_window`. If retries or RF latency exceed the window, cycling stops immediately and flags `color out of sync`.
3. **Hardware reset shortcuts:** When `light_reset_enabled` is true and resetting + stepping saves more than 2 clicks over stepping forward directly, the controller uses the reset path (faster and physically re-homes the LED controller).
4. **Automatic desync recovery:** When `color out of sync` is active and hardware reset is enabled, requesting any color via `light.turn_on` automatically performs a hardware reset pulse first and then steps to the requested target.
5. **Dynamic retargeting & cancellation:** Selecting a different target color mid-cycle redirects the active loop in place. Calling `light.turn_off` mid-cycle aborts immediately and leaves the light off while preserving the last confirmed position.
6. **External click tracking & persistence:** Manual `OFF → ON` toggles from the spa keypad or app update tracked state according to the 3 timing zones. State (`current_color`, `current_index`, `sync_uncertain`, `sync_reason`) is persisted via Home Assistant `Store` (`gecko.light_colors.<entry_id>`) across restarts and reconnects.

---

## 6. Configuration Options

Configure via **Settings → Devices & Services → Gecko → Configure**:

| Option | Key | Default | Range | Description |
|---|---|---:|---|---|
| Enable click-to-cycle light color selection | `light_color_cycle_enabled` | `true` | bool | Enables light effects and companion entities; disabling reverts to plain ON/OFF. |
| Light color sequence | `light_color_sequence` | 12 Bullfrog A7 modes | ≥ 2 unique names | Comma-separated ordered list of colors/modes. |
| Off pulse delay per color step | `light_step_off_delay` | `0.6 s` | `0.2 – 5.0 s` | Confirmed `OFF` hold time per `+1` step (must be `< light_cycle_window`). |
| On settle delay between color steps | `light_step_on_delay` | `1.0 s` | `0.2 – 5.0 s` | Confirmed `ON` settle pause between consecutive steps. |
| Spa command confirmation timeout | `light_command_timeout` | `1.3 s` | `1.0 – 15.0 s` | Max wait for spa confirmation before retrying. |
| Maximum off pulse window | `light_cycle_window` | `3.0 s` | `0.5 – 15.0 s` | Max `OFF` duration still treated as a valid `+1` click. |
| Maximum retries per command | `light_max_retries` | `2` | `0 – 5` | Retry attempts per unconfirmed command. |
| Enable hardware medium-OFF reset | `light_reset_enabled` | `true` | bool | Enables auto-resync, reset shortcuts, and 3-zone tracking. |
| Hardware reset color | `light_reset_color` | `Carrousel` | Name in sequence | Target mode reached after a medium `OFF` pulse. |
| Hardware reset off delay | `light_reset_off_delay` | `4.0 s` | `1.0 – 12.0 s` | Confirmed `OFF` hold time for hardware reset (must be `> light_cycle_window`). |

---

## 7. Dashboard & Service Examples

### Native Home Assistant Dashboard (Sections View)

Uses only built-in Home Assistant `tile` cards and the native `light-effect` dropdown feature. Replace `my_spa_light` with your entity slug.

```yaml
type: grid
cards:
  - type: heading
    heading: Spa Lighting
    icon: mdi:lightbulb

  - type: tile
    entity: light.my_spa_light
    name: Spa Light
    features:
      - type: light-effect
        style: dropdown

  - type: tile
    entity: button.my_spa_light_next_color
    name: Next Color
    icon: mdi:skip-next
    grid_options:
      columns: 6

  - type: tile
    entity: binary_sensor.my_spa_light_color_out_of_sync
    name: Color Sync
    grid_options:
      columns: 6

  - type: tile
    entity: button.my_spa_light_auto_resync_color
    name: Auto-Resync Color
    icon: mdi:sync
    grid_options:
      columns: 6
    visibility:
      - condition: state
        entity: binary_sensor.my_spa_light_color_out_of_sync
        state: "on"

  - type: tile
    entity: select.my_spa_light_sync_color
    name: Sync Color
    icon: mdi:eyedropper
    features:
      - type: select-options
        style: dropdown
    grid_options:
      columns: 6
    visibility:
      - condition: state
        entity: binary_sensor.my_spa_light_color_out_of_sync
        state: "on"
```

### Actions (Automations & Scripts)

Select a color directly (turns the light on if currently off):

```yaml
action: light.turn_on
target:
  entity_id: light.my_spa_light
data:
  effect: "Bleu"
```

Advance by `+1` step:

```yaml
action: button.press
target:
  entity_id: button.my_spa_light_next_color
```

Trigger hardware auto-resync:

```yaml
action: button.press
target:
  entity_id: button.my_spa_light_auto_resync_color
```

Manually recalibrate tracked position without toggling the spa:

```yaml
action: select.select_option
target:
  entity_id: select.my_spa_light_sync_color
data:
  option: "Rouge"
```

---

## 8. Troubleshooting & Code Reference

- **Initial calibration or desync after power outage:**
  - With hardware reset enabled, select any color on `light.<spa>_light` or press `button.<spa>_light_auto_resync_color` to physically re-home the LED controller.
  - Without toggling the relay, select the currently displayed color in `select.<spa>_light_sync_color`.
- **Skipped steps on weak RF links:**
  - Slightly increase `light_step_on_delay` (e.g., `1.2 s`) in the integration options and inspect the `RF Signal` diagnostic sensor.
- **Repeated out-of-sync warnings:**
  - Check `color_sync_warning` on `light.<spa>_light` or `binary_sensor.<spa>_light_color_out_of_sync` to identify whether timeouts (`light_command_timeout`) or pulse durations (`light_cycle_window`) are being exceeded.
- **Implementation & tests:**
  - State machine & timing logic: `custom_components/gecko/light_color.py`
  - HA platform wiring: `light.py`, `select.py`, `button.py`, `binary_sensor.py`, `spa_manager.py`, `config_flow.py`
  - Automated tests: `tests/test_light_color.py`, `tests/test_ha_platforms.py`, `tests/test_entities.py`
