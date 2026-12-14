"""Click-to-cycle light color controller for switched Gecko spa lights."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

_LOGGER = logging.getLogger(__name__)

# Bullfrog A7 2024 interior LED click-to-cycle sequence (12 modes, in exact
# hardware cycle order). Can also be customized via the integration Options flow.
DEFAULT_LIGHT_COLOR_SEQUENCE: tuple[str, ...] = (
    "Rouge",
    "Vert",
    "Bleu",
    "Vert lime",
    "Cyan",
    "Jaune",
    "Mauve",
    "Blanc froid",
    "Carrousel",
    "Dégradé lent",
    "Flash",
    "Dégradé rapide",
)
DEFAULT_LIGHT_COLOR_CYCLE_ENABLED = True
DEFAULT_LIGHT_STEP_OFF_DELAY = 0.6
DEFAULT_LIGHT_STEP_ON_DELAY = 1.0
DEFAULT_LIGHT_COMMAND_TIMEOUT = 1.3
DEFAULT_LIGHT_CYCLE_WINDOW = 3.0
DEFAULT_LIGHT_MAX_RETRIES = 2
DEFAULT_LIGHT_RESET_ENABLED = True
DEFAULT_LIGHT_RESET_COLOR = "Carrousel"
DEFAULT_LIGHT_RESET_OFF_DELAY = 4.0
DEFAULT_LIGHT_RESET_WINDOW_MIN = 3.3
DEFAULT_LIGHT_RESET_WINDOW_MAX = 5.8
DEFAULT_LIGHT_MEMORY_MIN_OFF = 7.4

MIN_COLORS_REQUIRED = 2
MIN_STEP_OFF_DELAY = 0.2
MAX_STEP_OFF_DELAY = 5.0
MIN_STEP_ON_DELAY = 0.2
MAX_STEP_ON_DELAY = 5.0
MIN_COMMAND_TIMEOUT = 1.0
MAX_COMMAND_TIMEOUT = 15.0
MIN_CYCLE_WINDOW = 0.5
MAX_CYCLE_WINDOW = 15.0
MIN_RESET_OFF_DELAY = 1.0
MAX_RESET_OFF_DELAY = 12.0
MIN_MAX_RETRIES = 0
MAX_MAX_RETRIES = 5
MIN_WINDOW_MARGIN = 0.5
MIN_EXTERNAL_CYCLE_OFF_SECONDS = 0.2
DEFAULT_RETRY_BACKOFF_SECONDS = 0.2
RESET_SHORTCUT_STEP_ADVANTAGE = 2

OPT_LIGHT_COLOR_CYCLE_ENABLED = "light_color_cycle_enabled"
OPT_LIGHT_COLOR_SEQUENCE = "light_color_sequence"
OPT_LIGHT_STEP_OFF_DELAY = "light_step_off_delay"
OPT_LIGHT_STEP_ON_DELAY = "light_step_on_delay"
OPT_LIGHT_COMMAND_TIMEOUT = "light_command_timeout"
OPT_LIGHT_CYCLE_WINDOW = "light_cycle_window"
OPT_LIGHT_MAX_RETRIES = "light_max_retries"
OPT_LIGHT_RESET_ENABLED = "light_reset_enabled"
OPT_LIGHT_RESET_COLOR = "light_reset_color"
OPT_LIGHT_RESET_OFF_DELAY = "light_reset_off_delay"


class LightBackend(Protocol):
    """Minimal protocol satisfied by geckolib's GeckoLight."""

    @property
    def is_on(self) -> bool:
        """Return True if the light is currently on."""

    async def async_turn_on(self) -> None:
        """Send turn-on command to the spa."""

    async def async_turn_off(self) -> None:
        """Send turn-off command to the spa."""

    def watch(self, observer: Callable[[Any, Any, Any], None]) -> None:
        """Register a state change observer."""

    def unwatch(self, observer: Callable[[Any, Any, Any], None]) -> None:
        """Unregister a state change observer."""


class LightColorSyncStatus(StrEnum):
    """Synchronization status of the tracked light color."""

    SYNCED = "synced"
    CYCLING = "cycling"
    UNCERTAIN = "uncertain"


class _WaitOutcome(StrEnum):
    """Internal result of waiting while monitoring light state."""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    TARGET_REACHED = "target_reached"
    EXTERNAL_CHANGE = "external_change"
    DETACHED = "detached"


@dataclass
class _TransitionRun:
    """Mutable control state scoped to a single click-cycling transition."""

    target_index: int | None
    cancel_to_off: bool = False
    stop_requested: bool = False
    failed_wind_down: bool = False
    allow_hardware_reset: bool = True
    force_hardware_reset: bool = False


@dataclass(frozen=True)
class _StepOffResult:
    """Confirmed timing metadata from the OFF phase of a color step."""

    first_sent_at: float
    confirmed_at: float
    confirmed_seq: int


@dataclass(frozen=True)
class _ConfirmResult:
    """Result of waiting for a light command to be confirmed by the spa."""

    confirmed: bool
    first_sent_at: float | None = None
    confirmed_at: float | None = None
    confirmed_seq: int | None = None


def _split_raw_sequence(raw: Any) -> list[str]:
    """Split a raw color sequence string or sequence into stripped non-empty items."""
    if isinstance(raw, str):
        items = raw.replace("\n", ",").split(",")
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = [str(item) for item in raw]
    else:
        return []
    return [item.strip() for item in items if item.strip()]


def validate_color_sequence(
    raw: str | Sequence[str],
) -> tuple[tuple[str, ...], str | None]:
    """Validate a raw color sequence and return (parsed_colors, error_key)."""
    items = _split_raw_sequence(raw)
    if len(items) < MIN_COLORS_REQUIRED:
        return (), "min_two_colors"

    seen: set[str] = set()
    for item in items:
        folded = item.casefold()
        if folded in seen:
            return (), "duplicate_colors"
        seen.add(folded)

    return tuple(items), None


