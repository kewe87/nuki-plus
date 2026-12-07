from __future__ import annotations

import ipaddress
import logging
import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, section
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .constants import (
    AUTH_AUTO,
    AUTH_MODES,
    CONF_ACTION_RETRIES,
    CONF_AUTH_MODE,
    CONF_FIRMWARE_CHECK,
    DEFAULT_FIRMWARE_CHECK,
    CONF_LOGBOOK,
    CONF_PROBLEM_LOG_LEVEL,
    CONF_REPAIRS,
    CONF_WATCH_LOG,
    DEFAULT_LOGBOOK,
    DEFAULT_PROBLEM_LOG_LEVEL,
    DEFAULT_REPAIRS,
    DEFAULT_WATCH_LOG,
    PROBLEM_LOG_LEVELS,
    CONF_WEBHOOK_ID,
    DEFAULT_ACTION_RETRIES,
    DOMAIN,
)
if TYPE_CHECKING:
    # Only an annotation; it lives in homeassistant.components.dhcp before HA 2025.2.
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .nuki import NukiAuthError, NukiError, NukiInterface, redact

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
TEXT = TextSelector()
URL = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))


def _seconds(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s")
    )


def _moved_address(address: str, ip: str) -> str | None:
    """The new address of a bridge found at ip, or None to leave the address alone.

    Only an IP address is replaced (keeping a port), a host name is kept: it follows the bridge itself.
    """
    host, sep, port = address.rpartition(":") if address.count(":") == 1 else (address, "", "")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    new = f"{ip}{sep}{port}"
    return new if new != address else None


