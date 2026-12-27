"""Module for La Marzocco coffee machine."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast, override

from bleak.exc import BleakError

from pylamarzocco import LaMarzoccoBluetoothClient, LaMarzoccoCloudClient
from pylamarzocco.const import (
    STEAM_LEVEL_MODELS,
    BluetoothBrewingState,
    BoilerStatus,
    BoilerType,
    DoseIndex,
    DoseMode,
    MachineMode,
    MachineState,
    ModelCode,
    PreExtractionMode,
    ScaleType,
    SmartStandByType,
    SteamTargetLevel,
    WeekDay,
    WidgetType,
)
from pylamarzocco.exceptions import BluetoothConnectionFailed, OperationNotAvailable
from pylamarzocco.models import (
    AutoFlush,
    BluetoothMachineTelemetry,
    BluetoothShotCounterUpdate,
    BrewByWeightDoses,
    CoffeeAndFlushCounter,
    CoffeeAndFlushTrend,
    CoffeeBoiler,
    GroupDosesSettings,
    HotWaterDose,
    LastCoffeeList,
    MachineGroupStatus,
    MachineStatus,
    NoWater,
    PourOverRecipe,
    PrebrewSettingTimes,
    RinseFlush,
    SecondsInOut,
    SteamBoilerLevel,
    SteamBoilerTemperature,
    SteamFlush,
    ThingDashboardWebsocketConfig,
    WakeUpScheduleSettings,
)

from ._thing import LaMarzoccoThing, cloud_only, models_supported

_LOGGER = logging.getLogger(__name__)


STEAM_LEVEL_MAPPING = {
    SteamTargetLevel.LEVEL_1: 126,
    SteamTargetLevel.LEVEL_2: 128,
    SteamTargetLevel.LEVEL_3: 131,
}

BLE_MACHINE_STATE = {
    MachineMode.BREWING_MODE: MachineState.POWERED_ON,
    MachineMode.ECO_MODE: MachineState.ECO_MODE,
    MachineMode.STANDBY: MachineState.STANDBY,
}

BLE_BOILER_STATUS = {
    MachineMode.BREWING_MODE: BoilerStatus.READY,
    MachineMode.ECO_MODE: BoilerStatus.ECO_MODE,
    MachineMode.STANDBY: BoilerStatus.STAND_BY,
}


def _steam_level_from_temperature(temperature: float) -> SteamTargetLevel:
    """Map the steam boiler target temperature to a steam level."""
    if 0 < temperature < 128:
        return SteamTargetLevel.LEVEL_1
    if 128 <= temperature <= 130:
        return SteamTargetLevel.LEVEL_2
    return SteamTargetLevel.LEVEL_3


# drop the Bluetooth brewing state if no notification arrived for this long
BLE_BREWING_STATE_TIMEOUT = 60  # seconds

DOSE_MODE_DOSES_ATTR = {
    DoseMode.PULSES_TYPE: "pulses_type",
    DoseMode.MANUAL_TYPE: "manual_type",
    DoseMode.MASS_TYPE: "mass_type",
    DoseMode.BREW_RATIO_TYPE: "brew_ratio_type",
    DoseMode.PROFILE_TYPE: "profile_type",
}


def _group_dose_list(group_doses: GroupDosesSettings, mode: DoseMode) -> list:
    """Return the configurable doses of a group for the given dose mode."""
    attr = DOSE_MODE_DOSES_ATTR.get(mode)
    return getattr(group_doses.doses, attr, []) if attr else []


class LaMarzoccoMachine(LaMarzoccoThing):
    """Class for La Marzocco coffee machine"""

    def __init__(
        self,
        serial_number: str,
        cloud_client: LaMarzoccoCloudClient | None = None,
        bluetooth_client: LaMarzoccoBluetoothClient | None = None,
    ) -> None:
        """Set up machine."""
        super().__init__(serial_number, cloud_client, bluetooth_client)
        self._ble_brewing_update: BluetoothShotCounterUpdate | None = None
        self._last_shot_time: float | None = None
        self._shot_counter_callback: (
            Callable[[BluetoothShotCounterUpdate | None], Any] | None
        ) = None
        self._telemetry_callback: Callable[[BluetoothMachineTelemetry], Any] | None = (
            None
        )
        self._bluetooth_telemetry = BluetoothMachineTelemetry()
        self._stopping_shot_counter = False
        # cloud values of the machine status widget, before BLE overrides
        self._cloud_machine_status: (
            tuple[MachineStatus, MachineState, datetime | None] | None
        ) = None
        self._ble_brewing_expiry: asyncio.TimerHandle | None = None

    @property
    def ble_brewing_update(self) -> BluetoothShotCounterUpdate | None:
        """Return the latest brewing update from the Bluetooth shot counter."""
        return self._ble_brewing_update

    @property
    def bluetooth_telemetry(self) -> BluetoothMachineTelemetry:
        """Return the latest live values sent with the Bluetooth shot counter.

        Reset when the shot counter stops or loses its connection.
        """
        return self._bluetooth_telemetry

    @property
    def last_shot_time(self) -> float | None:
        """Return the duration (s) of the last shot reported over Bluetooth."""
        return self._last_shot_time

    @property
    def bluetooth_shot_counter_active(self) -> bool:
        """Return whether the Bluetooth shot counter is subscribed."""
        return (
            self._bluetooth_client is not None
            and self._bluetooth_client.shot_counter_active
        )

    async def connect_bluetooth_shot_counter(
        self,
        update_callback: Callable[[BluetoothShotCounterUpdate | None], Any]
        | None = None,
        telemetry_callback: Callable[[BluetoothMachineTelemetry], Any] | None = None,
    ) -> bool:
        """Start the real-time Bluetooth shot counter.

        Keeps a persistent Bluetooth connection and overrides the machine status
        widget with the brewing state reported by the machine.

        Args:
            update_callback: Called with every brewing update, and with None when
                the Bluetooth state is no longer applied (connection lost or no
                update for BLE_BREWING_STATE_TIMEOUT seconds). Defaults to the
                dashboard websocket update callback, if set.
            telemetry_callback: Called with the values of every telemetry
                notification, like boiler temperatures or the machine mode. A
                machine mode is applied to the dashboard first. Without it,
                machine mode changes go to the dashboard websocket update
                callback, if set.

        Returns:
            False if the shot counter is not supported or available.
        """
        if self._bluetooth_client is None:
            return False
        self._shot_counter_callback = update_callback
        self._telemetry_callback = telemetry_callback
        return await self._bluetooth_client.start_shot_counter(
            self._on_shot_counter_update,
            connection_callback=self._on_shot_counter_connection,
            telemetry_callback=self._on_bluetooth_telemetry,
        )

    async def disconnect_bluetooth_shot_counter(self) -> None:
        """Stop the Bluetooth shot counter and restore the cloud machine status.

        The update callbacks are not called, refresh after awaiting this.
        """
        self._stopping_shot_counter = True
        try:
            if self._bluetooth_client is not None:
                await self._bluetooth_client.stop_shot_counter()
        finally:
            self._stopping_shot_counter = False
        self._shot_counter_callback = None
        self._telemetry_callback = None
        self._bluetooth_telemetry = BluetoothMachineTelemetry()
        self._clear_ble_brewing_state()

    def _on_shot_counter_update(self, update: BluetoothShotCounterUpdate) -> None:
        """Handle a brewing update from the Bluetooth shot counter."""
        self._ble_brewing_update = update
        if update.final_shot_time is not None:
            self._last_shot_time = update.final_shot_time
        self._apply_ble_brewing_state()
        # never let a stale Bluetooth state mask the cloud on a long-running host
        if self._ble_brewing_expiry is not None:
            self._ble_brewing_expiry.cancel()
        self._ble_brewing_expiry = asyncio.get_running_loop().call_later(
            BLE_BREWING_STATE_TIMEOUT, self._drop_ble_brewing_state
        )
        self._notify_shot_counter_listeners(update)

    def _on_shot_counter_connection(self, connected: bool) -> None:
        """Handle connection changes of the Bluetooth shot counter."""
        if connected or self._stopping_shot_counter:
            return
        self._bluetooth_telemetry = BluetoothMachineTelemetry()
        self._drop_ble_brewing_state()

    def _on_bluetooth_telemetry(self, telemetry: BluetoothMachineTelemetry) -> None:
        """Handle live machine values from the Bluetooth shot counter."""
        self._bluetooth_telemetry = self._bluetooth_telemetry.merge(telemetry)
        if (mode := telemetry.machine_mode) is not None:
            self._update_machine_mode_widgets(mode)
            if machine_status := self._widget(MachineStatus):
                machine_status.status = BLE_MACHINE_STATE[mode]
            self._dashboard_config_updated()
        if self._telemetry_callback is not None:
            self._telemetry_callback(telemetry)
        elif mode is not None:
            self._notify_dashboard_listeners()

    def _drop_ble_brewing_state(self) -> None:
        """Fall back to the cloud state and tell the listeners."""
        self._clear_ble_brewing_state()
        self._notify_shot_counter_listeners(None)

    def _notify_shot_counter_listeners(
        self, update: BluetoothShotCounterUpdate | None
    ) -> None:
        """Call the shot counter callback, or the dashboard callback as fallback."""
        if self._shot_counter_callback is not None:
            self._shot_counter_callback(update)
        else:
            self._notify_dashboard_listeners()

    def _notify_dashboard_listeners(self) -> None:
        """Pass the locally updated dashboard to the websocket update callback."""
        if self._update_callback is not None:
            self._update_callback(
                ThingDashboardWebsocketConfig(
                    widgets=self.dashboard.widgets,
                    config=self.dashboard.config,
                    connected=self.dashboard.connected,
                    connection_date=int(
                        self.dashboard.connection_date.timestamp() * 1000
                    ),
                    uuid="",
                    commands=[],
                )
            )

    def _clear_ble_brewing_state(self) -> None:
        """Drop the Bluetooth brewing state and restore the cloud values."""
        self._ble_brewing_update = None
        if self._ble_brewing_expiry is not None:
            self._ble_brewing_expiry.cancel()
            self._ble_brewing_expiry = None
        if self._cloud_machine_status is None:
            return
        widget, status, brewing_start_time = self._cloud_machine_status
        self._cloud_machine_status = None
        if self.dashboard.config.get(WidgetType.CM_MACHINE_STATUS) is widget:
            widget.status = status
            widget.brewing_start_time = brewing_start_time

    def _apply_ble_brewing_state(self) -> None:
        """Override the machine status widget with the Bluetooth brewing state."""
        update = self._ble_brewing_update
        if update is None or (widget := self._widget(MachineStatus)) is None:
            return

        # remember the cloud values of a freshly loaded widget
        if (
            self._cloud_machine_status is None
            or self._cloud_machine_status[0] is not widget
        ):
            self._cloud_machine_status = (
                widget,
                widget.status,
                widget.brewing_start_time,
            )
        _, cloud_status, cloud_brewing_start_time = self._cloud_machine_status

        if update.state == BluetoothBrewingState.BREWING:
            widget.status = MachineState.BREWING
            widget.brewing_start_time = update.brewing_start_time
        else:
            widget.status = (
                MachineState.POWERED_ON
                if cloud_status == MachineState.BREWING
                else cloud_status
            )
            widget.brewing_start_time = cloud_brewing_start_time

    @override
    def _dashboard_config_updated(self) -> None:
        if self._cloud_machine_status is not None:
            widget, _, brewing_start_time = self._cloud_machine_status
            if self.dashboard.config.get(WidgetType.CM_MACHINE_STATUS) is widget:
                # refreshed in place by Bluetooth, which doesn't report the start time
                self._cloud_machine_status = (widget, widget.status, brewing_start_time)
        self._apply_ble_brewing_state()

    async def get_model_info_from_bluetooth(self) -> None:
        """Fetch and update model information from Bluetooth.

        Retrieves machine capabilities via Bluetooth and updates the dashboard
        with model_name and model_code information.
        """
        if self._bluetooth_client is None:
            raise BluetoothConnectionFailed("Bluetooth client not initialized")

        try:
            capabilities = await self._bluetooth_client.get_machine_capabilities()
        except (BleakError, TimeoutError, BluetoothConnectionFailed) as exc:
            _LOGGER.error("Failed to get machine capabilities from Bluetooth: %r", exc)
            raise

        # Update dashboard with capabilities information
        self.dashboard.model_name = capabilities.family
        # Set model_code based on model_name (enum names match)
        try:
            self.dashboard.model_code = ModelCode[capabilities.family.name]
        except KeyError:
            _LOGGER.warning(
                "Could not map model_name %s to model_code", capabilities.family
            )

    async def get_dashboard_from_bluetooth(self) -> None:
        """Fill the dashboard with data from Bluetooth (excluding standby settings)."""
        if self._bluetooth_client is None:
            raise BluetoothConnectionFailed("Bluetooth client not initialized")

        try:
            machine_mode = await self._bluetooth_client.get_machine_mode()
            try:
                plumbed_in = await self._bluetooth_client.get_plumbed_in()
            except ValueError as exc:
                # older firmware might not know this setting
                _LOGGER.debug("Could not read plumb-in status: %s", exc)
                plumbed_in = False
            tank_status = await self._bluetooth_client.get_tank_status()
            boilers = await self._bluetooth_client.get_boilers()
        except (BleakError, TimeoutError, BluetoothConnectionFailed) as exc:
            _LOGGER.error("Failed to get dashboard from Bluetooth: %r", exc)
            raise

        water_ok = plumbed_in or tank_status

        def boiler_status(enabled: bool = True) -> BoilerStatus:
            if not water_ok:
                return BoilerStatus.NO_WATER
            if not enabled:
                return BoilerStatus.OFF
            return BLE_BOILER_STATUS[machine_mode]

        # Initialize or update machine status widget
        machine_status = cast(
            MachineStatus,
            self.dashboard.config.get(
                WidgetType.CM_MACHINE_STATUS,
                MachineStatus(
                    status=MachineState.STANDBY,
                    available_modes=[MachineMode.BREWING_MODE, MachineMode.STANDBY],
                    mode=machine_mode,
                    next_status=None,
                ),
            ),
        )
        machine_status.mode = machine_mode
        machine_status.status = BLE_MACHINE_STATE[machine_mode]
        self.dashboard.config[WidgetType.CM_MACHINE_STATUS] = machine_status

        for boiler in boilers:
            if boiler.id == BoilerType.COFFEE:
                # Initialize or update coffee boiler widget
                coffee_boiler = cast(
                    CoffeeBoiler,
                    self.dashboard.config.get(
                        WidgetType.CM_COFFEE_BOILER,
                        CoffeeBoiler(
                            status=BoilerStatus.STAND_BY,
                            enabled=boiler.is_enabled,
                            enabled_supported=False,
                            target_temperature=float(boiler.target),
                            target_temperature_min=80,
                            target_temperature_max=110,
                            target_temperature_step=0.1,
                        ),
                    ),
                )
                coffee_boiler.status = boiler_status()
                coffee_boiler.enabled = boiler.is_enabled
                coffee_boiler.target_temperature = float(boiler.target)
                self.dashboard.config[WidgetType.CM_COFFEE_BOILER] = coffee_boiler
            elif boiler.id == BoilerType.STEAM:
                # Models that support steam level (Micra and Mini R)
                if self.dashboard.model_code in STEAM_LEVEL_MODELS:
                    # Initialize or update steam boiler level widget
                    steam_level = cast(
                        SteamBoilerLevel,
                        self.dashboard.config.get(
                            WidgetType.CM_STEAM_BOILER_LEVEL,
                            SteamBoilerLevel(
                                status=BoilerStatus.STAND_BY,
                                enabled=boiler.is_enabled,
                                enabled_supported=True,
                                target_level=SteamTargetLevel.LEVEL_1,
                                target_level_supported=True,
                            ),
                        ),
                    )
                    steam_level.status = boiler_status(boiler.is_enabled)
                    steam_level.enabled = boiler.is_enabled
                    steam_level.target_level = _steam_level_from_temperature(
                        boiler.target
                    )
                    self.dashboard.config[WidgetType.CM_STEAM_BOILER_LEVEL] = (
                        steam_level
                    )
                    # Remove temperature widget if it exists (not applicable for this model)
                    self.dashboard.config.pop(
                        WidgetType.CM_STEAM_BOILER_TEMPERATURE, None
                    )
                else:
                    # Other models (GS3, original Mini) use steam temperature widget
                    is_mini = self.dashboard.model_code == ModelCode.LINEA_MINI
                    steam_temp = cast(
                        SteamBoilerTemperature,
                        self.dashboard.config.get(
                            WidgetType.CM_STEAM_BOILER_TEMPERATURE,
                            SteamBoilerTemperature(
                                status=BoilerStatus.STAND_BY,
                                enabled=boiler.is_enabled,
                                enabled_supported=False,
                                target_temperature=float(boiler.target),
                                target_temperature_min=95 if is_mini else 20,
                                target_temperature_max=140 if is_mini else 134,
                                target_temperature_step=0.1,
                                target_temperature_supported=not is_mini,
                            ),
                        ),
                    )
                    steam_temp.status = boiler_status(boiler.is_enabled)
                    steam_temp.enabled = boiler.is_enabled
                    steam_temp.target_temperature = float(boiler.target)
                    self.dashboard.config[WidgetType.CM_STEAM_BOILER_TEMPERATURE] = (
                        steam_temp
                    )
                    # Remove level widget if it exists (not applicable for this model)
                    self.dashboard.config.pop(WidgetType.CM_STEAM_BOILER_LEVEL, None)

        # Initialize or update no water widget
        no_water = cast(
            NoWater,
            self.dashboard.config.get(
                WidgetType.CM_NO_WATER,
                NoWater(allarm=not water_ok),
            ),
        )
        no_water.allarm = not water_ok
        self.dashboard.config[WidgetType.CM_NO_WATER] = no_water

        self._dashboard_config_updated()

    def _update_machine_mode_widgets(self, mode: MachineMode) -> None:
        """Update the machine and group status widgets with the given mode."""
        if machine_status := self._widget(MachineStatus):
            machine_status.mode = mode
        if group_status := self._widget(MachineGroupStatus):
            group_status.mode = mode

    async def set_power(self, enabled: bool) -> bool:
        """Set the power of the machine.

        Args:
            power (bool): True to turn on, False to turn off.
        """
        result = await self.__bluetooth_command_with_cloud_fallback(
            "set_power", enabled=enabled
        )

        # Update dashboard if command succeeded
        if result:
            mode = MachineMode.BREWING_MODE if enabled else MachineMode.STANDBY
            self._update_machine_mode_widgets(mode)

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_mode(self, mode: MachineMode) -> bool:
        """Set the operating mode of the machine."""
        assert self._cloud_client
        result = await self._cloud_client.set_mode(self.serial_number, mode)

        if result:
            self._update_machine_mode_widgets(mode)

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_auto_flush(self, enabled: bool) -> bool:
        """Enable or disable automatic group flushing."""
        assert self._cloud_client
        result = await self._cloud_client.set_auto_flush(self.serial_number, enabled)

        if result and (auto_flush := self._widget(AutoFlush)):
            auto_flush.enabled = enabled

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_steam_flush(self, enabled: bool) -> bool:
        """Enable or disable automatic steam flushing."""
        assert self._cloud_client
        result = await self._cloud_client.set_steam_flush(self.serial_number, enabled)

        if result and (steam_flush := self._widget(SteamFlush)):
            steam_flush.enabled = enabled

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_rinse_flush(self, enabled: bool) -> bool:
        """Enable or disable automatic rinse flushing."""
        assert self._cloud_client
        result = await self._cloud_client.set_rinse_flush(self.serial_number, enabled)

        if result and (rinse_flush := self._widget(RinseFlush)):
            rinse_flush.enabled = enabled

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_hot_water_dose_enabled(self, enabled: bool) -> bool:
        """Enable or disable the hot water dose."""
        assert self._cloud_client
        result = await self._cloud_client.set_hot_water_dose_enabled(
            self.serial_number, enabled
        )

        if result and (hot_water_dose := self._widget(HotWaterDose)):
            hot_water_dose.enabled = enabled

        return result

    @cloud_only
    async def set_cup_warmer(self, enabled: bool) -> bool:
        """Enable or disable the cup warmer."""
        assert self._cloud_client
        return await self._cloud_client.set_cup_warmer(self.serial_number, enabled)

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_group_mode(self, mode: MachineMode, group_index: int = 1) -> bool:
        """Set the operating mode of a single group."""
        assert self._cloud_client
        result = await self._cloud_client.set_group_mode(
            self.serial_number, mode, group_index
        )

        if result and (group_status := self._widget(MachineGroupStatus)):
            group_status.mode = mode

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_coffee_boiler(self, enabled: bool, boiler_index: int = 1) -> bool:
        """Enable or disable the coffee boiler."""
        assert self._cloud_client
        result = await self._cloud_client.set_coffee_boiler(
            self.serial_number, enabled, boiler_index
        )

        if result and (coffee_boiler := self._widget(CoffeeBoiler)):
            coffee_boiler.enabled = enabled

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_rinse_flush_time(self, seconds: float) -> bool:
        """Set the duration of the automatic rinse flush."""
        assert self._cloud_client
        result = await self._cloud_client.set_rinse_flush_time(
            self.serial_number, seconds
        )

        if result and (rinse_flush := self._widget(RinseFlush)):
            rinse_flush.time_seconds = seconds

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X, ModelCode.GS3_AV))
    async def set_hot_water_dose(self, dose: float, dose_index: DoseIndex) -> bool:
        """Set a hot water dose value."""
        assert self._cloud_client
        result = await self._cloud_client.set_hot_water_dose(
            self.serial_number, dose, dose_index
        )

        if result and (hot_water_dose := self._widget(HotWaterDose)):
            for dose_setting in hot_water_dose.doses:
                if dose_setting.dose_index == dose_index:
                    dose_setting.dose = dose

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X, ModelCode.GS3_AV))
    async def set_group_dose_mode(self, mode: DoseMode, group_index: int = 1) -> bool:
        """Set the dose mode of a group."""
        group_doses = self._widget(GroupDosesSettings)
        if (
            group_doses is not None
            and group_doses.available_modes
            and mode not in group_doses.available_modes
        ):
            available = [m.value for m in group_doses.available_modes]
            raise OperationNotAvailable(
                f"Dose mode {mode.value} is not available; available modes: {available}"
            )

        assert self._cloud_client
        result = await self._cloud_client.set_group_dose_mode(
            self.serial_number, mode, group_index
        )

        if result and (group_doses := self._widget(GroupDosesSettings)):
            group_doses.mode = mode

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X, ModelCode.GS3_AV))
    async def set_group_dose(
        self,
        mode: DoseMode,
        dose_index: DoseIndex,
        dose: float,
        group_index: int = 1,
    ) -> bool:
        """Set a group dose value for a given mode and dose index."""
        group_doses = self._widget(GroupDosesSettings)
        if group_doses is not None:
            dose_list = _group_dose_list(group_doses, mode)
            if not dose_list:
                raise OperationNotAvailable(
                    f"Dose mode {mode.value} has no configurable doses in the "
                    f"current state (active mode {group_doses.mode.value})"
                )
            indices = [d.dose_index for d in dose_list]
            if dose_index not in indices:
                raise OperationNotAvailable(
                    f"Dose index {dose_index.value} is not available for mode "
                    f"{mode.value}; available: {[i.value for i in indices]}"
                )

        assert self._cloud_client
        result = await self._cloud_client.set_group_dose(
            self.serial_number, mode, dose_index, dose, group_index
        )

        if result and group_doses is not None:
            for dose_setting in _group_dose_list(group_doses, mode):
                if dose_setting.dose_index == dose_index:
                    dose_setting.dose = dose

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_brewing_pressure(self, pressure: float, group_index: int = 1) -> bool:
        """Set the brewing pressure of a group."""
        group_doses = self._widget(GroupDosesSettings)
        if group_doses is not None and not group_doses.brewing_pressure_supported:
            raise OperationNotAvailable(
                "Brewing pressure is not supported in the current dose mode "
                f"({group_doses.mode.value})"
            )

        assert self._cloud_client
        result = await self._cloud_client.set_brewing_pressure(
            self.serial_number, pressure, group_index
        )

        if result and (group_doses := self._widget(GroupDosesSettings)):
            if group_doses.brewing_pressure is not None:
                group_doses.brewing_pressure.pressure = pressure

        return result

    @cloud_only
    @models_supported((ModelCode.STRADA_X, ModelCode.GS3_AV))
    async def set_continuous_dose_enabled(
        self, enabled: bool, group_index: int = 1
    ) -> bool:
        """Enable or disable the continuous (rinse) dose of a group."""
        assert self._cloud_client
        return await self._cloud_client.set_continuous_dose_enabled(
            self.serial_number, enabled, group_index
        )

    @cloud_only
    @models_supported((ModelCode.STRADA_X, ModelCode.GS3_AV))
    async def set_continuous_dose(self, seconds: float, group_index: int = 1) -> bool:
        """Set the continuous (rinse) dose duration of a group."""
        assert self._cloud_client
        return await self._cloud_client.set_continuous_dose(
            self.serial_number, seconds, group_index
        )

    @cloud_only
    @models_supported((ModelCode.STRADA_X,))
    async def set_mirror_group1(self, enabled: bool, group_index: int = 2) -> bool:
        """Make a group mirror group 1's doses."""
        if group_index not in (2, 3):
            raise ValueError("group_index must be 2 or 3")

        assert self._cloud_client
        return await self._cloud_client.set_mirror_group1(
            self.serial_number, enabled, group_index
        )

    @cloud_only
    async def set_plumb_in(self, enabled: bool) -> bool:
        """Enable or disable plumb-in mode."""
        assert self._cloud_client
        return await self._cloud_client.set_plumb_in(self.serial_number, enabled)

    async def set_steam(self, enabled: bool) -> bool:
        """Set the steam of the machine.

        Args:
            enabled (bool): True to turn on, False to turn off.
        """
        result = await self.__bluetooth_command_with_cloud_fallback(
            command="set_steam",
            enabled=enabled,
        )

        # Update dashboard if command succeeded
        if result:
            if steam_level := self._widget(SteamBoilerLevel):
                steam_level.enabled = enabled
            if steam_temp := self._widget(SteamBoilerTemperature):
                steam_temp.enabled = enabled

        return result

    @models_supported(STEAM_LEVEL_MODELS)
    async def set_steam_level(self, level: SteamTargetLevel) -> bool:
        """Set the steam target level."""

        result = await self.__bluetooth_command_with_cloud_fallback(
            command="set_temp",
            bluetooth_kwargs={
                "boiler": BoilerType.STEAM,
                "temperature": STEAM_LEVEL_MAPPING[level],
            },
            cloud_command="set_steam_target_level",
            cloud_kwargs={"target_level": level},
        )

        # Update dashboard if command succeeded
        if result and (steam_level := self._widget(SteamBoilerLevel)):
            steam_level.target_level = level

        return result

    async def set_coffee_target_temperature(self, temperature: float) -> bool:
        """Set the coffee target temperature of the machine."""

        result = await self.__bluetooth_command_with_cloud_fallback(
            command="set_temp",
            bluetooth_kwargs={
                "boiler": BoilerType.COFFEE,
                "temperature": temperature,
            },
            cloud_command="set_coffee_target_temperature",
            cloud_kwargs={"target_temperature": temperature},
        )

        # Update dashboard if command succeeded
        if result and (coffee_boiler := self._widget(CoffeeBoiler)):
            coffee_boiler.target_temperature = float(temperature)

        return result

    @models_supported(
        (ModelCode.GS3, ModelCode.GS3_AV, ModelCode.GS3_MP, ModelCode.STRADA_X)
    )
    async def set_steam_target_temperature(self, temperature: float) -> bool:
        """Set the steam target temperature."""

        result = await self.__bluetooth_command_with_cloud_fallback(
            command="set_temp",
            bluetooth_kwargs={
                "boiler": BoilerType.STEAM,
                "temperature": temperature,
            },
            cloud_command="set_steam_target_temperature",
            cloud_kwargs={"target_temperature": temperature},
        )

        # Update dashboard if command succeeded
        if result and (steam_temp := self._widget(SteamBoilerTemperature)):
            steam_temp.target_temperature = temperature

        return result

    @cloud_only
    async def start_backflush(self) -> bool:
        """Trigger the backflush."""
        assert self._cloud_client
        return await self._cloud_client.start_backflush_cleaning(self.serial_number)

    @cloud_only
    async def set_pre_extraction_mode(self, mode: PreExtractionMode) -> bool:
        """Set the preextraction mode (prebrew/preinfusion)."""
        assert self._cloud_client
        return await self._cloud_client.change_pre_extraction_mode(
            self.serial_number, mode
        )

    @cloud_only
    async def set_pre_extraction_times(
        self, seconds_on: float, seconds_off: float
    ) -> bool:
        """Set the times for pre-extraction."""
        assert self._cloud_client
        return await self._cloud_client.change_pre_extraction_times(
            self.serial_number,
            PrebrewSettingTimes(
                times=SecondsInOut(seconds_in=seconds_on, seconds_out=seconds_off)
            ),
        )

    async def set_smart_standby(
        self, enabled: bool, minutes: int, mode: SmartStandByType
    ) -> bool:
        """Set the smart standby mode."""
        return await self.__bluetooth_command_with_cloud_fallback(
            command="set_smart_standby",
            bluetooth_kwargs={
                "enabled": enabled,
                "mode": mode,
                "minutes": minutes,
            },
            cloud_kwargs={
                "enabled": enabled,
                "minutes": minutes,
                "after": mode,
            },
        )

    @cloud_only
    async def set_auto_on_off(
        self,
        on_time_minutes: int,
        off_time_minutes: int,
        close_day: WeekDay | None = None,
    ) -> bool:
        """Set the auto on/off times (minutes after midnight).

        Args:
            close_day: Optional day on which the machine stays off.
        """
        assert self._cloud_client
        return await self._cloud_client.set_auto_on_off(
            self.serial_number, on_time_minutes, off_time_minutes, close_day
        )

    @cloud_only
    async def delete_wakeup_schedule(
        self,
        schedule_id: str,
    ) -> bool:
        """Delete an existing schedule."""
        assert self._cloud_client
        return await self._cloud_client.delete_wakeup_schedule(
            self.serial_number, schedule_id
        )

    @cloud_only
    async def set_wakeup_schedule(
        self,
        schedule: WakeUpScheduleSettings,
    ) -> bool:
        """Set an existing or a new schedule."""
        assert self._cloud_client
        return await self._cloud_client.set_wakeup_schedule(
            self.serial_number, schedule
        )

    @cloud_only
    @models_supported((ModelCode.LINEA_MINI, ModelCode.LINEA_MINI_R))
    async def set_brew_by_weight_dose_mode(self, mode: DoseMode) -> bool:
        """Set the brew by weight dose mode (Linea Mini models only).

        Args:
            mode: The dose mode (DoseMode.DOSE_1, DoseMode.DOSE_2, or DoseMode.CONTINUOUS)
        """
        assert self._cloud_client
        result = await self._cloud_client.change_brew_by_weight_dose_mode(
            self.serial_number, mode
        )

        # Update dashboard if command succeeded
        if result and (brew_by_weight := self._widget(BrewByWeightDoses)):
            brew_by_weight.mode = mode

        return result

    @cloud_only
    @models_supported((ModelCode.LINEA_MINI, ModelCode.LINEA_MINI_R))
    async def set_brew_by_weight_dose(self, dose: DoseMode, value: float) -> bool:
        """Set a brew by weight dose value (Linea Mini models only).

        Args:
            dose: Which dose to set (must be DoseMode.DOSE_1 or DoseMode.DOSE_2,
                  CONTINUOUS is not valid for setting dose values)
            value: The dose value in grams

        Returns:
            True if the command was successful, False otherwise.
            Returns False if dose is not DOSE_1 or DOSE_2 or if the brew by
            weight widget is not available in the dashboard.
        """
        assert self._cloud_client

        # Get current doses from dashboard
        if (brew_by_weight := self._widget(BrewByWeightDoses)) is None:
            return False

        doses = brew_by_weight.doses
        if dose == DoseMode.DOSE_1:
            target = doses.dose_1
        elif dose == DoseMode.DOSE_2:
            target = doses.dose_2
        else:
            return False

        # Set the dose values, keeping the other one unchanged
        result = await self._cloud_client.set_brew_by_weight_dose(
            self.serial_number,
            value if dose == DoseMode.DOSE_1 else doses.dose_1.dose,
            value if dose == DoseMode.DOSE_2 else doses.dose_2.dose,
        )

        # Update dashboard if command succeeded
        if result:
            target.dose = value

        return result

    @cloud_only
    async def set_pre_infusion_mode(
        self, mode: PreExtractionMode, group_index: int = 1
    ) -> bool:
        """Set the pre-infusion mode of a group (CMPreInfusion widget)."""
        assert self._cloud_client
        return await self._cloud_client.change_pre_infusion_mode(
            self.serial_number, mode, group_index
        )

    @cloud_only
    async def set_pre_infusion_times(
        self,
        seconds_in: float,
        seconds_out: float,
        dose_index: DoseIndex = DoseIndex.BY_GROUP,
        group_index: int = 1,
    ) -> bool:
        """Set the pre-infusion times of a group (CMPreInfusion widget)."""
        assert self._cloud_client
        return await self._cloud_client.change_pre_infusion_times(
            self.serial_number, seconds_in, seconds_out, dose_index, group_index
        )

    @cloud_only
    async def set_pre_infusion_enabled(self, enabled: bool) -> bool:
        """Enable or disable pre-infusion (CMPreInfusionEnable widget)."""
        assert self._cloud_client
        return await self._cloud_client.set_pre_infusion_enabled(
            self.serial_number, enabled
        )

    @cloud_only
    async def set_time_zone(self, zone: str) -> bool:
        """Set the time zone of the machine (e.g. "Europe/Rome")."""
        assert self._cloud_client
        return await self._cloud_client.set_time_zone(self.serial_number, zone)

    @cloud_only
    async def set_auto_steam_dose(
        self, dose: float, dose_index: DoseIndex, steam_index: int = 1
    ) -> bool:
        """Set an automatic steam dose."""
        assert self._cloud_client
        return await self._cloud_client.set_auto_steam_dose(
            self.serial_number, dose, dose_index, steam_index
        )

    @cloud_only
    async def set_baby_milk(self, enabled: bool, steam_index: int = 1) -> bool:
        """Enable or disable the baby milk function."""
        assert self._cloud_client
        return await self._cloud_client.set_baby_milk(
            self.serial_number, enabled, steam_index
        )

    @cloud_only
    async def set_baby_milk_target_temperature(
        self, temperature: float, steam_index: int = 1
    ) -> bool:
        """Set the target temperature of the baby milk function."""
        assert self._cloud_client
        return await self._cloud_client.set_baby_milk_target_temperature(
            self.serial_number, temperature, steam_index
        )

    @cloud_only
    async def calibrate_scale(
        self,
        scale_name: ScaleType = ScaleType.ACAIA_LUNAR,
        force: bool | None = None,
    ) -> bool:
        """Calibrate the scale paired with the machine."""
        assert self._cloud_client
        return await self._cloud_client.calibrate_scale(
            self.serial_number, scale_name, force
        )

    @cloud_only
    async def set_auto_on_off_enabled(self, enabled: bool) -> bool:
        """Enable or disable auto on/off."""
        assert self._cloud_client
        return await self._cloud_client.set_auto_on_off_enabled(
            self.serial_number, enabled
        )

    @cloud_only
    async def set_early_start(self, enabled: bool) -> bool:
        """Enable or disable early start (smart scheduling)."""
        assert self._cloud_client
        return await self._cloud_client.set_early_start(self.serial_number, enabled)

    @cloud_only
    async def set_eco_mode_timeout(self, minutes: int) -> bool:
        """Set the minutes of inactivity after which the machine enters eco mode."""
        assert self._cloud_client
        return await self._cloud_client.set_eco_mode_timeout(
            self.serial_number, minutes
        )

    @cloud_only
    async def set_eco_mode_offset(self, offset: float) -> bool:
        """Set the boiler temperature offset applied in eco mode."""
        assert self._cloud_client
        return await self._cloud_client.set_eco_mode_offset(self.serial_number, offset)

    @cloud_only
    async def set_weekly_schedule_enabled(self, enabled: bool) -> bool:
        """Enable or disable the weekly schedule."""
        assert self._cloud_client
        return await self._cloud_client.set_weekly_schedule_enabled(
            self.serial_number, enabled
        )

    @cloud_only
    async def set_weekly_schedule_day(
        self,
        day: WeekDay,
        enabled: bool,
        on_time_minutes: int,
        off_time_minutes: int,
    ) -> bool:
        """Set the weekly schedule of a single day (minutes after midnight)."""
        assert self._cloud_client
        return await self._cloud_client.set_weekly_schedule_day(
            self.serial_number, day, enabled, on_time_minutes, off_time_minutes
        )

    @cloud_only
    async def set_module_mode(self, mode: MachineMode) -> bool:
        """Set the mode of the Modbar pour-over module."""
        assert self._cloud_client
        return await self._cloud_client.set_module_mode(self.serial_number, mode)

    @cloud_only
    async def set_tap_mode(self, mode: MachineMode, tap_index: int = 1) -> bool:
        """Set the mode of a Modbar pour-over tap."""
        assert self._cloud_client
        return await self._cloud_client.set_tap_mode(
            self.serial_number, mode, tap_index
        )

    @cloud_only
    async def set_module_target_temperature(self, temperature: float) -> bool:
        """Set the target temperature of the Modbar pour-over module."""
        assert self._cloud_client
        return await self._cloud_client.set_module_target_temperature(
            self.serial_number, temperature
        )

    @cloud_only
    async def set_tap_target_temperature_offset(
        self, offset: float, tap_index: int = 1
    ) -> bool:
        """Set the target temperature offset of a Modbar pour-over tap."""
        assert self._cloud_client
        return await self._cloud_client.set_tap_target_temperature_offset(
            self.serial_number, offset, tap_index
        )

    @cloud_only
    async def change_pour_over_recipe(self, recipe: PourOverRecipe) -> bool:
        """Change a recipe of the Modbar pour-over machine."""
        assert self._cloud_client
        return await self._cloud_client.change_pour_over_recipe(
            self.serial_number, recipe
        )

    async def __bluetooth_command_with_cloud_fallback(
        self,
        command: str,
        cloud_command: str | None = None,
        bluetooth_kwargs: dict[str, Any] | None = None,
        cloud_kwargs: dict[str, Any] | None = None,
        **kwargs,
    ) -> bool:
        """Send a command to the machine via Bluetooth, falling back to cloud if necessary.

        Args:
            command: Command name for Bluetooth client
            cloud_command: Command name for cloud client (or None if the same as BT)
            bluetooth_kwargs: Arguments specific to Bluetooth command
            cloud_kwargs: Arguments specific to cloud command
            **common_kwargs: Arguments common to both commands
        """
        bluetooth_kwargs = bluetooth_kwargs or {}
        cloud_kwargs = cloud_kwargs or {}

        # Merge common kwargs with specific kwargs
        bt_kwargs = {**kwargs, **bluetooth_kwargs}
        cl_kwargs = {**kwargs, **cloud_kwargs}

        # Add serial number to cloud kwargs
        cl_kwargs["serial_number"] = self.serial_number

        cloud_command = command if cloud_command is None else cloud_command

        # First, try with bluetooth
        if self._bluetooth_client is not None:
            func = getattr(self._bluetooth_client, command)
            try:
                _LOGGER.debug(
                    "Sending command %s over bluetooth with params %s",
                    command,
                    bt_kwargs,
                )
                result = await func(**bt_kwargs)
                # Check if command succeeded
                if result.status.lower() == "success":
                    return True
                _LOGGER.debug(
                    "Machine rejected Bluetooth command %s: %s (%s)",
                    command,
                    result.message,
                    result.status,
                )
            except (BleakError, TimeoutError, BluetoothConnectionFailed) as exc:
                msg = "Could not send command to bluetooth device, even though initalized."

                if self._cloud_client is None:
                    _LOGGER.error(
                        "%s Cloud client not initialized, cannot fallback. Full error %s",
                        msg,
                        exc,
                    )
                    return False

                _LOGGER.warning("%s Falling back to cloud", msg)
                _LOGGER.debug("Full error: %s", exc)

        # no bluetooth or failed, try with cloud
        if self._cloud_client is not None:
            _LOGGER.debug(
                "Sending command %s over cloud with params %s",
                command,
                cl_kwargs,
            )
            func = getattr(self._cloud_client, cloud_command)
            if await func(**cl_kwargs):
                return True
        return False

    @cloud_only
    async def get_coffee_and_flush_trend(
        self, days: int, timezone: str
    ) -> CoffeeAndFlushTrend:
        """Get the last coffee and flush trend of a thing."""
        assert self._cloud_client
        coffee_and_flush_trend = (
            await self._cloud_client.get_thing_coffee_and_flush_trend(
                serial_number=self.serial_number,
                days=days,
                timezone=timezone,
            )
        )
        self.statistics.widgets[WidgetType.COFFEE_AND_FLUSH_TREND] = (
            coffee_and_flush_trend
        )
        return coffee_and_flush_trend

    @cloud_only
    async def get_last_coffee(self, days: int) -> LastCoffeeList:
        """Get the last coffee."""
        assert self._cloud_client
        last_coffee_list = await self._cloud_client.get_thing_last_coffee(
            serial_number=self.serial_number,
            days=days,
        )
        self.statistics.widgets[WidgetType.LAST_COFFEE] = last_coffee_list
        return last_coffee_list

    @cloud_only
    async def get_coffee_and_flush_counter(self) -> CoffeeAndFlushCounter:
        """Get the coffee and flush counter."""
        assert self._cloud_client
        coffee_and_flush_counter = (
            await self._cloud_client.get_thing_coffee_and_flush_counter(
                serial_number=self.serial_number,
            )
        )
        self.statistics.widgets[WidgetType.COFFEE_AND_FLUSH_COUNTER] = (
            coffee_and_flush_counter
        )
        return coffee_and_flush_counter
