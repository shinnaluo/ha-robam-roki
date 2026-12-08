"""Driver for ROBAM / ROKI Range Hoods (油烟机, dc: RYYJ)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory

from ..api import as_int
from ..const import known_levels_for_model
from .base import BinarySensorSpec, CommandSpec, RokiDeviceDriver, SensorSpec

FAULT_DESCRIPTIONS: dict[int, str] = {
    0: "正常",
}

#: Machine values of the work-status sensor.  They used to be the Chinese
#: labels themselves, which put display wording into the recorder and into
#: every user automation; the label now lives in the translations.
WORK_OFF = "off"
WORK_ON = "on"
WORK_DELAYED_OFF = "delayed_off"
WORK_STATUS_OPTIONS: tuple[str, ...] = (WORK_OFF, WORK_ON, WORK_DELAYED_OFF)


def _hood_work_status(props: dict[str, Any]) -> str:
    """Machine value for the hood's work state.

    The protocol only reports ``workStatus`` 0/1 (off/on); unlike the Huawei
    A3C5 profile (100=关机, 101=开机, 102=延时关机) there is no separate
    delay-off code -- the countdown lives in the same 131 frame as ``timing``.
    延时关机 is therefore derived: the hood is running and a countdown is
    armed.  A non-zero code other than 1 is treated as "running" because the
    motor state is all ``fan.is_on`` has ever needed from this byte.
    """
    status = as_int(props.get("workStatus", props.get("working_status")), 0)
    if status == 0:
        return WORK_OFF
    timing = as_int(props.get("timing"), 0)
    return WORK_DELAYED_OFF if timing > 0 else WORK_ON


class HoodDriver(RokiDeviceDriver):
    """Driver managing Range Hoods (RYYJ)."""

    category_code = "RYYJ"
    category_name = "Range Hood"

    def __init__(self, coordinator: Any, device: dict[str, Any]) -> None:
        super().__init__(coordinator, device)
        self.model_levels = known_levels_for_model(self.dt)

    def unsupported_capabilities(self) -> frozenset[str]:
        """The countdown exists only on the MQTT transport.

        The app calls ``set_air_fresh`` on IoT/REST hoods, which looks like a
        ventilation helper rather than a countdown; until that is verified on
        real hardware the coordinator refuses it, so a REST hood must not offer
        the entity at all (an always-raising slider is worse than no slider).
        The command stays in ``commands()`` for the MQTT case.
        """
        if self.coordinator.is_rest_device(self.device_id):
            return frozenset({"timing"})
        return frozenset()

    def _build_commands(self) -> dict[str, CommandSpec]:
        """Commands the hood accepts, keyed by capability.

        power/light write a status property, level invokes function 134 and
        timing invokes function 144 (level + minutes) -- exactly the write
        paths the coordinator already drives.  ``timing`` is gated per transport
        by ``unsupported_capabilities``.
        """
        return {
            "power": CommandSpec(
                kind="property",
                on={"working_status": 1},
                off={"working_status": 0},
            ),
            "level": CommandSpec(kind="invoke", function="134", param="level"),
            "light": CommandSpec(
                kind="property",
                on={"light_status": 1},
                off={"light_status": 0},
            ),
            "timing": CommandSpec(
                kind="invoke",
                function="144",
                param="minutes",
            ),
        }

    def _build_sensors(self) -> list[SensorSpec]:
        """Telemetry/diagnostic sensors for range hood."""
        return [
            SensorSpec(
                key="work_status",
                translation_key="work_status",
                device_class=SensorDeviceClass.ENUM,
                options=WORK_STATUS_OPTIONS,
                icon="mdi:state-machine",
                value_fn=_hood_work_status,
                attrs_fn=lambda props: {
                    "raw_status": as_int(
                        props.get("workStatus", props.get("working_status")), 0
                    ),
                    "countdown": as_int(props.get("timing"), 0),
                },
            ),
            SensorSpec(
                key="fault_code",
                translation_key="fault_code",
                icon="mdi:alert-circle-outline",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda props: (
                    int(props.get("faultCode", props.get("fault_code", 0)))
                    if ("faultCode" in props or "fault_code" in props)
                    else None
                ),
                attrs_fn=lambda props: {
                    "description": FAULT_DESCRIPTIONS.get(
                        int(props.get("faultCode", props.get("fault_code", 0))),
                        "未知故障码",
                    )
                }
                if ("faultCode" in props or "fault_code" in props)
                else {},
            )
        ]

    def _build_binary_sensors(self) -> list[BinarySensorSpec]:
        """Binary diagnostic sensors for range hood."""
        return [
            BinarySensorSpec(
                key="clean_required",
                translation_key="clean_required",
                device_class=BinarySensorDeviceClass.PROBLEM,
                entity_category=EntityCategory.DIAGNOSTIC,
                is_on_fn=lambda props: (
                    int(props.get("cleanRequired", props.get("clean_required", 0))) == 1
                    if ("cleanRequired" in props or "clean_required" in props)
                    else None
                ),
            )
        ]