async def _validate(hass: HomeAssistant, config: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Check the credentials. Returns (title, unique_id, error)."""
    nuki = NukiInterface(
        hass,
        bridge=config.get("address"),
        token=config.get("token"),
        web_token=config.get("web_token"),
        auth_mode=config.get(CONF_AUTH_MODE, AUTH_AUTO),
    )
    title = None
    unique_id = None
    if nuki.token:
        try:
            info = await nuki.resolve_auth()
            unique_id = info.get("ids", {}).get("hardwareId")
            devices = await nuki.bridge_list()
        except NukiAuthError:
            return None, None, "invalid_bridge_token"
        except NukiError as err:
            _LOGGER.warning("Bridge check failed: %s", redact(err))
            return None, None, "cannot_connect"
        title = next(iter(devices.values()), {}).get("name")
        if not title:
            return None, None, "no_devices"
    if nuki.web_token:
        try:
            devices = await nuki.web_list()
        except NukiError as err:
            _LOGGER.warning("Web API check failed: %s", redact(err))
            return None, None, "invalid_web_token"
        title = title or next(iter(devices.values()), {}).get("name")
    return title, str(unique_id) if unique_id is not None else None, None


class NukiNGConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):

    VERSION = 1
    _discovered = ""

    def _hass_url(self) -> str:
        try:
            url = get_url(self.hass, allow_external=False, allow_cloud=False, allow_ip=True)
        except NoURLAvailableError:
            return ""
        return url if url.lower().startswith("http://") else ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._setup_form("user", {
                "address": await NukiInterface(self.hass).discover_bridge(),
                "hass_url": self._hass_url(),
            })
        return await self._async_setup("user", user_input)

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A Nuki bridge (host name nuki_bridge_<hardware id in hex>) showed up on the network."""
        try:
            hardware_id = int(discovery_info.hostname.lower().removeprefix("nuki_bridge_"), 16)
        except ValueError:
            return self.async_abort(reason="not_nuki_bridge")
        await self.async_set_unique_id(str(hardware_id))
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id == self.unique_id:
                address = _moved_address(entry.data.get("address", ""), discovery_info.ip)
                self._abort_if_unique_id_configured(updates={"address": address} if address else None)
        self._abort_if_unique_id_configured()
        self._discovered = discovery_info.ip
        self.context["title_placeholders"] = {"name": f"Nuki Bridge {hardware_id:X}"}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._setup_form("discovery_confirm", {"address": self._discovered, "hass_url": self._hass_url()})
        return await self._async_setup("discovery_confirm", {"address": self._discovered, **user_input})

    async def _async_setup(self, step_id: str, user_input: dict[str, Any]) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        hass_url = (user_input.get("hass_url") or "").strip().rstrip("/")
        if not user_input.get("token") and not user_input.get("web_token"):
            errors["base"] = "no_token"
        elif user_input.get("token") and not user_input.get("address"):
            errors["base"] = "no_bridge_url"
        elif hass_url.lower().startswith("https://"):
            errors["base"] = "https_not_supported"
        else:
            title, unique_id, err = await _validate(self.hass, user_input)
            if err:
                errors["base"] = err
            else:
                if unique_id:
                    await self.async_set_unique_id(unique_id, raise_on_progress=False)
                    self._abort_if_unique_id_configured()
                data = {
                    "address": user_input.get("address", ""),
                    "token": user_input.get("token", ""),
                    "web_token": user_input.get("web_token", ""),
                    "name": user_input.get("name", ""),
                    CONF_WEBHOOK_ID: secrets.token_hex(32),
                }
                options = {
                    "hass_url": hass_url,
                    "update_seconds": int(user_input.get("update_seconds", 30)),
                    CONF_AUTH_MODE: AUTH_AUTO,
                    CONF_ACTION_RETRIES: DEFAULT_ACTION_RETRIES,
                }
                return self.async_create_entry(
                    title=user_input.get("name") or title or "Nuki", data=data, options=options
                )
        return self._setup_form(step_id, user_input, errors)

    def _setup_form(
        self, step_id: str, values: dict[str, Any], errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        fields: dict[Any, Any] = {} if step_id == "discovery_confirm" else {
            vol.Optional("address", default=values.get("address", "")): TEXT,
        }
        schema = vol.Schema({
            **fields,
            vol.Optional("token"): PASSWORD,
            vol.Optional("web_token"): PASSWORD,
            vol.Optional("hass_url", default=values.get("hass_url", "")): URL,
            vol.Optional("name", default=values.get("name", "")): TEXT,
            vol.Required("update_seconds", default=values.get("update_seconds", 30)): _seconds(10, 600),
        })
        placeholders = {"address": values.get("address", "")} if step_id == "discovery_confirm" else None
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
            errors=errors or {},
            description_placeholders=placeholders,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            config = {**entry.data, **entry.options}
            if user_input.get("token"):
                config["token"] = user_input["token"]
            if user_input.get("web_token"):
                config["web_token"] = user_input["web_token"]
            _, unique_id, err = await _validate(self.hass, config)
            if err:
                errors["base"] = err
            else:
                await self._abort_if_other_bridge(entry, unique_id)
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        "token": config.get("token", ""),
                        "web_token": config.get("web_token", ""),
                    },
                )
        schema = vol.Schema({
            vol.Optional("token"): PASSWORD,
            vol.Optional("web_token"): PASSWORD,
        })
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the bridge address and the tokens of an entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        address = entry.data.get("address", "")
        if user_input is not None:
            address = (user_input.get("address") or "").strip()
            config = {**entry.data, **entry.options, "address": address}
            for key in ("token", "web_token"):
                if user_input.get(key):
                    config[key] = user_input[key]
            if not config.get("token") and not config.get("web_token"):
                errors["base"] = "no_token"
            elif config.get("token") and not address:
                errors["base"] = "no_bridge_url"
            else:
                _, unique_id, err = await _validate(self.hass, config)
                if err:
                    errors["base"] = err
                else:
                    await self._abort_if_other_bridge(entry, unique_id)
                    return self.async_update_reload_and_abort(
                        entry,
                        unique_id=entry.unique_id or unique_id,
                        data_updates={
                            "address": address,
                            "token": config.get("token", ""),
                            "web_token": config.get("web_token", ""),
                        },
                    )
        schema = vol.Schema({
            vol.Optional("address", default=address): TEXT,
            vol.Optional("token"): PASSWORD,
            vol.Optional("web_token"): PASSWORD,
        })
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    async def _abort_if_other_bridge(self, entry: ConfigEntry, unique_id: str | None) -> None:
        """Abort when the token or address belongs to another bridge than the entry."""
        if not unique_id:
            return
        if entry.unique_id:
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_mismatch(reason="wrong_bridge")
        elif any(
            other.unique_id == unique_id
            for other in self._async_current_entries(include_ignore=False)
            if other.entry_id != entry.entry_id
        ):
            raise AbortFlow("already_configured")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowHandler:
        return OptionsFlowHandler()