def parse_color_sequence(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse a color sequence, deduplicating and falling back to defaults if invalid."""
    if raw is None:
        return DEFAULT_LIGHT_COLOR_SEQUENCE
    items = _split_raw_sequence(raw)
    unique: list[str] = []
    seen: set[str] = set()
    for item in items:
        folded = item.casefold()
        if folded not in seen:
            seen.add(folded)
            unique.append(item)
    if len(unique) < MIN_COLORS_REQUIRED:
        _LOGGER.warning(
            "Configured light color sequence has fewer than %d unique colors; "
            "falling back to default sequence",
            MIN_COLORS_REQUIRED,
        )
        return DEFAULT_LIGHT_COLOR_SEQUENCE
    return tuple(unique)


def format_color_sequence(colors: Sequence[str]) -> str:
    """Format a color sequence for display in the Options flow."""
    return ", ".join(colors)


def _coerce_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    """Coerce an option value to a finite clamped float."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """Coerce an option value to a clamped int."""
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _find_color_index(colors: Sequence[str], target: str) -> int | None:
    """Find color index by exact match first, then case-insensitive match."""
    for idx, name in enumerate(colors):
        if name == target:
            return idx
    folded = target.casefold()
    for idx, name in enumerate(colors):
        if name.casefold() == folded:
            return idx
    return None


@dataclass(frozen=True)
class LightColorCycleConfig:
    """Configuration for click-to-cycle light color tracking."""

    enabled: bool = DEFAULT_LIGHT_COLOR_CYCLE_ENABLED
    colors: tuple[str, ...] = DEFAULT_LIGHT_COLOR_SEQUENCE
    step_off_delay: float = DEFAULT_LIGHT_STEP_OFF_DELAY
    step_on_delay: float = DEFAULT_LIGHT_STEP_ON_DELAY
    command_timeout: float = DEFAULT_LIGHT_COMMAND_TIMEOUT
    cycle_window: float = DEFAULT_LIGHT_CYCLE_WINDOW
    max_retries: int = DEFAULT_LIGHT_MAX_RETRIES
    min_external_cycle_off: float = MIN_EXTERNAL_CYCLE_OFF_SECONDS
    retry_backoff: float = DEFAULT_RETRY_BACKOFF_SECONDS
    reset_enabled: bool = DEFAULT_LIGHT_RESET_ENABLED
    reset_color: str | None = DEFAULT_LIGHT_RESET_COLOR
    reset_off_delay: float = DEFAULT_LIGHT_RESET_OFF_DELAY
    reset_window_min: float = DEFAULT_LIGHT_RESET_WINDOW_MIN
    reset_window_max: float = DEFAULT_LIGHT_RESET_WINDOW_MAX
    memory_min_off: float = DEFAULT_LIGHT_MEMORY_MIN_OFF

    @property
    def reset_index(self) -> int | None:
        """Return index of the hardware reset color if enabled and present."""
        if not self.reset_enabled or not self.reset_color:
            return None
        return _find_color_index(self.colors, self.reset_color)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> LightColorCycleConfig:
        """Build a validated config from Home Assistant entry options."""
        enabled = bool(
            options.get(
                OPT_LIGHT_COLOR_CYCLE_ENABLED, DEFAULT_LIGHT_COLOR_CYCLE_ENABLED
            )
        )
        raw_sequence = options.get(OPT_LIGHT_COLOR_SEQUENCE)
        colors = parse_color_sequence(raw_sequence)
        step_off_delay = _coerce_float(
            options.get(OPT_LIGHT_STEP_OFF_DELAY),
            DEFAULT_LIGHT_STEP_OFF_DELAY,
            MIN_STEP_OFF_DELAY,
            MAX_STEP_OFF_DELAY,
        )
        step_on_delay = _coerce_float(
            options.get(OPT_LIGHT_STEP_ON_DELAY),
            DEFAULT_LIGHT_STEP_ON_DELAY,
            MIN_STEP_ON_DELAY,
            MAX_STEP_ON_DELAY,
        )
        command_timeout = _coerce_float(
            options.get(OPT_LIGHT_COMMAND_TIMEOUT),
            DEFAULT_LIGHT_COMMAND_TIMEOUT,
            MIN_COMMAND_TIMEOUT,
            MAX_COMMAND_TIMEOUT,
        )
        cycle_window = _coerce_float(
            options.get(OPT_LIGHT_CYCLE_WINDOW),
            DEFAULT_LIGHT_CYCLE_WINDOW,
            MIN_CYCLE_WINDOW,
            MAX_CYCLE_WINDOW,
        )
        if cycle_window <= step_off_delay:
            cycle_window = min(MAX_CYCLE_WINDOW, step_off_delay + MIN_WINDOW_MARGIN)
        max_retries = _coerce_int(
            options.get(OPT_LIGHT_MAX_RETRIES),
            DEFAULT_LIGHT_MAX_RETRIES,
            MIN_MAX_RETRIES,
            MAX_MAX_RETRIES,
        )
        reset_enabled = bool(
            options.get(OPT_LIGHT_RESET_ENABLED, DEFAULT_LIGHT_RESET_ENABLED)
        )
        raw_reset_color = options.get(OPT_LIGHT_RESET_COLOR, DEFAULT_LIGHT_RESET_COLOR)
        reset_color = (
            raw_reset_color.strip()
            if isinstance(raw_reset_color, str) and raw_reset_color.strip()
            else None
        )
        reset_off_delay = _coerce_float(
            options.get(OPT_LIGHT_RESET_OFF_DELAY),
            DEFAULT_LIGHT_RESET_OFF_DELAY,
            MIN_RESET_OFF_DELAY,
            MAX_RESET_OFF_DELAY,
        )
        if reset_off_delay <= cycle_window:
            reset_off_delay = min(MAX_RESET_OFF_DELAY, cycle_window + 1.5)

        if math.isclose(reset_off_delay, DEFAULT_LIGHT_RESET_OFF_DELAY) and (
            cycle_window < DEFAULT_LIGHT_RESET_WINDOW_MIN
        ):
            reset_window_min = DEFAULT_LIGHT_RESET_WINDOW_MIN
            reset_window_max = DEFAULT_LIGHT_RESET_WINDOW_MAX
            memory_min_off = DEFAULT_LIGHT_MEMORY_MIN_OFF
        else:
            reset_window_min = max(cycle_window + 0.3, reset_off_delay - 0.7)
            reset_window_max = reset_off_delay + 1.8
            memory_min_off = reset_window_max + 1.6

        return cls(
            enabled=enabled,
            colors=colors,
            step_off_delay=step_off_delay,
            step_on_delay=step_on_delay,
            command_timeout=command_timeout,
            cycle_window=cycle_window,
            max_retries=max_retries,
            reset_enabled=reset_enabled,
            reset_color=reset_color,
            reset_off_delay=reset_off_delay,
            reset_window_min=reset_window_min,
            reset_window_max=reset_window_max,
            memory_min_off=memory_min_off,
        )


class GeckoLightColorController:
    """
    State-confirmed click-to-cycle controller for a switched Gecko light.

    Tracks the current color position across power cycles, confirms each OFF/ON
    relay transition against live spa push updates, retries dropped commands,
    detects over-long off pulses that may have missed the hardware cycle window,
    and supports manual position resynchronization without toggling the light.
    """

    def __init__(
        self,
        light_id: str,
        config: LightColorCycleConfig,
        *,
        on_persist: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the light color controller."""
        self.light_id = light_id
        self._config = config
        self._on_persist = on_persist
        self._clock = clock

        self._light: LightBackend | None = None
        self._current_index = 0
        self._sync_uncertain = False
        self._sync_reason: str | None = None
        self._dirty_persist = False

        self._active_run: _TransitionRun | None = None
        self._command_gen = 0
        self._sync_gen = 0

        self._last_known_is_on: bool | None = None
        self._relay_change_count = 0
        self._last_relay_off_at: float | None = None
        self._last_relay_on_at: float | None = None
        self._last_turned_off_at: float | None = None
        self._last_turned_on_at: float | None = None
        self._pending_direct_on = False
        self._pending_direct_off = False
        self._awaiting_state: bool | None = None
        self._awaiting_confirmed_at: float | None = None
        self._awaiting_confirmed_seq: int | None = None

        self._transition_task: asyncio.Task[None] | None = None
        self._pending_saves: set[asyncio.Task[None]] = set()
        self._signal_event = asyncio.Event()
        self._listeners: list[Callable[[], None]] = []

    @property
    def enabled(self) -> bool:
        """Return True if color cycling is enabled and configured."""
        return self._config.enabled and len(self._config.colors) >= MIN_COLORS_REQUIRED

    @property
    def has_hardware_reset(self) -> bool:
        """Return True if a hardware medium-OFF reset mode is configured."""
        return self._config.reset_index is not None

    @property
    def reset_color(self) -> str | None:
        """Return the color jumped to by a hardware reset pulse, if configured."""
        reset_idx = self._config.reset_index
        if reset_idx is None:
            return None
        return self._config.colors[reset_idx]

    @property
    def config(self) -> LightColorCycleConfig:
        """Return the active color cycle configuration."""
        return self._config

    @property
    def colors(self) -> list[str]:
        """Return the ordered list of colors/modes in the cycle."""
        return list(self._config.colors)

    @property
    def current_index(self) -> int:
        """Return the 0-based index of the tracked color."""
        return self._current_index

    @property
    def current_color(self) -> str:
        """Return the name of the currently tracked color."""
        return self._config.colors[self._current_index]

    @property
    def target_color(self) -> str | None:
        """Return the target color while cycling, or None if idle."""
        if self._active_run is None or self._active_run.target_index is None:
            return None
        return self._config.colors[self._active_run.target_index]

    @property
    def is_cycling(self) -> bool:
        """Return True while a color transition is in progress."""
        return self._active_run is not None

    @property
    def is_cancelling_to_off(self) -> bool:
        """Return True if the active transition is cancelling to turn the light off."""
        return self._active_run is not None and self._active_run.cancel_to_off

    @property
    def is_sync_uncertain(self) -> bool:
        """Return True if the tracked color may be out of sync with the spa."""
        return self._sync_uncertain

    @property
    def sync_reason(self) -> str | None:
        """Return the diagnostic reason if sync is uncertain."""
        return self._sync_reason

    @property
    def sync_status(self) -> LightColorSyncStatus:
        """Return the current synchronization status."""
        if self.is_cycling:
            return LightColorSyncStatus.CYCLING
        if self._sync_uncertain:
            return LightColorSyncStatus.UNCERTAIN
        return LightColorSyncStatus.SYNCED

    @property
    def is_on(self) -> bool:
        """Return True if the attached backend light is currently on."""
        if self._light is None:
            return False
        return bool(self._light.is_on)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes for HA entities."""
        attrs: dict[str, Any] = {
            "tracked_color": self.current_color,
            "color_index": self._current_index,
            "color_sync_status": self.sync_status.value,
            "target_color": self.target_color,
        }
        if (
            self.is_cycling
            and not self.is_cancelling_to_off
            and self.target_color is not None
        ):
            attrs["cycle_progress"] = f"→ {self.target_color}…"
        if self._sync_reason is not None:
            attrs["color_sync_warning"] = self._sync_reason
        return attrs

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener notified on state changes; returns unsubscribe fn."""
        self._listeners.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return _remove

    def _notify_listeners(self) -> None:
        """Invoke all registered listeners."""
        for listener in list(self._listeners):
            listener()

    def export_state(self) -> dict[str, Any]:
        """Serialize persisted state for storage."""
        return {
            "current_color": self.current_color,
            "current_index": self._current_index,
            "sync_uncertain": self._sync_uncertain,
            "sync_reason": self._sync_reason,
        }

    def restore_state(self, data: Mapping[str, Any] | None) -> None:
        """Restore persisted color tracking state."""
        if not data:
            return
        saved_color = data.get("current_color")
        if isinstance(saved_color, str) and saved_color:
            matched_idx = _find_color_index(self._config.colors, saved_color)
            if matched_idx is not None:
                self._current_index = matched_idx
                self._sync_uncertain = bool(data.get("sync_uncertain", False))
                raw_reason = data.get("sync_reason")
                self._sync_reason = (
                    str(raw_reason)
                    if self._sync_uncertain and raw_reason is not None
                    else None
                )
                return
            self._current_index = 0
            self._sync_uncertain = True
            self._sync_reason = (
                f"Saved color '{saved_color}' is not in the configured sequence"
            )
            return

        saved_idx = data.get("current_index")
        if (
            isinstance(saved_idx, int)
            and not isinstance(saved_idx, bool)
            and 0 <= saved_idx < len(self._config.colors)
        ):
            self._current_index = saved_idx
        else:
            self._current_index = 0
        self._sync_uncertain = bool(data.get("sync_uncertain", False))
        raw_reason = data.get("sync_reason")
        self._sync_reason = (
            str(raw_reason) if self._sync_uncertain and raw_reason is not None else None
        )

    def update_config(self, config: LightColorCycleConfig) -> None:
        """Update configuration, preserving current color mapping if possible."""
        if len(config.colors) < MIN_COLORS_REQUIRED:
            msg = (
                f"Color sequence must contain at least {MIN_COLORS_REQUIRED} colors; "
                f"got {len(config.colors)}"
            )
            raise ValueError(msg)

        previous_color = self.current_color
        previous_target = self.target_color
        self._config = config

        matched_idx = _find_color_index(config.colors, previous_color)
        if matched_idx is not None:
            self._current_index = matched_idx
        else:
            self._current_index = 0
            self._sync_uncertain = True
            self._sync_reason = (
                f"Previous color '{previous_color}' is not in the updated sequence"
            )
            self._dirty_persist = True
            self._schedule_save()

        if self._active_run is not None and previous_target is not None:
            self._active_run.target_index = _find_color_index(
                config.colors, previous_target
            )
            self._signal_event.set()
        self._notify_listeners()

    def attach(self, light: LightBackend) -> None:
        """Attach this controller to a live geckolib light backend."""
        if self._light is light:
            return
        self._unwatch_light()
        self._light = light
        self._last_known_is_on = bool(light.is_on)
        self._last_turned_off_at = None
        self._last_turned_on_at = None
        self._last_relay_off_at = None
        self._last_relay_on_at = None
        self._pending_direct_on = False
        self._pending_direct_off = False
        if hasattr(light, "watch"):
            light.watch(self._on_light_change)

    def cancel_active_transition(self) -> None:
        """Cancel any active color transition synchronously during shutdown."""
        if self._transition_task is not None and not self._transition_task.done():
            self._sync_uncertain = True
            self._sync_reason = "Interrupted during color change"
            self._dirty_persist = True
            self._transition_task.cancel()

    async def async_detach(self) -> None:
        """Detach from the light backend, cancel active cycling, and flush storage."""
        self._unwatch_light()
        self._light = None
        self._pending_direct_on = False
        self._pending_direct_off = False
        was_interrupted = False

        task = self._transition_task
        if task is not None and not task.done():
            was_interrupted = True
            self._sync_uncertain = True
            self._sync_reason = "Connection lost during color change"
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._transition_task = None
        self._active_run = None
        self._signal_event.set()

        if was_interrupted or self._dirty_persist:
            self._dirty_persist = False
            await self._async_save()
        if self._pending_saves:
            pending = list(self._pending_saves)
            await asyncio.gather(*pending, return_exceptions=True)
        self._notify_listeners()

    def _unwatch_light(self) -> None:
        """Unregister the observer from the current backend light."""
        if self._light is not None and hasattr(self._light, "unwatch"):
            with contextlib.suppress(ValueError):
                self._light.unwatch(self._on_light_change)

    def _on_light_change(
        self,
        _sender: Any,
        _old_value: Any,
        _new_value: Any,
    ) -> None:
        """Handle live push updates from geckolib when the light relay changes."""
        if self._light is None:
            return
        now = self._clock()
        new_is_on = bool(self._light.is_on)
        prev_is_on = self._last_known_is_on
        self._last_known_is_on = new_is_on

        if prev_is_on is not None and new_is_on is not prev_is_on:
            self._relay_change_count += 1
            if new_is_on:
                self._last_relay_on_at = now
                self._pending_direct_on = False
            else:
                self._last_relay_off_at = now
                self._pending_direct_off = False
        elif new_is_on:
            self._pending_direct_on = False
        else:
            self._pending_direct_off = False

        if (
            self._awaiting_state is not None
            and self._awaiting_confirmed_at is None
            and new_is_on is self._awaiting_state
        ):
            self._awaiting_confirmed_at = now
            self._awaiting_confirmed_seq = self._relay_change_count
        self._signal_event.set()

        if self.is_cycling:
            return

        if prev_is_on is True and new_is_on is False:
            self._last_turned_off_at = now
        elif prev_is_on is False and new_is_on is True:
            self._last_turned_on_at = now
            if self._handle_turn_on_after_off(now):
                self._schedule_save()
                self._notify_listeners()

    def _handle_turn_on_after_off(self, on_at: float) -> bool:  # noqa: PLR0911
        """
        Update tracked color on OFF->ON using the 3-zone LED controller model.

        - Short OFF (min_external_cycle_off .. cycle_window): +1 color step.
        - Medium OFF (reset_window_min .. reset_window_max, when reset enabled):
          hardware reset to reset_color (clears sync uncertainty).
        - Ambiguous boundary zones (between step/reset or reset/memory):
          flag sync_uncertain.
        - Long OFF (>= memory_min_off, or > cycle_window when reset disabled):
          memory preserved, no index change.
        """
        if self._last_turned_off_at is None:
            return False
        off_duration = on_at - self._last_turned_off_at
        self._last_turned_off_at = None
        if off_duration < self._config.min_external_cycle_off:
            return False

        if off_duration <= self._config.cycle_window:
            self._current_index = (self._current_index + 1) % len(self._config.colors)
            _LOGGER.debug(
                "Light %s rapid off/on (%.2fs) detected; tracked color -> %s",
                self.light_id,
                off_duration,
                self.current_color,
            )
            return True

        reset_idx = self._config.reset_index
        if reset_idx is None:
            return False

        if off_duration < self._config.reset_window_min:
            self._sync_uncertain = True
            self._sync_reason = (
                f"Off pulse ({off_duration:.1f}s) fell in ambiguous boundary "
                "between color step and hardware reset"
            )
            _LOGGER.warning(
                "Light %s %s",
                self.light_id,
                self._sync_reason,
            )
            return True

        if off_duration <= self._config.reset_window_max:
            self._current_index = reset_idx
            self._sync_uncertain = False
            self._sync_reason = None
            _LOGGER.debug(
                "Light %s hardware reset off/on (%.2fs) detected; tracked color -> %s",
                self.light_id,
                off_duration,
                self.current_color,
            )
            return True

        if off_duration < self._config.memory_min_off:
            self._sync_uncertain = True
            self._sync_reason = (
                f"Off pulse ({off_duration:.1f}s) fell in ambiguous boundary "
                "between hardware reset and memory"
            )
            _LOGGER.warning(
                "Light %s %s",
                self.light_id,
                self._sync_reason,
            )
            return True

        return False

    def _schedule_save(self) -> None:
        """Schedule asynchronous persistence from a synchronous callback."""
        if self._on_persist is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._dirty_persist = True
            return
        task = loop.create_task(self._async_save())
        self._pending_saves.add(task)
        task.add_done_callback(self._pending_saves.discard)

    async def _async_save(self) -> None:
        """Persist current tracking state via the configured callback."""
        if self._on_persist is None:
            return
        try:
            await self._on_persist(self.light_id, self.export_state())
        except Exception:
            _LOGGER.exception(
                "Failed to persist light color state for %s", self.light_id
            )

    async def _async_mark_uncertain(self, reason: str) -> None:
        """Mark tracking position as uncertain, log a warning, and persist."""
        self._sync_uncertain = True
        self._sync_reason = reason
        _LOGGER.warning(
            "Light %s color sync is uncertain: %s (tracked: %s)",
            self.light_id,
            reason,
            self.current_color,
        )
        await self._async_save()
        self._notify_listeners()

    def _next_generation(self) -> int:
        """Increment and return the external command generation counter."""
        self._command_gen += 1
        return self._command_gen

    def _next_sync_generation(self) -> int:
        """Increment and return the calibration generation counter."""
        self._sync_gen += 1
        return self._sync_gen

    def _has_active_transition(self) -> bool:
        """Return True if a transition task is currently running."""
        return self._transition_task is not None and not self._transition_task.done()

    async def _async_wait_transition_exit(self) -> None:
        """Await completion of the currently active transition task, if any."""
        task = self._transition_task
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def async_select_color(
        self, color: str, *, allow_hardware_reset: bool = True
    ) -> None:
        """Select a target color directly, starting or retargeting click-cycling."""
        target_idx = _find_color_index(self._config.colors, color)
        if target_idx is None:
            msg = f"Unknown color '{color}'; valid colors are {self.colors}"
            raise ValueError(msg)

        if self._light is None:
            return

        my_gen = self._next_generation()

        # If a transition is running and not winding down, retarget in place.
        active = self._active_run
        if (
            active is not None
            and self._has_active_transition()
            and not active.cancel_to_off
            and not active.stop_requested
        ):
            active.target_index = target_idx
            self._signal_event.set()
            self._notify_listeners()
            return

        # If an older transition is winding down due to turn_off/sync, wait first.
        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        needs_auto_resync = (
            self._sync_uncertain and allow_hardware_reset and self.has_hardware_reset
        )
        if self.is_on and self._current_index == target_idx and not needs_auto_resync:
            if self._pending_direct_off:
                self._pending_direct_on = True
                self._pending_direct_off = False
                try:
                    await self._light.async_turn_on()
                except Exception:
                    self._pending_direct_on = False
                    raise
            self._notify_listeners()
            return

        self._pending_direct_on = False
        self._pending_direct_off = False
        run = _TransitionRun(
            target_index=target_idx,
            allow_hardware_reset=allow_hardware_reset,
        )
        self._active_run = run
        self._notify_listeners()
        self._transition_task = asyncio.create_task(self._async_run_transition(run))

    async def async_hardware_resync(self) -> None:
        """
        Perform a hardware reset OFF pulse to home the light to reset_color.

        Guarantees physical alignment with reset_color (e.g. Carrousel) and
        clears any color sync uncertainty without manual calibration.
        """
        reset_idx = self._config.reset_index
        if reset_idx is None:
            msg = "Hardware reset is not enabled or reset color is not in sequence"
            raise ValueError(msg)

        if self._light is None:
            return

        my_gen = self._next_generation()
        active = self._active_run
        if active is not None and self._has_active_transition():
            active.stop_requested = True
            active.target_index = None
            self._signal_event.set()
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        self._pending_direct_on = False
        self._pending_direct_off = False
        run = _TransitionRun(
            target_index=reset_idx,
            allow_hardware_reset=True,
            force_hardware_reset=True,
        )
        self._active_run = run
        self._notify_listeners()
        self._transition_task = asyncio.create_task(self._async_run_transition(run))

    async def async_step_next(self) -> None:
        """Advance to the next color in the sequence (or +1 beyond active target)."""
        active = self._active_run
        base_idx = (
            active.target_index
            if (
                active is not None
                and self._has_active_transition()
                and not active.cancel_to_off
                and not active.stop_requested
                and active.target_index is not None
            )
            else self._current_index
        )
        next_idx = (base_idx + 1) % len(self._config.colors)
        await self.async_select_color(
            self._config.colors[next_idx], allow_hardware_reset=False
        )

    async def async_turn_on(self) -> None:
        """Turn on the light while preserving its remembered color."""
        if self._light is None:
            return

        my_gen = self._next_generation()
        active = self._active_run

        if (
            active is not None
            and self._has_active_transition()
            and not active.cancel_to_off
            and not active.stop_requested
        ):
            return

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        if not self.is_on or self._pending_direct_off:
            self._pending_direct_on = True
            self._pending_direct_off = False
            try:
                await self._light.async_turn_on()
            except Exception:
                self._pending_direct_on = False
                raise

    async def async_turn_off(self) -> None:
        """Stop any active color cycling and turn the light off."""
        if self._light is None:
            return

        my_gen = self._next_generation()
        active = self._active_run
        if active is not None:
            active.cancel_to_off = True
            active.target_index = None
            self._signal_event.set()

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        if self.is_on or self._pending_direct_on:
            self._pending_direct_off = True
            self._pending_direct_on = False
            try:
                await self._light.async_turn_off()
            except Exception:
                self._pending_direct_off = False
                raise

    async def async_sync_color(self, color: str) -> None:
        """Calibrate the tracked color position without toggling the spa light."""
        synced_idx = _find_color_index(self._config.colors, color)
        if synced_idx is None:
            msg = f"Unknown color '{color}'; valid colors are {self.colors}"
            raise ValueError(msg)

        my_sync_gen = self._next_sync_generation()
        active = self._active_run
        if active is not None:
            active.stop_requested = True
            active.target_index = None
            self._signal_event.set()

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._sync_gen != my_sync_gen:
                return

        self._current_index = synced_idx
        if active is None or not active.failed_wind_down:
            self._sync_uncertain = False
            self._sync_reason = None
        await self._async_save()
        self._notify_listeners()

    def _should_use_hardware_reset(self, run: _TransitionRun) -> bool:
        """Return True if this transition should start with a hardware reset pulse."""
        reset_idx = self._config.reset_index
        if (
            reset_idx is None
            or not run.allow_hardware_reset
            or run.target_index is None
        ):
            return False
        if run.force_hardware_reset or self._sync_uncertain:
            return True
        n = len(self._config.colors)
        direct_steps = (run.target_index - self._current_index) % n
        if direct_steps == 0:
            return False
        reset_steps = (run.target_index - reset_idx) % n
        return direct_steps > reset_steps + RESET_SHORTCUT_STEP_ADVANTAGE

    async def _async_execute_hardware_reset(  # noqa: PLR0911
        self, run: _TransitionRun
    ) -> tuple[bool, int | None]:
        """Execute one hardware reset OFF pulse to home the light to reset_color."""
        reset_idx = self._config.reset_index
        if reset_idx is None:
            return False, None

        step_off = await self._async_step_off_phase(
            run, hold_delay=self._config.reset_off_delay
        )
        if step_off is None:
            return False, None

        if (
            self._light is None
            or self.is_on
            or (self._relay_change_count != step_off.confirmed_seq)
        ):
            if self._light is not None:
                if run.stop_requested:
                    run.failed_wind_down = True
                await self._async_mark_uncertain(
                    "Light turned back on externally during hardware reset"
                )
            return False, None

        result = await self._async_set_light_state_confirmed(
            run,
            desired_on=True,
            cancel_on_stop=False,
            cancel_on_off=False,
            skip_retries_on_off=True,
        )
        if self._light is None:
            return False, None
        if (
            not result.confirmed
            or result.confirmed_at is None
            or result.confirmed_seq is None
        ):
            self._last_turned_off_at = step_off.confirmed_at
            if run.stop_requested:
                run.failed_wind_down = True
            await self._async_mark_uncertain(
                "Turn-on command not confirmed by spa after hardware reset"
            )
            return False, None

        confirmed_off_duration = result.confirmed_at - step_off.confirmed_at
        max_off_duration = result.confirmed_at - step_off.first_sent_at
        self._last_turned_on_at = result.confirmed_at
        if (
            confirmed_off_duration < self._config.reset_window_min
            or max_off_duration > self._config.reset_window_max
        ):
            if run.stop_requested:
                run.failed_wind_down = True
            await self._async_mark_uncertain(
                f"Hardware reset pulse ({confirmed_off_duration:.1f}s.."
                f"{max_off_duration:.1f}s) outside "
                f"[{self._config.reset_window_min:.1f}s, "
                f"{self._config.reset_window_max:.1f}s]"
            )
            return False, None

        self._current_index = reset_idx
        self._sync_uncertain = False
        self._sync_reason = None
        _LOGGER.debug(
            "Light %s hardware-reset to %s (off %.2fs, max %.2fs)",
            self.light_id,
            self.current_color,
            confirmed_off_duration,
            max_off_duration,
        )
        await self._async_save()
        self._notify_listeners()

        if self._relay_change_count != result.confirmed_seq:
            await self._async_handle_post_step_change()
            return False, None
        return True, result.confirmed_seq

    async def _async_run_transition(self, run: _TransitionRun) -> None:
        """Run the state-confirmed click-cycling loop until target is reached."""
        try:
            ok, on_confirmed_seq = await self._async_ensure_on_for_transition(run)
            if not ok:
                return

            if (
                not run.cancel_to_off
                and not run.stop_requested
                and self._should_use_hardware_reset(run)
            ):
                if not await self._async_wait_post_on_settle(
                    run,
                    on_confirmed_seq,
                    stop_when_target_reached=not (
                        run.force_hardware_reset or self._sync_uncertain
                    ),
                ):
                    return
                ok, on_confirmed_seq = await self._async_execute_hardware_reset(run)
                if not ok:
                    return

            while (
                not run.cancel_to_off
                and not run.stop_requested
                and run.target_index is not None
                and self._current_index != run.target_index
            ):
                if not await self._async_wait_post_on_settle(run, on_confirmed_seq):
                    return
                ok, on_confirmed_seq = await self._async_execute_single_step(run)
                if not ok:
                    return
        finally:
            if self._active_run is run:
                self._active_run = None
            self._notify_listeners()

    async def _async_wait_off_dead_zone(
        self, run: _TransitionRun
    ) -> tuple[bool, int | None, bool]:
        """
        Wait until step_off_delay has elapsed after a very recent turn-off.

        Returns (should_continue, confirmed_seq_if_already_on, already_on).
        """
        if self._last_turned_off_at is None:
            return True, None, False
        remaining_off = self._config.step_off_delay - (
            self._clock() - self._last_turned_off_at
        )
        if remaining_off <= 0:
            return True, None, False

        outcome = await self._async_wait_stable(
            run,
            remaining_off,
            expected_on=False,
            expected_seq=self._relay_change_count,
            stop_when_target_reached=False,
            cancel_on_stop=True,
            cancel_on_off=True,
        )
        if outcome in (_WaitOutcome.CANCELLED, _WaitOutcome.DETACHED):
            return False, None, False
        if outcome == _WaitOutcome.EXTERNAL_CHANGE:
            if self.is_on:
                on_at = self._last_relay_on_at or self._clock()
                self._last_turned_on_at = on_at
                if self._handle_turn_on_after_off(on_at):
                    await self._async_save()
                    self._notify_listeners()
                return True, self._relay_change_count, True
            await self._async_mark_uncertain(
                "External light toggle detected before color step"
            )
            return False, None, False
        return True, None, False

    async def _async_ensure_on_for_transition(
        self, run: _TransitionRun
    ) -> tuple[bool, int | None]:
        """Ensure the light is ON before starting color steps."""
        if self._light is None:
            return False, None
        if self._light.is_on:
            return True, None

        should_continue, ext_seq, already_on = await self._async_wait_off_dead_zone(run)
        if not should_continue or already_on:
            return already_on, ext_seq

        result = await self._async_set_light_state_confirmed(
            run,
            desired_on=True,
            cancel_on_stop=False,
            cancel_on_off=False,
            abort_before_first_send_on_stop=True,
            abort_before_first_send_on_off=True,
            skip_retries_on_stop=True,
            skip_retries_on_off=True,
        )
        if self._light is None:
            return False, None
        if result.confirmed and result.confirmed_at is not None:
            self._last_turned_on_at = result.confirmed_at
            if self._handle_turn_on_after_off(result.confirmed_at):
                await self._async_save()
                self._notify_listeners()
            ok = not (run.cancel_to_off or run.stop_requested)
            return ok, (result.confirmed_seq if ok else None)

        if not run.cancel_to_off and not run.stop_requested:
            await self._async_mark_uncertain("Turn-on command not confirmed by spa")
        return False, None

    async def _async_wait_post_on_settle(
        self,
        run: _TransitionRun,
        on_confirmed_seq: int | None,
        *,
        stop_when_target_reached: bool = True,
    ) -> bool:
        """Wait for the configured ON settle delay before starting the next step."""
        if not self.is_on:
            self._last_turned_off_at = self._last_relay_off_at or self._clock()
            _LOGGER.info(
                "Light %s turned off externally during cycling; stopping",
                self.light_id,
            )
            return False
        if (
            on_confirmed_seq is not None
            and self._relay_change_count != on_confirmed_seq
        ):
            await self._async_mark_uncertain(
                "External light toggle detected during color step"
            )
            return False

        if self._last_turned_on_at is None:
            return True
        remaining = self._config.step_on_delay - (
            self._clock() - self._last_turned_on_at
        )
        if remaining <= 0:
            return True

        expected_seq = (
            on_confirmed_seq
            if on_confirmed_seq is not None
            else self._relay_change_count
        )
        outcome = await self._async_wait_stable(
            run,
            remaining,
            expected_on=True,
            expected_seq=expected_seq,
            stop_when_target_reached=stop_when_target_reached,
            cancel_on_stop=True,
            cancel_on_off=True,
        )
        if outcome == _WaitOutcome.EXTERNAL_CHANGE:
            if not self.is_on:
                self._last_turned_off_at = self._last_relay_off_at or self._clock()
                _LOGGER.info(
                    "Light %s turned off externally during cycling; stopping",
                    self.light_id,
                )
            else:
                await self._async_mark_uncertain(
                    "External light toggle detected during color step"
                )
            return False
        return outcome == _WaitOutcome.COMPLETED

    async def _async_execute_single_step(
        self, run: _TransitionRun
    ) -> tuple[bool, int | None]:
        """Execute one atomic OFF -> delay -> ON color advance pulse."""
        step_off = await self._async_step_off_phase(run)
        if step_off is None:
            return False, None
        return await self._async_step_on_phase(run, step_off)

    async def _async_step_off_phase(
        self, run: _TransitionRun, *, hold_delay: float | None = None
    ) -> _StepOffResult | None:
        """Turn the light OFF, confirm, and hold for hold_delay (or step_off_delay)."""
        if self._light is None:
            return None
        if not self.is_on:
            self._last_turned_off_at = self._last_relay_off_at or self._clock()
            _LOGGER.info(
                "Light %s turned off externally before color step; stopping",
                self.light_id,
            )
            return None

        result = await self._async_set_light_state_confirmed(
            run,
            desired_on=False,
            cancel_on_stop=False,
            cancel_on_off=False,
            abort_before_first_send_on_stop=True,
            abort_before_first_send_on_off=True,
            skip_retries_on_stop=True,
            skip_retries_on_off=True,
        )
        if self._light is None or run.cancel_to_off:
            if (
                run.cancel_to_off
                and result.confirmed
                and result.confirmed_at is not None
            ):
                self._last_turned_off_at = result.confirmed_at
            return None
        if (
            not result.confirmed
            or result.first_sent_at is None
            or result.confirmed_at is None
            or result.confirmed_seq is None
        ):
            if not (run.stop_requested and self.is_on):
                await self._async_mark_uncertain(
                    "Turn-off command not confirmed by spa"
                )
            return None

        # If turn_off() was requested, stop immediately leaving the light OFF.
        # If sync_color() was requested, finish turning back ON so the light stays ON.
        wait_outcome = await self._async_wait_stable(
            run,
            self._config.step_off_delay if hold_delay is None else hold_delay,
            expected_on=False,
            expected_seq=result.confirmed_seq,
            stop_when_target_reached=False,
            cancel_on_stop=False,
            cancel_on_off=True,
        )
        if wait_outcome != _WaitOutcome.COMPLETED:
            if wait_outcome == _WaitOutcome.CANCELLED:
                self._last_turned_off_at = result.confirmed_at
            elif wait_outcome == _WaitOutcome.EXTERNAL_CHANGE:
                if run.stop_requested:
                    run.failed_wind_down = True
                await self._async_mark_uncertain(
                    "Light turned back on externally during color step"
                )
            return None
        return _StepOffResult(
            first_sent_at=result.first_sent_at,
            confirmed_at=result.confirmed_at,
            confirmed_seq=result.confirmed_seq,
        )

    async def _async_handle_post_step_change(self) -> None:
        """Handle an external relay event arriving right on top of ON confirmation."""
        if not self.is_on:
            self._last_turned_off_at = self._last_relay_off_at or self._clock()
            _LOGGER.info(
                "Light %s turned off externally right after step; stopping",
                self.light_id,
            )
            return
        await self._async_mark_uncertain(
            "External light toggle detected during color step"
        )

    async def _async_step_on_phase(
        self, run: _TransitionRun, step_off: _StepOffResult
    ) -> tuple[bool, int | None]:
        """Turn the light back ON, confirm, verify pulse duration, and advance."""
        if (
            self._light is None
            or self.is_on
            or (self._relay_change_count != step_off.confirmed_seq)
        ):
            if self._light is not None:
                if run.stop_requested:
                    run.failed_wind_down = True
                await self._async_mark_uncertain(
                    "Light turned back on externally during color step"
                )
            return False, None

        result = await self._async_set_light_state_confirmed(
            run,
            desired_on=True,
            cancel_on_stop=False,
            cancel_on_off=False,
            skip_retries_on_off=True,
        )
        if self._light is None:
            return False, None
        if (
            not result.confirmed
            or result.confirmed_at is None
            or result.confirmed_seq is None
        ):
            self._last_turned_off_at = step_off.confirmed_at
            if run.stop_requested:
                run.failed_wind_down = True
            await self._async_mark_uncertain("Turn-on command not confirmed by spa")
            return False, None

        # Check worst-case physical OFF duration from when turn_off was first
        # sent to when turn_on was confirmed, so delayed OFF confirmations
        # cannot hide a pulse that actually exceeded cycle_window.
        max_off_duration = result.confirmed_at - step_off.first_sent_at
        confirmed_off_duration = result.confirmed_at - step_off.confirmed_at
        self._last_turned_on_at = result.confirmed_at
        if max_off_duration > self._config.cycle_window:
            if run.stop_requested:
                run.failed_wind_down = True
            await self._async_mark_uncertain(
                f"Off pulse took up to {max_off_duration:.1f}s "
                f"(exceeded {self._config.cycle_window:.1f}s cycle window)"
            )
            return False, None

        self._current_index = (self._current_index + 1) % len(self._config.colors)
        _LOGGER.debug(
            "Light %s stepped to %s (off pulse %.2fs, max %.2fs)",
            self.light_id,
            self.current_color,
            confirmed_off_duration,
            max_off_duration,
        )
        await self._async_save()
        self._notify_listeners()

        if self._relay_change_count != result.confirmed_seq:
            await self._async_handle_post_step_change()
            return False, None
        return True, result.confirmed_seq

    def _check_awaiting_confirmed(
        self, *, desired_on: bool
    ) -> tuple[float, int] | None:
        """Return (confirmed_at, confirmed_seq) if desired_on is already confirmed."""
        if (
            self._awaiting_confirmed_at is not None
            and self._awaiting_confirmed_seq is not None
        ):
            return self._awaiting_confirmed_at, self._awaiting_confirmed_seq
        if self._light is not None and bool(self._light.is_on) is desired_on:
            return self._clock(), self._relay_change_count
        return None

    async def _async_set_light_state_confirmed(  # noqa: PLR0911, PLR0912, PLR0913
        self,
        run: _TransitionRun,
        *,
        desired_on: bool,
        cancel_on_stop: bool,
        cancel_on_off: bool,
        abort_before_first_send_on_stop: bool = False,
        abort_before_first_send_on_off: bool = False,
        skip_retries_on_off: bool = False,
        skip_retries_on_stop: bool = False,
    ) -> _ConfirmResult:
        """Send turn_on/turn_off with retries until spa confirms desired state."""
        if self._light is None:
            return _ConfirmResult(confirmed=False)
        if bool(self._light.is_on) is desired_on:
            now = self._clock()
            return _ConfirmResult(
                confirmed=True,
                first_sent_at=now,
                confirmed_at=now,
                confirmed_seq=self._relay_change_count,
            )

        action_name = "on" if desired_on else "off"
        total_attempts = 1 + self._config.max_retries
        first_sent_at: float | None = None

        self._awaiting_state = desired_on
        self._awaiting_confirmed_at = None
        self._awaiting_confirmed_seq = None
        try:
            for attempt in range(1, total_attempts + 1):
                if self._light is None:
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                already = self._check_awaiting_confirmed(desired_on=desired_on)
                if already is not None:
                    return _ConfirmResult(
                        confirmed=True,
                        first_sent_at=first_sent_at or already[0],
                        confirmed_at=already[0],
                        confirmed_seq=already[1],
                    )
                if cancel_on_off and run.cancel_to_off:
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                if cancel_on_stop and run.stop_requested:
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                if (
                    abort_before_first_send_on_stop
                    and attempt == 1
                    and run.stop_requested
                ):
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                if (
                    abort_before_first_send_on_off
                    and attempt == 1
                    and run.cancel_to_off
                ):
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                if skip_retries_on_off and attempt > 1 and run.cancel_to_off:
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
                if skip_retries_on_stop and attempt > 1 and run.stop_requested:
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)

                self._signal_event.clear()
                if first_sent_at is None:
                    first_sent_at = self._clock()
                try:
                    if desired_on:
                        await self._light.async_turn_on()
                    else:
                        await self._light.async_turn_off()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Light %s turn_%s attempt %d/%d failed: %s",
                        self.light_id,
                        action_name,
                        attempt,
                        total_attempts,
                        err,
                    )
                    if attempt < total_attempts and not (
                        (skip_retries_on_off and run.cancel_to_off)
                        or (skip_retries_on_stop and run.stop_requested)
                    ):
                        await self._async_retry_backoff(
                            run,
                            desired_on=desired_on,
                            cancel_on_stop=cancel_on_stop or skip_retries_on_stop,
                            cancel_on_off=cancel_on_off or skip_retries_on_off,
                        )
                    continue

                (
                    confirmed,
                    confirmed_at,
                    confirmed_seq,
                ) = await self._async_wait_for_state(
                    run,
                    desired_on=desired_on,
                    max_wait=self._config.command_timeout,
                    cancel_on_stop=cancel_on_stop,
                    cancel_on_off=cancel_on_off,
                )
                if confirmed:
                    return _ConfirmResult(
                        confirmed=True,
                        first_sent_at=first_sent_at,
                        confirmed_at=confirmed_at,
                        confirmed_seq=confirmed_seq,
                    )
                if (cancel_on_off and run.cancel_to_off) or (
                    cancel_on_stop and run.stop_requested
                ):
                    return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)

                if attempt < total_attempts:
                    if (skip_retries_on_off and run.cancel_to_off) or (
                        skip_retries_on_stop and run.stop_requested
                    ):
                        return _ConfirmResult(
                            confirmed=False, first_sent_at=first_sent_at
                        )
                    _LOGGER.warning(
                        "Light %s turn_%s not confirmed within %.1fs "
                        "(attempt %d/%d); retrying",
                        self.light_id,
                        action_name,
                        self._config.command_timeout,
                        attempt,
                        total_attempts,
                    )
                    await self._async_retry_backoff(
                        run,
                        desired_on=desired_on,
                        cancel_on_stop=cancel_on_stop or skip_retries_on_stop,
                        cancel_on_off=cancel_on_off or skip_retries_on_off,
                    )

            already = self._check_awaiting_confirmed(desired_on=desired_on)
            if already is not None:
                return _ConfirmResult(
                    confirmed=True,
                    first_sent_at=first_sent_at or already[0],
                    confirmed_at=already[0],
                    confirmed_seq=already[1],
                )
            return _ConfirmResult(confirmed=False, first_sent_at=first_sent_at)
        finally:
            self._awaiting_state = None
            self._awaiting_confirmed_at = None
            self._awaiting_confirmed_seq = None

    async def _async_wait_for_state(
        self,
        run: _TransitionRun,
        *,
        desired_on: bool,
        max_wait: float,
        cancel_on_stop: bool,
        cancel_on_off: bool,
    ) -> tuple[bool, float | None, int | None]:
        """Wait up to max_wait for the backend light to report desired_on."""
        deadline = self._clock() + max_wait
        while True:
            self._signal_event.clear()
            if self._light is None:
                return False, None, None
            already = self._check_awaiting_confirmed(desired_on=desired_on)
            if already is not None:
                return True, already[0], already[1]
            if (cancel_on_off and run.cancel_to_off) or (
                cancel_on_stop and run.stop_requested
            ):
                return False, None, None
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False, None, None
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)

    async def _async_retry_backoff(
        self,
        run: _TransitionRun,
        *,
        desired_on: bool,
        cancel_on_stop: bool,
        cancel_on_off: bool,
    ) -> None:
        """Wait briefly between retry attempts, waking early on late confirmation."""
        if self._config.retry_backoff <= 0:
            return
        deadline = self._clock() + self._config.retry_backoff
        while True:
            self._signal_event.clear()
            if self._light is None:
                return
            if self._check_awaiting_confirmed(desired_on=desired_on) is not None:
                return
            if (cancel_on_off and run.cancel_to_off) or (
                cancel_on_stop and run.stop_requested
            ):
                return
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)

    async def _async_wait_stable(  # noqa: PLR0913
        self,
        run: _TransitionRun,
        duration: float,
        *,
        expected_on: bool,
        expected_seq: int,
        stop_when_target_reached: bool,
        cancel_on_stop: bool,
        cancel_on_off: bool,
    ) -> _WaitOutcome:
        """Wait for duration while monitoring for cancellation or external changes."""
        deadline = self._clock() + duration
        while True:
            self._signal_event.clear()
            if self._light is None:
                return _WaitOutcome.DETACHED
            if (cancel_on_off and run.cancel_to_off) or (
                cancel_on_stop and run.stop_requested
            ):
                return _WaitOutcome.CANCELLED
            if (
                bool(self._light.is_on) is not expected_on
                or self._relay_change_count != expected_seq
            ):
                return _WaitOutcome.EXTERNAL_CHANGE
            if (
                stop_when_target_reached
                and run.target_index is not None
                and self._current_index == run.target_index
            ):
                return _WaitOutcome.TARGET_REACHED
            remaining = deadline - self._clock()
            if remaining <= 0:
                return _WaitOutcome.COMPLETED
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)
