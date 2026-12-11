"""Configure an RF device and replace its radio bindings."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import probatio
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FieldCondition, Required, UnknownFlow, section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import translation
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import CONF_IDENTITY, CONF_PROFILE, CONF_RX, CONF_TX, DOMAIN
from .contracts import (
    ContractError,
    CounterState,
    DefinitionRef,
    Fields,
    IdentificationOutcome,
    IdentificationSession,
    Instance,
    RadioDirection,
    RadioStatus,
    RadioTarget,
    RxSignal,
    TransportError,
    TransportFailureKind,
    TransportStatus,
)
from .integration import async_get_catalog, async_get_runtime
from .profile import Catalog, StructuredStrategy
from .transport import RadioCandidate, async_get_transport

_DIRECTIONS = {CONF_TX: RadioDirection.TX, CONF_RX: RadioDirection.RX}
_RF_CONNECTION = "rf_connection"
_IDENTIFICATION = "identification"
_SYNCHRONIZATION = "synchronization"
_NO_RECEIVER = "none"
_CAPTURE_TIMEOUT: float | None = None
_TEST_TIMEOUT = 15
_SETUP_METHOD = "setup_method"
_MANUAL = "manual"
_AUTOMATIC = "automatic"
_KEEP_RECEIVER = "keep_receiver"
_LOGGER = logging.getLogger(__name__)


def _selector(options: list[SelectOptionDict]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
    )


def _section(fields: dict[Any, Any]) -> section:
    return section(probatio.Schema(fields), {"collapsed": False})


@dataclass(slots=True)
class _Setup:
    profile: StructuredStrategy
    name: str
    links: dict[str, str | None]
    identity: Fields | None = None
    identity_suggestion: Fields | None = None
    automatic: bool = False
    keep_receiver: bool = True
    test_status: str = "not_tested"
    test_error: str | None = None
    counters: CounterState = field(default_factory=CounterState)

    def target(self, reference: str) -> RadioTarget:
        return RadioTarget(
            reference, self.profile.frequency_hz, self.profile.modulation
        )

    def set_identity(self, identity: Fields, *, automatic: bool) -> None:
        if self.identity != identity:
            self.invalidate_test()
        self.identity = self.identity_suggestion = identity
        self.automatic = automatic

    def invalidate_test(self) -> None:
        self.test_status = "not_tested"
        self.test_error = None


class RFHubConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create one config entry per device."""

    VERSION = 1

    def __init__(self) -> None:
        self._catalog: Catalog | None = None
        self._labels: dict[str, str] = {}
        self._removed = False
        self._setup: _Setup | None = None
        self._session: IdentificationSession | None = None
        self._task: asyncio.Task[str | None] | None = None
        self._user_draft: dict[str, Any] = {}
        self._manual_draft: dict[str, Any] = {}
        self._radio_draft: dict[str, Any] | None = None
        self._capture_error: str | None = None
        self._finish_error = "invalid_receiver"
        self._connection_origin = "review"

    @property
    def _device(self) -> _Setup:
        assert self._setup is not None
        return self._setup

    async def _async_load(self) -> Catalog:
        if self._catalog is None:
            catalog = await async_get_catalog(self.hass)
            labels = await translation.async_get_translations(
                self.hass, self.hass.config.language, "selector", [DOMAIN]
            )
            if self._removed:
                raise UnknownFlow(self.flow_id)
            self._catalog, self._labels = catalog, labels
        return self._catalog

    def _label(self, group: str, key: str, fallback: str = "") -> str:
        return self._labels.get(
            f"component.{DOMAIN}.selector.{group}.options.{key}", fallback
        )

    @callback
    def _radio_candidates(
        self, profile: StructuredStrategy
    ) -> dict[str, tuple[RadioCandidate, ...]]:
        transport = async_get_transport(self.hass)
        return {
            key: transport.async_discover(
                direction, profile.frequency_hz, profile.modulation
            )
            for key, direction in _DIRECTIONS.items()
            if key in profile.profile.capabilities
        }

    @callback
    def _radio_name(self, entity_id: str) -> str:
        entry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        if entry and entry.name:
            return entry.name
        if state:
            return state.name
        return (entry.original_name if entry else None) or entity_id

    @callback
    def _proxy_id(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if not entry or not entry.device_id:
            return None
        device = dr.async_get(self.hass).async_get(entry.device_id)
        return (device.via_device_id or device.id) if device else None

    @callback
    def _radio_options(
        self, radios: tuple[RadioCandidate, ...]
    ) -> list[SelectOptionDict]:
        registry = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        areas = ar.async_get(self.hass)
        names = {radio.entity_id: self._radio_name(radio.entity_id) for radio in radios}
        frequency = Counter(names.values())
        labels = {}
        for entity_id, name in names.items():
            if frequency[name] > 1:
                entry = registry.async_get(entity_id)
                device = (
                    devices.async_get(entry.device_id)
                    if entry and entry.device_id
                    else None
                )
                proxy_id = self._proxy_id(entity_id)
                proxy = devices.async_get(proxy_id) if proxy_id else None
                area_id = (entry.area_id if entry else None) or (
                    device.area_id if device else None
                )
                area = areas.async_get_area(area_id) if area_id else None
                context = dict.fromkeys(
                    item
                    for item in (
                        (proxy.name_by_user or proxy.name) if proxy else None,
                        area.name if area else None,
                    )
                    if item and item != name
                )
                if context:
                    name = f"{name} ({', '.join(context)})"
            labels[entity_id] = name
        frequency = Counter(labels.values())
        offline = self._label("radio_status", "offline", "Offline")
        return [
            SelectOptionDict(
                value=radio.entity_id,
                label=(
                    labels[radio.entity_id]
                    + (
                        f" ({radio.entity_id})"
                        if frequency[labels[radio.entity_id]] > 1
                        else ""
                    )
                    + (f" ({offline})" if not radio.available else "")
                ),
            )
            for radio in radios
        ]

    @callback
    def _radio_fields(
        self,
        candidates: Mapping[str, tuple[RadioCandidate, ...]],
        suggested: dict[str, Any],
        *,
        infer: bool,
    ) -> dict[Any, Any]:
        fields = {}
        registry = er.async_get(self.hass)
        if infer and CONF_TX in candidates and CONF_TX not in suggested:
            radios = candidates[CONF_TX]
            available = [radio for radio in radios if radio.available]
            if len(available) == 1 or len(radios) == 1:
                suggested[CONF_TX] = (available or list(radios))[0].entity_id

        if infer and CONF_RX in candidates and CONF_RX not in suggested:
            available = [radio for radio in candidates[CONF_RX] if radio.available]
            proxy = (
                self._proxy_id(suggested[CONF_TX]) if suggested.get(CONF_TX) else None
            )
            paired = [
                radio
                for radio in available
                if proxy and self._proxy_id(radio.entity_id) == proxy
            ]
            if len(paired) == 1 or len(available) == 1:
                suggested[CONF_RX] = (paired or available)[0].entity_id

        for key, radios in candidates.items():
            options = self._radio_options(radios)
            saved = suggested.get(key)
            if saved and saved != _NO_RECEIVER:
                current = er.async_resolve_entity_id(registry, saved) or saved
                suggested[key] = current
                if not any(option["value"] == current for option in options):
                    missing = self._label(
                        "radio_status", "missing", "Unavailable or incompatible"
                    )
                    options.append(
                        SelectOptionDict(
                            value=current,
                            label=f"{self._radio_name(current)} ({missing})",
                        )
                    )
            if key == CONF_RX and CONF_TX in candidates:
                options.insert(
                    0,
                    SelectOptionDict(
                        value=_NO_RECEIVER,
                        label=self._label("radio_status", "none", "No receiver"),
                    ),
                )
                fields[
                    probatio.Optional(key, default=suggested.get(key) or _NO_RECEIVER)
                ] = _selector(options)
            elif options:
                default = suggested.get(key)
                marker = (
                    probatio.Required(key, default=default)
                    if default
                    else probatio.Required(key)
                )
                fields[marker] = _selector(options)
        return fields

    @callback
    def _validate_radios(
        self,
        profile: StructuredStrategy,
        selections: Mapping[str, str | None],
        *,
        automatic: bool = False,
    ) -> tuple[dict[str, str | None], dict[str, str]]:
        errors = {}
        links: dict[str, str | None] = dict.fromkeys(_DIRECTIONS)
        transport = async_get_transport(self.hass)
        tx_required = CONF_TX in profile.profile.capabilities
        for key, direction in _DIRECTIONS.items():
            if key not in profile.profile.capabilities:
                continue
            reference = selections.get(key)
            radio = (
                transport.async_validate(
                    direction,
                    RadioTarget(reference, profile.frequency_hz, profile.modulation),
                )
                if reference and reference != _NO_RECEIVER
                else None
            )
            if key == CONF_RX:
                required = automatic or not tx_required
                if required and (radio is None or not radio.available):
                    errors[key] = "receiver_unavailable"
                elif reference and reference != _NO_RECEIVER and radio is None:
                    errors[key] = "invalid_receiver"
            elif radio is None:
                errors[key] = "invalid_transmitter" if reference else "no_transmitters"
            elif automatic and not radio.available:
                errors[key] = "transmitter_unavailable"
            if radio:
                links[key] = radio.reference
        return links, errors

    @callback
    def _can_identify(
        self, profile: StructuredStrategy, links: Mapping[str, str | None]
    ) -> bool:
        rx = links.get(CONF_RX)
        if not profile.identification or not rx:
            return False
        radio = async_get_transport(self.hass).async_validate(
            RadioDirection.RX, RadioTarget(rx, profile.frequency_hz, profile.modulation)
        )
        return bool(radio and radio.available)

    def _address_example(self, profile: StructuredStrategy) -> str:
        return next(
            (
                example
                for key in profile.profile.identity_fields
                if (example := profile.identity_example(key))
            ),
            "",
        )

    def _address_help(self, profile: StructuredStrategy) -> str:
        key = profile.profile.identity_fields[0]
        return self._label("identity_help", profile.identity_description_key(key))

    def _read_identity(
        self, profile: StructuredStrategy, values: dict[str, Any]
    ) -> tuple[Fields, dict[str, str]]:
        identity = {}
        errors = {}
        for key in profile.profile.identity_fields:
            try:
                identity[key] = profile.parse_identity(key, values.get(key, ""))
            except ContractError:
                errors[key] = (
                    "invalid_address"
                    if profile.identity_description_key(key) == "hexadecimal"
                    else "invalid_identity"
                )
            else:
                values[key] = profile.format_identity_field(key, identity[key])
        return identity, errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        catalog = await self._async_load()
        profiles = {
            ref.id: (ref, label) for ref, label in catalog.setup_profiles.items()
        }
        if not profiles:
            return self.async_abort(reason="invalid_profile")
        default = next(iter(profiles))
        suggested = dict(self._user_draft if user_input is None else user_input)
        profile_id = suggested.get(CONF_PROFILE, default)
        if profile_id not in profiles:
            return self.async_abort(reason="invalid_profile")
        ref, label = profiles[profile_id]
        profile = catalog.strategy(ref)
        if not isinstance(profile, StructuredStrategy):
            return self.async_abort(reason="invalid_profile")

        candidates = self._radio_candidates(profile)
        radios = dict(suggested.get(_RF_CONNECTION, {}))
        methods = dict(suggested.get(_IDENTIFICATION, {}))
        can_identify = profile.identification is not None and any(
            radio.available for radio in candidates.get(CONF_RX, ())
        )
        radio_fields = self._radio_fields(candidates, radios, infer=True)
        automatic_default = can_identify and self._can_identify(profile, radios)
        errors = {}
        if CONF_TX in candidates and not candidates[CONF_TX]:
            errors["base"] = "no_transmitters"
        if user_input is not None:
            automatic = methods.get(_SETUP_METHOD) == _AUTOMATIC
            links, radio_errors = self._validate_radios(
                profile, user_input.get(_RF_CONNECTION, {}), automatic=automatic
            )
            if radio_errors:
                errors.setdefault("base", next(iter(radio_errors.values())))
            name = suggested.get(CONF_NAME, "").strip()
            if not name:
                errors[CONF_NAME] = "invalid_name"
            identity = None
            if automatic:
                if not self._can_identify(profile, links):
                    errors.setdefault("base", "receiver_unavailable")
            else:
                identity, identity_errors = self._read_identity(profile, methods)
                if identity_errors:
                    errors.setdefault("base", next(iter(identity_errors.values())))
            if not errors:
                self._setup = _Setup(profile, name, links)
                if automatic:
                    return await self.async_step_prepare_identification()
                assert identity is not None
                self._device.set_identity(identity, automatic=False)
                return await self.async_step_review()

        identity_fields = {}
        if can_identify:
            default_method = _AUTOMATIC if automatic_default else _MANUAL
            identity_fields[
                probatio.Optional(
                    _SETUP_METHOD, default=methods.get(_SETUP_METHOD, default_method)
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[_AUTOMATIC, _MANUAL], translation_key=_SETUP_METHOD
                )
            )
        else:
            methods.pop(_SETUP_METHOD, None)
        for key in profile.profile.identity_fields:
            marker = (
                Required(
                    key, visible=FieldCondition(field=_SETUP_METHOD, value=_MANUAL)
                )
                if can_identify
                else probatio.Required(key)
            )
            identity_fields[marker] = str
        fields = {
            probatio.Required(CONF_PROFILE, default=default): _selector(
                [
                    SelectOptionDict(value=key, label=name)
                    for key, (_, name) in profiles.items()
                ]
            ),
            probatio.Required(CONF_NAME, default=label): str,
            probatio.Optional(_RF_CONNECTION): _section(radio_fields),
            probatio.Required(_IDENTIFICATION): _section(identity_fields),
        }
        self._user_draft = {
            **suggested,
            _RF_CONNECTION: radios,
            _IDENTIFICATION: methods,
        }
        return self._form(
            "user",
            fields,
            errors=errors,
            suggested=self._user_draft,
            placeholders={
                "automatic_status": self._label("radio_status", "no_automatic_receiver")
                if profile.identification and not can_identify
                else "",
                "address_example": self._address_example(profile),
                "address_help": self._address_help(profile),
            },
        )

    @callback
    def _form(
        self,
        step: str,
        fields: dict[Any, Any],
        *,
        errors: dict[str, str] | None = None,
        suggested: dict[str, Any] | None = None,
        placeholders: dict[str, str] | None = None,
        final: bool = False,
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), suggested
            ),
            errors=errors or {},
            description_placeholders=placeholders,
            last_step=final,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        catalog = await self._async_load()
        entry = self._get_reconfigure_entry()
        try:
            profile = catalog.strategy(DefinitionRef(**entry.data[CONF_PROFILE]))
        except (KeyError, TypeError, ValueError):
            return self.async_abort(reason="invalid_profile")
        if not isinstance(profile, StructuredStrategy):
            return self.async_abort(reason="invalid_profile")

        saved = {key: entry.data.get(key) for key in _DIRECTIONS}
        return await self._async_connection_form(
            "reconfigure", profile, saved, user_input, entry=entry
        )

    @callback
    def _button_label(self) -> str:
        strategy = self._device.profile.identification
        assert strategy is not None
        return self._label(
            "identification_button",
            strategy.button_translation_key,
            strategy.button_translation_key,
        )

    async def async_step_prepare_identification(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not self._can_identify(self._device.profile, self._device.links):
            self._capture_error = "receiver_unavailable"
            return await self.async_step_recovery()
        self._connection_origin = "prepare_identification"
        return self.async_show_menu(
            step_id="prepare_identification",
            menu_options=["capture_first", "manual_address", "change_connection_menu"],
            description_placeholders={"button": self._button_label()},
        )

    async def async_step_capture_first(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if self._task is None:
            strategy = self._device.profile.identification
            assert strategy is not None
            self._session = strategy.new_session()
        return self._async_capture_progress(confirming=False)

    async def async_step_capture_second_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._connection_origin = "capture_second_ready"
        return self.async_show_menu(
            step_id="capture_second_ready",
            menu_options=["capture_second", "manual_address", "change_connection_menu"],
            description_placeholders={"button": self._button_label()},
        )

    async def async_step_capture_second(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self._async_capture_progress(confirming=True)

    @callback
    def _async_capture_progress(
        self, *, confirming: bool
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        session = self._session
        assert session is not None
        step = "capture_second" if confirming else "capture_first"
        if self._task is None:
            self._task = self.hass.async_create_background_task(
                self._async_capture(setup, session, confirming=confirming),
                f"RF Hub {step}",
            )
        elif self._task.done():
            result = self._task.result()
            self._task = None
            if result is IdentificationOutcome.CONFIRMED:
                assert session.identity is not None
                setup.set_identity(session.identity, automatic=True)
                self._session = None
                next_step = "review"
            elif result:
                self._capture_error = result
                self._session = None
                next_step = "recovery"
            else:
                next_step = "capture_second_ready"
            return self.async_show_progress_done(next_step_id=next_step)
        return self.async_show_progress(
            step_id=step,
            progress_action=step,
            progress_task=self._task,
            description_placeholders={"button": self._button_label()},
        )

    async def _async_capture(
        self, setup: _Setup, session: IdentificationSession, *, confirming: bool
    ) -> str | None:
        if (rx := setup.links[CONF_RX]) is None:
            return "receiver_unavailable"
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        outcome = IdentificationOutcome.WAITING
        receiver_lost = False
        incompatible = False
        compatible = False
        capture_failed = False

        @callback
        def receive(signal: RxSignal) -> None:
            nonlocal outcome, incompatible, compatible, capture_failed
            if (
                receiver_lost
                or capture_failed
                or outcome is not IdentificationOutcome.WAITING
            ):
                return
            try:
                observation = session.observe(
                    signal, now=loop.time(), confirming=confirming
                )
            except Exception:
                _LOGGER.exception("Error processing RF Hub identification capture")
                capture_failed = True
            else:
                if observation is IdentificationOutcome.INCOMPATIBLE:
                    incompatible = True
                else:
                    compatible = True
                    outcome = observation
            changed.set()

        @callback
        def status_changed(status: TransportStatus) -> None:
            nonlocal receiver_lost
            if status.rx != RadioStatus.AVAILABLE:
                receiver_lost = True
                changed.set()

        try:
            binding = async_get_transport(self.hass).async_bind(
                rx=setup.target(rx), on_signal=receive, on_status=status_changed
            )
        except HomeAssistantError:
            return "capture_failed"
        try:
            status_changed(binding.status)
            strategy = setup.profile.identification
            assert strategy is not None
            timeout = (
                _CAPTURE_TIMEOUT
                if _CAPTURE_TIMEOUT is not None
                else strategy.capture_timeout_seconds
            )
            async with asyncio.timeout(timeout):
                while not receiver_lost:
                    if capture_failed:
                        return "capture_failed"
                    if outcome == IdentificationOutcome.CONFIRMED:
                        return outcome
                    if outcome == IdentificationOutcome.MISMATCH:
                        return "identity_mismatch"
                    deadline = None if confirming else session.quiet_until
                    if deadline is not None and loop.time() >= deadline:
                        return None
                    changed.clear()
                    try:
                        async with asyncio.timeout_at(deadline):
                            await changed.wait()
                    except TimeoutError:
                        # Re-read the deadline in case another repeat extended it.
                        continue
            return "receiver_unavailable"
        except TimeoutError:
            if compatible or (not confirming and session.identity is not None):
                return "capture_no_press"
            if incompatible:
                return "capture_incompatible"
            return "capture_timeout"
        finally:
            binding.async_close()

    @callback
    def _identification_options(self) -> list[str]:
        options = []
        if self._can_identify(self._device.profile, self._device.links):
            options.append("prepare_identification")
        return [*options, "change_connection_menu", "manual_address"]

    async def async_step_recovery(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._connection_origin = "recovery"
        options = self._identification_options()
        if self._device.identity is not None:
            options.append("review")
        return self.async_show_menu(
            step_id="recovery",
            menu_options=options,
            description_placeholders={
                "reason": self._label(
                    "flow_reason", self._capture_error or "capture_failed"
                )
            },
        )

    async def async_step_manual_address(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        profile = setup.profile
        if user_input is not None and user_input.get("back"):
            self._manual_draft.clear()
            return await self.async_step_change_identification()
        if user_input is not None:
            suggested = dict(user_input)
            identity, errors = self._read_identity(profile, suggested)
            if not errors:
                self._manual_draft.clear()
                setup.set_identity(identity, automatic=False)
                return await self.async_step_review()
            self._manual_draft = suggested
        else:
            errors = {}
            suggested = {
                key: profile.format_identity_field(key, value)
                for key, value in (setup.identity_suggestion or {}).items()
            } | self._manual_draft
        fields = {probatio.Optional("back", default=False): bool}
        for key in profile.profile.identity_fields:
            fields[Required(key, visible=FieldCondition(field="back", value=False))] = (
                str
            )
        return self._form(
            "manual_address",
            fields,
            suggested=suggested,
            errors=errors,
            placeholders={
                "address_example": self._address_example(profile),
                "address_help": self._address_help(profile),
            },
        )

    @callback
    def _identity_display(self) -> str:
        setup = self._device
        assert setup.identity is not None
        fields = setup.profile.profile.identity_fields
        values = [
            setup.profile.format_identity_field(key, setup.identity[key])
            for key in fields
        ]
        if len(fields) == 1:
            return values[0]
        return ", ".join(
            f"{key}={value}" for key, value in zip(fields, values, strict=True)
        )

    @callback
    def _test_status_label(self) -> str:
        return self._label("test_status", self._device.test_status)

    @callback
    def _unique_id(self, setup: _Setup) -> str:
        assert setup.identity is not None
        unique_id = f"{setup.profile.profile.ref.id}:{setup.profile.identity_key(setup.identity)}"
        return unique_id

    async def async_step_review(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        if setup.identity is None:
            return await self.async_step_change_identification()
        unique_id = self._unique_id(setup)
        if self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id):
            return self.async_abort(reason="already_configured")
        self._connection_origin = "review"
        can_test = (
            setup.profile.test_action is not None and setup.links[CONF_TX] is not None
        )
        finish_step = (
            "finish_review"
            if not can_test or setup.test_status == "confirmed_by_user"
            else "finish"
        )
        options = [finish_step, "change_identification"]
        if can_test:
            options.insert(0, "prepare_test")
        return self.async_show_menu(
            step_id="review" if setup.automatic else "review_manual",
            menu_options=options,
            description_placeholders={
                "name": setup.name,
                "address": self._identity_display(),
                "test_status": self._test_status_label(),
                "test_availability": ""
                if can_test
                else self._label("flow_reason", "test_unavailable"),
            },
        )

    async def async_step_review_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self.async_step_review()

    async def async_step_finish_review(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self.async_step_finish()

    async def async_step_change_identification(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        self._connection_origin = "change_identification"
        options = self._identification_options()
        if setup.identity is not None:
            options.append("review")
        return self.async_show_menu(
            step_id="change_identification",
            menu_options=options,
        )

    async def async_step_change_connection_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._radio_draft = None
        return self.async_show_menu(
            step_id="change_connection_menu",
            menu_options=["change_connection", "back_to_connection_origin"],
        )

    async def async_step_back_to_connection_origin(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await {
            "prepare_identification": self.async_step_prepare_identification,
            "capture_second_ready": self.async_step_capture_second_ready,
            "recovery": self.async_step_recovery,
            "test_recovery": self.async_step_test_recovery,
            "change_identification": self.async_step_change_identification,
            "finish_recovery": self.async_step_finish_recovery,
            "review": self.async_step_review,
        }[self._connection_origin]()

    async def async_step_change_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        return await self._async_connection_form(
            "change_connection", setup.profile, setup.links, user_input
        )

    async def _async_connection_form(
        self,
        step: str,
        profile: StructuredStrategy,
        saved: Mapping[str, str | None],
        user_input: dict[str, Any] | None,
        *,
        entry: config_entries.ConfigEntry | None = None,
    ) -> config_entries.ConfigFlowResult:
        candidates = self._radio_candidates(profile)
        if user_input is not None:
            selected = dict(user_input.get(_RF_CONNECTION, {}))
        elif self._radio_draft is not None:
            selected = self._radio_draft.copy()
        else:
            selected = {
                key: value or _NO_RECEIVER
                for key, value in saved.items()
                if key in candidates
                and (value or (key == CONF_RX and CONF_TX in candidates))
            }
        errors = (
            {"base": "no_transmitters"}
            if CONF_TX in candidates and not candidates[CONF_TX]
            else {}
        )
        if user_input is not None:
            if user_input.get("back") and entry is None:
                return await self.async_step_back_to_connection_origin()
            links, radio_errors = self._validate_radios(profile, selected)
            if radio_errors:
                errors.setdefault("base", next(iter(radio_errors.values())))
            if not errors:
                if entry is not None:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates=links,
                        reload_even_if_entry_is_unchanged=False,
                    )
                setup = self._device
                if links == setup.links:
                    return await self.async_step_back_to_connection_origin()
                receiver_changed = links[CONF_RX] != setup.links[CONF_RX]
                setup.invalidate_test()
                if receiver_changed:
                    self._session = None
                setup.links = links
                if receiver_changed and setup.automatic:
                    setup.identity = None
                    setup.automatic = False
                    return await self.async_step_change_identification()
                if (
                    self._connection_origin == "capture_second_ready"
                    and not receiver_changed
                ):
                    return await self.async_step_capture_second_ready()
                if setup.identity is not None:
                    return await self.async_step_review()
                if self._can_identify(profile, links):
                    return await self.async_step_prepare_identification()
                return await self.async_step_change_identification()

        radio_fields = self._radio_fields(candidates, selected, infer=False)
        self._radio_draft = selected
        fields: dict[Any, Any] = {
            probatio.Optional(_RF_CONNECTION): _section(radio_fields)
        }
        if entry is None:
            fields[probatio.Optional("back", default=False)] = bool
        return self._form(
            step,
            fields,
            suggested={_RF_CONNECTION: selected},
            errors=errors,
            final=entry is not None,
        )

    async def async_step_prepare_test(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        action = setup.profile.test_action
        if action is None or setup.links[CONF_TX] is None:
            return await self.async_step_review()
        instruction = self._label(
            "transmission_instruction",
            action.id,
            self._label("transmission_instruction", "generic"),
        )
        return self.async_show_menu(
            step_id="prepare_test",
            menu_options=["test_transmission", "review"],
            description_placeholders={"test_instruction": instruction},
        )

    async def async_step_test_transmission(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        if self._task is None:
            if setup.profile.test_action is None or setup.links[CONF_TX] is None:
                return await self.async_step_review()
            assert setup.identity is not None
            unique_id = self._unique_id(setup)
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()
            instance = Instance(
                unique_id,
                setup.profile.profile.ref,
                setup.identity,
                setup.links[CONF_TX],
            )
            self._task = self.hass.async_create_background_task(
                self._async_test(setup, instance), "RF Hub test transmission"
            )
        elif self._task.done():
            setup.test_error = self._task.result()
            setup.test_status = "failed" if setup.test_error else "sent_unconfirmed"
            self._task = None
            await self.async_set_unique_id(None)
            return self.async_show_progress_done(
                next_step_id="test_recovery" if setup.test_error else "test_result"
            )
        return self.async_show_progress(
            step_id="test_transmission",
            progress_action="test_transmission",
            progress_task=self._task,
        )

    async def async_step_test_result(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        action = self._device.profile.test_action
        assert action is not None
        result = self._label(
            "transmission_result",
            action.id,
            self._label("transmission_result", "generic"),
        )
        return self.async_show_menu(
            step_id="test_result",
            menu_options=["confirm_test", "decline_test", "prepare_test", "review"],
            description_placeholders={"expected_result": result},
        )

    async def async_step_confirm_test(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._device.test_status = "confirmed_by_user"
        return await self.async_step_finish()

    async def async_step_decline_test(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._device.test_status = "failed"
        self._device.test_error = "test_no_response"
        return await self.async_step_test_recovery()

    async def async_step_test_recovery(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._connection_origin = "test_recovery"
        return self.async_show_menu(
            step_id="test_recovery",
            menu_options=["prepare_test", *self._identification_options(), "review"],
            description_placeholders={
                "reason": self._label(
                    "flow_reason", self._device.test_error or "test_failed"
                )
            },
        )

    @callback
    def _summary(self) -> dict[str, str]:
        setup = self._device
        assert self._catalog is not None
        registry = er.async_get(self.hass)

        def selected(key: str) -> str:
            reference = setup.links[key]
            if reference is None or (
                key == CONF_RX
                and setup.profile.supports_sync
                and not setup.keep_receiver
            ):
                return self._label("radio_status", "none_selected", "None")
            return self._radio_name(
                er.async_resolve_entity_id(registry, reference) or reference
            )

        return {
            "name": setup.name,
            "profile": self._catalog.setup_profiles[setup.profile.profile.ref],
            "address": self._identity_display(),
            "tx": selected(CONF_TX),
            "rx": selected(CONF_RX),
            "test_status": self._test_status_label(),
        }

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        if setup.profile.supports_sync and setup.links[CONF_RX] is not None:
            if user_input is not None:
                setup.keep_receiver = user_input.get(_SYNCHRONIZATION, {}).get(
                    _KEEP_RECEIVER, setup.keep_receiver
                )
                if user_input.get("back"):
                    return await self.async_step_review()
                return await self.async_step_create_device()
            return self._form(
                "finish",
                {
                    probatio.Optional(_SYNCHRONIZATION): _section(
                        {
                            probatio.Optional(
                                _KEEP_RECEIVER, default=setup.keep_receiver
                            ): bool
                        }
                    ),
                    probatio.Optional("back", default=False): bool,
                },
                placeholders=self._summary(),
                final=True,
            )
        return await self.async_step_finish_without_sync()

    async def async_step_finish_without_sync(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="finish_without_sync",
            menu_options=["create_device", "review"],
            description_placeholders=self._summary(),
        )

    async def async_step_finish_recovery(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        self._connection_origin = "finish_recovery"
        return self.async_show_menu(
            step_id="finish_recovery",
            menu_options=["finish", "change_connection_menu", "review"],
            description_placeholders={
                "reason": self._label("flow_reason", self._finish_error)
            },
        )

    async def async_step_create_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        setup = self._device
        assert setup.identity is not None
        unique_id = self._unique_id(setup)
        if self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id):
            return self.async_abort(reason="already_configured")
        selections = dict(setup.links)
        if setup.profile.supports_sync and not setup.keep_receiver:
            selections[CONF_RX] = None
        links, errors = self._validate_radios(setup.profile, selections)
        if errors:
            self._finish_error = next(iter(errors.values()))
            return await self.async_step_finish_recovery()
        profile_ref = setup.profile.profile.ref
        setup.profile.validate_instance(
            Instance(
                unique_id, profile_ref, setup.identity, links[CONF_TX], links[CONF_RX]
            )
        )
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=setup.name,
            data={
                CONF_PROFILE: {"id": profile_ref.id, "revision": profile_ref.revision},
                CONF_IDENTITY: dict(setup.identity),
                **links,
            },
        )

    async def _async_test(self, setup: _Setup, instance: Instance) -> str | None:
        try:
            async with asyncio.timeout(_TEST_TIMEOUT):
                runtime = await async_get_runtime(self.hass)
                action = setup.profile.test_action
                assert action is not None
                await runtime.async_send_test(instance, action, counters=setup.counters)
        except TransportError as error:
            return {
                TransportFailureKind.UNAVAILABLE: "transmitter_unavailable",
                TransportFailureKind.FAILED: "test_failed",
                TransportFailureKind.UNCERTAIN: "test_uncertain",
            }[error.kind]
        except TimeoutError:
            return "test_uncertain"
        except HomeAssistantError:
            return "test_failed"
        return None

    @callback
    def async_remove(self) -> None:
        """Cancel work owned by this flow, including its temporary binding."""
        self._removed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