# Reloads the entry when the options change (HA >= 2025.8, older versions use an update listener).
if TYPE_CHECKING:
    _OptionsFlow = config_entries.OptionsFlowWithReload
else:
    _OptionsFlow = getattr(config_entries, "OptionsFlowWithReload", config_entries.OptionsFlow)


class OptionsFlowHandler(_OptionsFlow):

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = {**self.config_entry.data, **self.config_entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            # An emptied optional field is not submitted at all: treat it as
            # "detect automatically" instead of keeping the old value.
            hass_url = (user_input.get("hass_url") or "").strip().rstrip("/")
            if hass_url.lower().startswith("https://"):
                errors["base"] = "https_not_supported"
            else:
                return self.async_create_entry(
                    data={
                        "hass_url": hass_url,
                        "update_seconds": int(user_input["update_seconds"]),
                        CONF_ACTION_RETRIES: int(user_input[CONF_ACTION_RETRIES]),
                        CONF_AUTH_MODE: user_input[CONF_AUTH_MODE],
                        CONF_FIRMWARE_CHECK: bool(user_input.get(CONF_FIRMWARE_CHECK, DEFAULT_FIRMWARE_CHECK)),
                        **_diagnostics(user_input.get("diagnostics") or {}, current),
                    }
                )
        schema = vol.Schema({
            vol.Optional(
                "hass_url",
                description={"suggested_value": current.get("hass_url", "")},
            ): URL,
            vol.Required("update_seconds", default=int(current.get("update_seconds", 30))): _seconds(10, 600),
            vol.Required(
                CONF_ACTION_RETRIES,
                default=int(current.get(CONF_ACTION_RETRIES, DEFAULT_ACTION_RETRIES)),
            ): NumberSelector(NumberSelectorConfig(min=0, max=5, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required(CONF_AUTH_MODE, default=current.get(CONF_AUTH_MODE, AUTH_AUTO)): SelectSelector(
                SelectSelectorConfig(
                    options=AUTH_MODES,
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_AUTH_MODE,
                )
            ),
            vol.Required(
                CONF_FIRMWARE_CHECK,
                default=bool(current.get(CONF_FIRMWARE_CHECK, DEFAULT_FIRMWARE_CHECK)),
            ): BooleanSelector(),
            vol.Required("diagnostics"): section(
                vol.Schema({  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
                    vol.Required(CONF_WATCH_LOG, default=bool(current.get(CONF_WATCH_LOG, DEFAULT_WATCH_LOG))): BooleanSelector(),
                    vol.Required(
                        CONF_PROBLEM_LOG_LEVEL,
                        default=current.get(CONF_PROBLEM_LOG_LEVEL, DEFAULT_PROBLEM_LOG_LEVEL),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=PROBLEM_LOG_LEVELS,
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_PROBLEM_LOG_LEVEL,
                        )
                    ),
                    vol.Required(CONF_LOGBOOK, default=bool(current.get(CONF_LOGBOOK, DEFAULT_LOGBOOK))): BooleanSelector(),
                    vol.Required(CONF_REPAIRS, default=bool(current.get(CONF_REPAIRS, DEFAULT_REPAIRS))): BooleanSelector(),
                }),
                {"collapsed": True},
            ),
        })
        return self.async_show_form(
            step_id="init",
            data_schema=schema,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
            errors=errors,
        )


def _diagnostics(values: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """The diagnostics section, stored flat next to the other options."""
    defaults = {
        CONF_WATCH_LOG: DEFAULT_WATCH_LOG,
        CONF_PROBLEM_LOG_LEVEL: DEFAULT_PROBLEM_LOG_LEVEL,
        CONF_LOGBOOK: DEFAULT_LOGBOOK,
        CONF_REPAIRS: DEFAULT_REPAIRS,
    }
    return {key: values.get(key, current.get(key, default)) for key, default in defaults.items()}
