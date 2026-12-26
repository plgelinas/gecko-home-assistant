"""Adds config flow for Gecko."""

import logging
import uuid
from collections.abc import Sequence
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import callback

from .const import (  # pylint: disable=unused-import
    CONF_CLIENT_ID,
    CONF_SPA_ADDRESS,
    CONF_SPA_IDENTIFIER,
    CONF_SPA_NAME,
    DOMAIN,
    MAX_TARGET_TEMP_KEY,
    MIN_TARGET_TEMP_KEY,
    SHOW_PING_KEY,
    STARTUP_MESSAGE,
)
from .light_color import (
    DEFAULT_LIGHT_COLOR_CYCLE_ENABLED,
    DEFAULT_LIGHT_COLOR_SEQUENCE,
    DEFAULT_LIGHT_COMMAND_TIMEOUT,
    DEFAULT_LIGHT_CYCLE_WINDOW,
    DEFAULT_LIGHT_MAX_RETRIES,
    DEFAULT_LIGHT_RESET_COLOR,
    DEFAULT_LIGHT_RESET_ENABLED,
    DEFAULT_LIGHT_RESET_OFF_DELAY,
    DEFAULT_LIGHT_STEP_OFF_DELAY,
    DEFAULT_LIGHT_STEP_ON_DELAY,
    MAX_COMMAND_TIMEOUT,
    MAX_CYCLE_WINDOW,
    MAX_MAX_RETRIES,
    MAX_RESET_OFF_DELAY,
    MAX_STEP_OFF_DELAY,
    MAX_STEP_ON_DELAY,
    MIN_COMMAND_TIMEOUT,
    MIN_CYCLE_WINDOW,
    MIN_MAX_RETRIES,
    MIN_RESET_OFF_DELAY,
    MIN_STEP_OFF_DELAY,
    MIN_STEP_ON_DELAY,
    OPT_LIGHT_COLOR_CYCLE_ENABLED,
    OPT_LIGHT_COLOR_SEQUENCE,
    OPT_LIGHT_COMMAND_TIMEOUT,
    OPT_LIGHT_CYCLE_WINDOW,
    OPT_LIGHT_MAX_RETRIES,
    OPT_LIGHT_RESET_COLOR,
    OPT_LIGHT_RESET_ENABLED,
    OPT_LIGHT_RESET_OFF_DELAY,
    OPT_LIGHT_STEP_OFF_DELAY,
    OPT_LIGHT_STEP_ON_DELAY,
    format_color_sequence,
    validate_color_sequence,
)
from .spa_manager import GeckoSpaManager

_LOGGER = logging.getLogger(__name__)


class GeckoFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for Gecko."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow handler class."""
        _LOGGER.info(STARTUP_MESSAGE)

        self._errors = {}
        self._static_ip = None
        self._client_id = f"{uuid.uuid4()}"
        self._spaman = GeckoSpaManager(self._client_id, None, None)
        self._spaman_entered = False

    async def _async_close_spaman(self) -> None:
        """Close the temporary spa manager used during discovery."""
        if self._spaman_entered:
            self._spaman_entered = False
            await self._spaman.__aexit__(None, None, None)

    def async_show_user_form(self) -> ConfigFlowResult:
        """Let the user provide an IP address, or indicate they want to search."""
        data_schema = {
            vol.Optional(
                CONF_SPA_ADDRESS,
            ): str,
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(data_schema),
            errors=self._errors,
        )

    def async_show_select_form(self) -> ConfigFlowResult:
        """Show the select a spa form."""
        _LOGGER.info("Found %s on the network", self._spaman.spa_descriptors)

        # Let the user choose which spa to connect to
        data_schema = {
            vol.Required(
                CONF_SPA_NAME,
            ): vol.In([spa.name for spa in self._spaman.spa_descriptors]),
        }

        return self.async_show_form(
            step_id="pick",
            data_schema=vol.Schema(data_schema),
            errors=self._errors,
        )

    async def _async_step_with_address(self, user_addr: str) -> ConfigFlowResult:
        # And that there is a spa there to connect to ...
        await self._spaman.async_set_spa_info(user_addr, None, None)
        await self._spaman.wait_for_descriptors()

        if self._spaman.spa_descriptors is None:
            self._errors["base"] = "no_spa"
            return self.async_show_user_form()

        if len(self._spaman.spa_descriptors) == 0:
            self._errors["base"] = "no_spa"
            return self.async_show_user_form()

        self._static_ip = user_addr
        self._errors = {}
        return self.async_show_select_form()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask user to take next step."""
        _LOGGER.debug("async_step_user user_input = %s", user_input)

        if user_input is None:
            _LOGGER.info("Choose scan or address")
            if not self._spaman_entered:
                await self._spaman.__aenter__()
                self._spaman_entered = True
            # Clear errors
            self._errors = {}
            return self.async_show_user_form()

        # We got something as an address ...
        if CONF_SPA_ADDRESS in user_input:
            user_addr = user_input[CONF_SPA_ADDRESS]
            _LOGGER.info("User provided address '%s'", user_addr)
            return await self._async_step_with_address(user_addr)

        _LOGGER.info("No address provided, so wait for scan to complete...")
        await self._spaman.wait_for_descriptors()
        _LOGGER.info("Scan is complete")

        if not self._spaman.spa_descriptors:
            # There are no spas found on your network
            _LOGGER.warning("No spas found on the local network")
            await self._async_close_spaman()
            return self.async_abort(reason="no_spas")

        self._errors = {}
        return self.async_show_select_form()

    async def async_step_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """After user has picked a spa."""
        _LOGGER.info("Async step user has picked {%s}", user_input)

        # We have previously selected a spaname from the list, so now
        # connect to the identifier for that spa
        spa_name = user_input[CONF_SPA_NAME]
        _LOGGER.info(
            "Previously, the user selected spa %s to configure, locate it in %s",
            spa_name,
            self._spaman.spa_descriptors,
        )

        spa = next(spa for spa in self._spaman.spa_descriptors if spa.name == spa_name)
        config_data = {
            CONF_SPA_NAME: spa_name,
            CONF_SPA_IDENTIFIER: spa.identifier_as_string,
            CONF_SPA_ADDRESS: self._static_ip,
            CONF_CLIENT_ID: self._client_id,
        }
        await self._async_close_spaman()
        return self.async_create_entry(
            title=user_input[CONF_SPA_NAME], data=config_data
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user change the address of a spa that is already set up."""
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            # The address isn't probed here. A wrong one shows on the status
            # sensor after the reload, and can be corrected the same way.
            return self.async_update_reload_and_abort(
                entry,
                data_updates={CONF_SPA_ADDRESS: user_input.get(CONF_SPA_ADDRESS)},
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SPA_ADDRESS,
                        description={
                            "suggested_value": entry.data.get(CONF_SPA_ADDRESS)
                        },
                    ): str,
                }
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> config_entries.OptionsFlow:
        """Get options flow implementation class."""
        return GeckoOptionsFlowHandler(config_entry)


