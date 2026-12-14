"""Click-to-cycle light color controller for switched Gecko spa lights."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

_LOGGER = logging.getLogger(__name__)

# Placeholder default color sequence until the exact Bullfrog A7 2024 sequence
# is confirmed. Can also be customized via the integration Options flow.
DEFAULT_LIGHT_COLOR_SEQUENCE: tuple[str, ...] = (
    "White",
    "Blue",
    "Cyan",
    "Green",
    "Yellow",
    "Orange",
    "Red",
    "Violet",
    "Color Fade",
    "Color Wheel",
)
DEFAULT_LIGHT_COLOR_CYCLE_ENABLED = True
DEFAULT_LIGHT_STEP_OFF_DELAY = 1.0
DEFAULT_LIGHT_STEP_ON_DELAY = 1.0
DEFAULT_LIGHT_COMMAND_TIMEOUT = 3.0
DEFAULT_LIGHT_CYCLE_WINDOW = 4.0
DEFAULT_LIGHT_MAX_RETRIES = 2

MIN_COLORS_REQUIRED = 2
MIN_STEP_OFF_DELAY = 0.2
MAX_STEP_OFF_DELAY = 5.0
MIN_STEP_ON_DELAY = 0.2
MAX_STEP_ON_DELAY = 5.0
MIN_COMMAND_TIMEOUT = 1.0
MAX_COMMAND_TIMEOUT = 15.0
MIN_CYCLE_WINDOW = 0.5
MAX_CYCLE_WINDOW = 15.0
MIN_MAX_RETRIES = 0
MAX_MAX_RETRIES = 5
MIN_WINDOW_MARGIN = 0.5
MIN_EXTERNAL_CYCLE_OFF_SECONDS = 0.2
DEFAULT_RETRY_BACKOFF_SECONDS = 0.2

OPT_LIGHT_COLOR_CYCLE_ENABLED = "light_color_cycle_enabled"
OPT_LIGHT_COLOR_SEQUENCE = "light_color_sequence"
OPT_LIGHT_STEP_OFF_DELAY = "light_step_off_delay"
OPT_LIGHT_STEP_ON_DELAY = "light_step_on_delay"
OPT_LIGHT_COMMAND_TIMEOUT = "light_command_timeout"
OPT_LIGHT_CYCLE_WINDOW = "light_cycle_window"
OPT_LIGHT_MAX_RETRIES = "light_max_retries"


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


def _split_raw_sequence(raw: str | Sequence[str]) -> list[str]:
    """Split a raw color sequence string or iterable into stripped non-empty items."""
    if isinstance(raw, str):
        items = raw.replace("\n", ",").split(",")
    else:
        items = [str(item) for item in raw]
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
    """Coerce an option value to a clamped float."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """Coerce an option value to a clamped int."""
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
        return cls(
            enabled=enabled,
            colors=colors,
            step_off_delay=step_off_delay,
            step_on_delay=step_on_delay,
            command_timeout=command_timeout,
            cycle_window=cycle_window,
            max_retries=max_retries,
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

        self._target_index: int | None = None
        self._is_cycling = False
        self._cancel_to_off = False
        self._stop_requested = False
        self._command_gen = 0

        self._last_known_is_on: bool | None = None
        self._last_turned_off_at: float | None = None
        self._last_turned_on_at: float | None = None
        self._awaiting_state: bool | None = None
        self._awaiting_confirmed_at: float | None = None

        self._transition_task: asyncio.Task[None] | None = None
        self._pending_saves: set[asyncio.Task[None]] = set()
        self._signal_event = asyncio.Event()
        self._listeners: list[Callable[[], None]] = []

    @property
    def enabled(self) -> bool:
        """Return True if color cycling is enabled and configured."""
        return self._config.enabled and len(self._config.colors) >= MIN_COLORS_REQUIRED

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
        if self._target_index is None:
            return None
        return self._config.colors[self._target_index]

    @property
    def is_cycling(self) -> bool:
        """Return True while a color transition is in progress."""
        return self._is_cycling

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
        if self._is_cycling:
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
        if isinstance(saved_idx, int) and 0 <= saved_idx < len(self._config.colors):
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

        if previous_target is not None:
            self._target_index = _find_color_index(config.colors, previous_target)
        self._notify_listeners()

    def attach(self, light: LightBackend) -> None:
        """Attach this controller to a live geckolib light backend."""
        if self._light is light:
            return
        self._unwatch_light()
        self._light = light
        self._last_known_is_on = bool(light.is_on)
        self._last_turned_off_at = None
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
        self._is_cycling = False
        self._target_index = None
        self._cancel_to_off = False
        self._stop_requested = False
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
        new_is_on = bool(self._light.is_on)
        prev_is_on = self._last_known_is_on
        self._last_known_is_on = new_is_on
        if (
            self._awaiting_state is not None
            and self._awaiting_confirmed_at is None
            and new_is_on is self._awaiting_state
        ):
            self._awaiting_confirmed_at = self._clock()
        self._signal_event.set()

        if self._is_cycling:
            return

        now = self._clock()
        if prev_is_on is True and new_is_on is False:
            self._last_turned_off_at = now
        elif prev_is_on is False and new_is_on is True:
            self._last_turned_on_at = now
            if self._handle_turn_on_after_off(now):
                self._schedule_save()
                self._notify_listeners()

    def _handle_turn_on_after_off(self, on_at: float) -> bool:
        """Advance color index if an OFF->ON transition occurred within cycle window."""
        if self._last_turned_off_at is None:
            return False
        off_duration = on_at - self._last_turned_off_at
        self._last_turned_off_at = None
        if (
            self._config.min_external_cycle_off
            <= off_duration
            <= self._config.cycle_window
        ):
            self._current_index = (self._current_index + 1) % len(self._config.colors)
            _LOGGER.debug(
                "Light %s rapid off/on (%.2fs) detected; tracked color -> %s",
                self.light_id,
                off_duration,
                self.current_color,
            )
            return True
        return False

    def _schedule_save(self) -> None:
        """Schedule asynchronous persistence from a synchronous callback."""
        if self._on_persist is None:
            return
        task = asyncio.create_task(self._async_save())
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

    def _has_active_transition(self) -> bool:
        """Return True if a transition task is currently running."""
        return self._transition_task is not None and not self._transition_task.done()

    async def _async_wait_transition_exit(self) -> None:
        """Await completion of the currently active transition task, if any."""
        task = self._transition_task
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def async_select_color(self, color: str) -> None:
        """Select a target color directly, starting or retargeting click-cycling."""
        target_idx = _find_color_index(self._config.colors, color)
        if target_idx is None:
            msg = f"Unknown color '{color}'; valid colors are {self.colors}"
            raise ValueError(msg)

        if self._light is None:
            return

        my_gen = self._next_generation()

        # If a transition is running and not winding down, retarget in place.
        if (
            self._has_active_transition()
            and not self._cancel_to_off
            and not self._stop_requested
        ):
            self._target_index = target_idx
            self._signal_event.set()
            self._notify_listeners()
            return

        # If an older transition is winding down due to turn_off/sync, wait first.
        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        if self.is_on and self._current_index == target_idx:
            self._target_index = None
            self._notify_listeners()
            return

        self._cancel_to_off = False
        self._stop_requested = False
        self._target_index = target_idx
        self._transition_task = asyncio.create_task(self._async_run_transition())

    async def async_step_next(self) -> None:
        """Advance to the next color in the sequence (or +1 beyond active target)."""
        base_idx = (
            self._target_index
            if (
                self._has_active_transition()
                and not self._cancel_to_off
                and not self._stop_requested
                and self._target_index is not None
            )
            else self._current_index
        )
        next_idx = (base_idx + 1) % len(self._config.colors)
        await self.async_select_color(self._config.colors[next_idx])

    async def async_turn_on(self) -> None:
        """Turn on the light while preserving its remembered color."""
        if self._light is None:
            return

        my_gen = self._next_generation()

        if (
            self._has_active_transition()
            and not self._cancel_to_off
            and not self._stop_requested
        ):
            return

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        if not self.is_on:
            await self._light.async_turn_on()

    async def async_turn_off(self) -> None:
        """Stop any active color cycling and turn the light off."""
        if self._light is None:
            return

        my_gen = self._next_generation()
        self._cancel_to_off = True
        self._target_index = None
        self._signal_event.set()

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen or self._light is None:
                return

        self._cancel_to_off = False
        if self.is_on:
            await self._light.async_turn_off()

    async def async_sync_color(self, color: str) -> None:
        """Calibrate the tracked color position without toggling the spa light."""
        synced_idx = _find_color_index(self._config.colors, color)
        if synced_idx is None:
            msg = f"Unknown color '{color}'; valid colors are {self.colors}"
            raise ValueError(msg)

        my_gen = self._next_generation()
        self._stop_requested = True
        self._target_index = None
        self._signal_event.set()

        if self._has_active_transition():
            await self._async_wait_transition_exit()
            if self._command_gen != my_gen:
                return

        self._current_index = synced_idx
        self._sync_uncertain = False
        self._sync_reason = None
        self._stop_requested = False
        await self._async_save()
        self._notify_listeners()

    async def _async_run_transition(self) -> None:
        """Run the state-confirmed click-cycling loop until target is reached."""
        self._is_cycling = True
        self._notify_listeners()
        try:
            if not await self._async_ensure_on_for_transition():
                return

            while (
                not self._cancel_to_off
                and not self._stop_requested
                and self._target_index is not None
                and self._current_index != self._target_index
            ):
                if not await self._async_wait_post_on_settle():
                    return
                if not await self._async_execute_single_step():
                    return
        finally:
            self._is_cycling = False
            self._target_index = None
            self._notify_listeners()

    async def _async_ensure_on_for_transition(self) -> bool:
        """Ensure the light is ON before starting color steps."""
        if self._light is None:
            return False
        if self._light.is_on:
            return True

        confirmed, on_at = await self._async_set_light_state_confirmed(
            desired_on=True,
            cancel_on_stop=True,
            cancel_on_off=True,
        )
        if self._cancel_to_off or self._stop_requested or self._light is None:
            return False
        if not confirmed or on_at is None:
            await self._async_mark_uncertain("Turn-on command not confirmed by spa")
            return False

        self._last_turned_on_at = on_at
        if self._handle_turn_on_after_off(on_at):
            await self._async_save()
            self._notify_listeners()
        return True

    async def _async_wait_post_on_settle(self) -> bool:
        """Wait for the configured ON settle delay before starting the next step."""
        if self._last_turned_on_at is None:
            return True
        remaining = self._config.step_on_delay - (
            self._clock() - self._last_turned_on_at
        )
        if remaining <= 0:
            return True

        outcome = await self._async_wait_stable(
            remaining,
            expected_on=True,
            stop_when_target_reached=True,
            cancel_on_stop=True,
            cancel_on_off=True,
        )
        if outcome == _WaitOutcome.EXTERNAL_CHANGE:
            self._last_turned_off_at = self._clock()
            _LOGGER.info(
                "Light %s turned off externally during cycling; stopping",
                self.light_id,
            )
            return False
        return outcome == _WaitOutcome.COMPLETED

    async def _async_execute_single_step(self) -> bool:
        """Execute one atomic OFF -> delay -> ON color advance pulse."""
        off_at = await self._async_step_off_phase()
        if off_at is None:
            return False
        return await self._async_step_on_phase(off_at)

    async def _async_step_off_phase(self) -> float | None:
        """Turn the light OFF, confirm, and hold for step_off_delay."""
        off_confirmed, off_at = await self._async_set_light_state_confirmed(
            desired_on=False,
            cancel_on_stop=False,
            cancel_on_off=True,
            abort_before_first_send_on_stop=True,
            skip_retries_on_stop=True,
        )
        if self._light is None:
            return None
        if self._cancel_to_off:
            if off_confirmed and off_at is not None:
                self._last_turned_off_at = off_at
            return None
        if not off_confirmed or off_at is None:
            if self._stop_requested and self.is_on:
                return None
            await self._async_mark_uncertain("Turn-off command not confirmed by spa")
            return None

        # If turn_off() was requested, stop immediately leaving the light OFF.
        # If sync_color() was requested, finish turning back ON so the light stays ON.
        wait_outcome = await self._async_wait_stable(
            self._config.step_off_delay,
            expected_on=False,
            stop_when_target_reached=False,
            cancel_on_stop=False,
            cancel_on_off=True,
        )
        if wait_outcome != _WaitOutcome.COMPLETED:
            if wait_outcome == _WaitOutcome.CANCELLED:
                self._last_turned_off_at = off_at
            elif wait_outcome == _WaitOutcome.EXTERNAL_CHANGE:
                await self._async_mark_uncertain(
                    "Light turned back on externally during color step"
                )
            return None
        return off_at

    async def _async_step_on_phase(self, off_at: float) -> bool:
        """Turn the light back ON, confirm, verify pulse duration, and advance."""
        on_confirmed, on_at = await self._async_set_light_state_confirmed(
            desired_on=True,
            cancel_on_stop=False,
            cancel_on_off=False,
            skip_retries_on_off=True,
        )
        if self._light is None:
            return False
        if not on_confirmed or on_at is None:
            self._last_turned_off_at = off_at
            await self._async_mark_uncertain("Turn-on command not confirmed by spa")
            return False

        off_duration = on_at - off_at
        self._last_turned_on_at = on_at
        if off_duration > self._config.cycle_window:
            await self._async_mark_uncertain(
                f"Off pulse took {off_duration:.1f}s "
                f"(exceeded {self._config.cycle_window:.1f}s cycle window)"
            )
            return False

        self._current_index = (self._current_index + 1) % len(self._config.colors)
        _LOGGER.debug(
            "Light %s stepped to %s (off pulse %.2fs)",
            self.light_id,
            self.current_color,
            off_duration,
        )
        await self._async_save()
        self._notify_listeners()
        return True

    async def _async_set_light_state_confirmed(  # noqa: PLR0911, PLR0912, PLR0913
        self,
        *,
        desired_on: bool,
        cancel_on_stop: bool,
        cancel_on_off: bool,
        abort_before_first_send_on_stop: bool = False,
        skip_retries_on_off: bool = False,
        skip_retries_on_stop: bool = False,
    ) -> tuple[bool, float | None]:
        """Send turn_on/turn_off with retries until spa confirms desired state."""
        if self._light is None:
            return False, None
        if bool(self._light.is_on) is desired_on:
            return True, self._clock()

        action_name = "on" if desired_on else "off"
        total_attempts = 1 + self._config.max_retries

        for attempt in range(1, total_attempts + 1):
            if self._light is None:
                return False, None
            if cancel_on_off and self._cancel_to_off:
                return False, None
            if cancel_on_stop and self._stop_requested:
                return False, None
            if (
                abort_before_first_send_on_stop
                and attempt == 1
                and self._stop_requested
            ):
                return False, None
            if skip_retries_on_off and attempt > 1 and self._cancel_to_off:
                return False, None
            if skip_retries_on_stop and attempt > 1 and self._stop_requested:
                return False, None

            self._awaiting_state = desired_on
            self._awaiting_confirmed_at = None
            self._signal_event.clear()
            try:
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
                        (skip_retries_on_off and self._cancel_to_off)
                        or (skip_retries_on_stop and self._stop_requested)
                    ):
                        await self._async_retry_backoff(
                            cancel_on_stop=cancel_on_stop or skip_retries_on_stop,
                            cancel_on_off=cancel_on_off or skip_retries_on_off,
                        )
                    continue

                confirmed, confirmed_at = await self._async_wait_for_state(
                    desired_on=desired_on,
                    max_wait=self._config.command_timeout,
                    cancel_on_stop=cancel_on_stop,
                    cancel_on_off=cancel_on_off,
                )
            finally:
                self._awaiting_state = None
                self._awaiting_confirmed_at = None
            if confirmed:
                return True, confirmed_at
            if (cancel_on_off and self._cancel_to_off) or (
                cancel_on_stop and self._stop_requested
            ):
                return False, None

            if attempt < total_attempts:
                if (skip_retries_on_off and self._cancel_to_off) or (
                    skip_retries_on_stop and self._stop_requested
                ):
                    return False, None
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
                    cancel_on_stop=cancel_on_stop or skip_retries_on_stop,
                    cancel_on_off=cancel_on_off or skip_retries_on_off,
                )

        return False, None

    async def _async_wait_for_state(
        self,
        *,
        desired_on: bool,
        max_wait: float,
        cancel_on_stop: bool,
        cancel_on_off: bool,
    ) -> tuple[bool, float | None]:
        """Wait up to max_wait for the backend light to report desired_on."""
        deadline = self._clock() + max_wait
        while True:
            self._signal_event.clear()
            if self._light is None:
                return False, None
            if self._awaiting_confirmed_at is not None:
                return True, self._awaiting_confirmed_at
            if bool(self._light.is_on) is desired_on:
                return True, self._clock()
            if (cancel_on_off and self._cancel_to_off) or (
                cancel_on_stop and self._stop_requested
            ):
                return False, None
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False, None
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)

    async def _async_retry_backoff(
        self,
        *,
        cancel_on_stop: bool,
        cancel_on_off: bool,
    ) -> None:
        """Wait briefly between command retry attempts."""
        if self._config.retry_backoff <= 0:
            return
        deadline = self._clock() + self._config.retry_backoff
        while True:
            self._signal_event.clear()
            if self._light is None:
                return
            if (cancel_on_off and self._cancel_to_off) or (
                cancel_on_stop and self._stop_requested
            ):
                return
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)

    async def _async_wait_stable(
        self,
        duration: float,
        *,
        expected_on: bool,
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
            if (cancel_on_off and self._cancel_to_off) or (
                cancel_on_stop and self._stop_requested
            ):
                return _WaitOutcome.CANCELLED
            if bool(self._light.is_on) is not expected_on:
                return _WaitOutcome.EXTERNAL_CHANGE
            if (
                stop_when_target_reached
                and self._target_index is not None
                and self._current_index == self._target_index
            ):
                return _WaitOutcome.TARGET_REACHED
            remaining = deadline - self._clock()
            if remaining <= 0:
                return _WaitOutcome.COMPLETED
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._signal_event.wait(), timeout=remaining)