class GeckoOptionsFlowHandler(config_entries.OptionsFlow):
    """Gecko config flow options handler."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        # config_entry is provided by the OptionsFlow base class property in
        # HA 2024.11+; assigning it here crashes on 2025.12+ (upstream #233)
        self.options = dict(config_entry.options)

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Manage the options."""
        return await self.async_step_user()

    @staticmethod
    def _resolve_default_sequence(current: dict[str, Any], *, is_initial: bool) -> str:
        """Return a displayable color sequence string for the options form."""
        raw = current.get(OPT_LIGHT_COLOR_SEQUENCE)
        if isinstance(raw, str):
            if is_initial and not raw.strip():
                return format_color_sequence(DEFAULT_LIGHT_COLOR_SEQUENCE)
            return raw
        if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
            return format_color_sequence(raw)
        return format_color_sequence(DEFAULT_LIGHT_COLOR_SEQUENCE)

    @staticmethod
    def _validate_light_color_options(
        user_input: dict[str, Any], errors: dict[str, str]
    ) -> list[str]:
        """Validate light color cycling options and return parsed colors."""
        parsed_colors, seq_error = validate_color_sequence(
            user_input.get(OPT_LIGHT_COLOR_SEQUENCE, "")
        )
        if seq_error is not None:
            errors[OPT_LIGHT_COLOR_SEQUENCE] = seq_error

        off_delay = float(
            user_input.get(OPT_LIGHT_STEP_OFF_DELAY, DEFAULT_LIGHT_STEP_OFF_DELAY)
        )
        cycle_window = float(
            user_input.get(OPT_LIGHT_CYCLE_WINDOW, DEFAULT_LIGHT_CYCLE_WINDOW)
        )
        if off_delay >= cycle_window:
            errors[OPT_LIGHT_STEP_OFF_DELAY] = "off_delay_exceeds_window"

        if bool(user_input.get(OPT_LIGHT_RESET_ENABLED, DEFAULT_LIGHT_RESET_ENABLED)):
            raw_reset_color = user_input.get(
                OPT_LIGHT_RESET_COLOR, DEFAULT_LIGHT_RESET_COLOR
            )
            reset_color = (
                raw_reset_color.strip() if isinstance(raw_reset_color, str) else ""
            )
            if (
                reset_color
                and parsed_colors
                and not any(
                    c.casefold() == reset_color.casefold() for c in parsed_colors
                )
            ):
                errors[OPT_LIGHT_RESET_COLOR] = "unknown_reset_color"

            reset_off_delay = float(
                user_input.get(OPT_LIGHT_RESET_OFF_DELAY, DEFAULT_LIGHT_RESET_OFF_DELAY)
            )
            if reset_off_delay <= cycle_window:
                errors[OPT_LIGHT_RESET_OFF_DELAY] = "reset_delay_within_window"

        return parsed_colors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        current = dict(self.options)
        if user_input is not None:
            current = dict(user_input)
            if user_input.get(MIN_TARGET_TEMP_KEY, float("-inf")) >= user_input.get(
                MAX_TARGET_TEMP_KEY, float("inf")
            ):
                errors["base"] = "min_above_max"

            if user_input.get(OPT_LIGHT_COLOR_CYCLE_ENABLED, False):
                parsed_colors = self._validate_light_color_options(user_input, errors)
                if not errors:
                    # Replaced rather than updated, so that a temperature limit
                    # the user cleared from the form is removed.
                    self.options = dict(user_input)
                    self.options[OPT_LIGHT_COLOR_SEQUENCE] = format_color_sequence(
                        parsed_colors
                    )
                    return await self._update_options()
            elif not errors:
                previous_seq = self.options.get(OPT_LIGHT_COLOR_SEQUENCE)
                # Replaced rather than updated, so that a temperature limit
                # the user cleared from the form is removed.
                self.options = dict(user_input)
                if OPT_LIGHT_COLOR_SEQUENCE in user_input:
                    raw_seq = user_input.get(OPT_LIGHT_COLOR_SEQUENCE, "")
                    if not isinstance(raw_seq, str) or not raw_seq.strip():
                        if isinstance(previous_seq, str) and previous_seq.strip():
                            self.options[OPT_LIGHT_COLOR_SEQUENCE] = previous_seq
                        else:
                            self.options.pop(OPT_LIGHT_COLOR_SEQUENCE, None)
                return await self._update_options()

        default_sequence = self._resolve_default_sequence(
            current, is_initial=user_input is None
        )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        SHOW_PING_KEY, default=current.get(SHOW_PING_KEY, False)
                    ): bool,
                    **{
                        vol.Optional(
                            key, description={"suggested_value": current.get(key)}
                        ): vol.Coerce(float)
                        for key in (MIN_TARGET_TEMP_KEY, MAX_TARGET_TEMP_KEY)
                    },
                    vol.Required(
                        OPT_LIGHT_COLOR_CYCLE_ENABLED,
                        default=current.get(
                            OPT_LIGHT_COLOR_CYCLE_ENABLED,
                            DEFAULT_LIGHT_COLOR_CYCLE_ENABLED,
                        ),
                    ): bool,
                    vol.Optional(
                        OPT_LIGHT_COLOR_SEQUENCE,
                        default=default_sequence,
                    ): str,
                    vol.Required(
                        OPT_LIGHT_STEP_OFF_DELAY,
                        default=current.get(
                            OPT_LIGHT_STEP_OFF_DELAY, DEFAULT_LIGHT_STEP_OFF_DELAY
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=MIN_STEP_OFF_DELAY, max=MAX_STEP_OFF_DELAY),
                    ),
                    vol.Required(
                        OPT_LIGHT_STEP_ON_DELAY,
                        default=current.get(
                            OPT_LIGHT_STEP_ON_DELAY, DEFAULT_LIGHT_STEP_ON_DELAY
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=MIN_STEP_ON_DELAY, max=MAX_STEP_ON_DELAY),
                    ),
                    vol.Required(
                        OPT_LIGHT_COMMAND_TIMEOUT,
                        default=current.get(
                            OPT_LIGHT_COMMAND_TIMEOUT, DEFAULT_LIGHT_COMMAND_TIMEOUT
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=MIN_COMMAND_TIMEOUT, max=MAX_COMMAND_TIMEOUT),
                    ),
                    vol.Required(
                        OPT_LIGHT_CYCLE_WINDOW,
                        default=current.get(
                            OPT_LIGHT_CYCLE_WINDOW, DEFAULT_LIGHT_CYCLE_WINDOW
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=MIN_CYCLE_WINDOW, max=MAX_CYCLE_WINDOW),
                    ),
                    vol.Required(
                        OPT_LIGHT_MAX_RETRIES,
                        default=current.get(
                            OPT_LIGHT_MAX_RETRIES, DEFAULT_LIGHT_MAX_RETRIES
                        ),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_MAX_RETRIES, max=MAX_MAX_RETRIES),
                    ),
                    vol.Required(
                        OPT_LIGHT_RESET_ENABLED,
                        default=current.get(
                            OPT_LIGHT_RESET_ENABLED, DEFAULT_LIGHT_RESET_ENABLED
                        ),
                    ): bool,
                    vol.Optional(
                        OPT_LIGHT_RESET_COLOR,
                        default=current.get(
                            OPT_LIGHT_RESET_COLOR, DEFAULT_LIGHT_RESET_COLOR
                        ),
                    ): str,
                    vol.Required(
                        OPT_LIGHT_RESET_OFF_DELAY,
                        default=current.get(
                            OPT_LIGHT_RESET_OFF_DELAY, DEFAULT_LIGHT_RESET_OFF_DELAY
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=MIN_RESET_OFF_DELAY, max=MAX_RESET_OFF_DELAY),
                    ),
                }
            ),
            errors=errors,
        )

    async def _update_options(self) -> ConfigFlowResult:
        """Update config entry options."""
        return self.async_create_entry(
            title=self.config_entry.data.get(CONF_SPA_NAME), data=self.options
        )
