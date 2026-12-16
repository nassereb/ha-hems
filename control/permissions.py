"""Describe which battery controls the installation has approved.

Combines owner approvals, commissioning checks and unit/site power ceilings.
The manager and safety gate use these permissions before allowing native writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..models.battery import EMERGENCY_SOC, FLEET_LIMIT_W, UNIT_LIMIT_W

NATIVE_PERMITS = "native_permits"
SOLAR_LIMIT_W = 2500
SITE_SOLAR_LIMIT_W = 3 * SOLAR_LIMIT_W
OWNER_CAPACITY_FLOOR_PCT = EMERGENCY_SOC


class Control(StrEnum):
    """An independently authorized action, such as discharge or peak support."""

    DISCHARGE = "discharge"
    CHARGE = "charge"
    MODE = "mode"
    RESERVE = "reserve"
    CAPACITY = "capacity"


NUMERICS = {
    "unit_discharge_w": UNIT_LIMIT_W,
    "site_discharge_w": FLEET_LIMIT_W,
    "unit_charge_w": SOLAR_LIMIT_W,
    "site_charge_w": SITE_SOLAR_LIMIT_W,
    "floor_pct": 99,
}
CHECKS = (
    "owner_ordinary_cap",
    "owner_capacity",
    "owner_parallel_cap",
    "electrical",
    "safe_stop_and_loss",
    "single_writer",
    "decoded_readback",
    "self_discharge",
    "zero_discharge",
    "self_solar",
    "zero_charge",
    "safe_return",
    "native_discharge_soc",
    "native_charge_soc",
    "capacity_verified",
    "shared_p1",
)


@dataclass(frozen=True, slots=True)
class Permission:
    """One battery's configured approvals, verified behaviors and power ceilings.

    allows() resolves these checks into control scopes; a household preference
    alone cannot grant an unapproved capability.
    """

    unit_discharge_w: int = 0
    site_discharge_w: int = 0
    unit_charge_w: int = 0
    site_charge_w: int = 0
    floor_pct: int = 0
    owner_ordinary_cap: bool = False
    owner_capacity: bool = False
    owner_parallel_cap: bool = False
    electrical: bool = False
    safe_stop_and_loss: bool = False
    single_writer: bool = False
    decoded_readback: bool = False
    self_discharge: bool = False
    zero_discharge: bool = False
    self_solar: bool = False
    zero_charge: bool = False
    safe_return: bool = False
    native_discharge_soc: bool = False
    native_charge_soc: bool = False
    capacity_verified: bool = False
    shared_p1: bool = False

    @classmethod
    def parse(cls, values: Mapping) -> Permission:
        clean = {}
        for key, maximum in NUMERICS.items():
            value = values.get(key, 0)
            if type(value) not in (int, float) or not 0 <= value <= maximum or value != int(value):
                raise ValueError(f"Invalid commissioned {key}")
            clean[key] = int(value)
        for key in CHECKS:
            value = values.get(key, False)
            if type(value) is not bool:
                raise ValueError(f"Invalid commissioning check {key}")
            clean[key] = value
        if clean["unit_discharge_w"] > clean["site_discharge_w"]:
            raise ValueError("Unit discharge exceeds the site allowance")
        if clean["unit_charge_w"] > clean["site_charge_w"]:
            raise ValueError("Unit charge exceeds the site allowance")
        return cls(**clean)

    def allows(self, control: Control) -> bool:
        if self.owner_ordinary_cap:
            owner_scope = control is Control.DISCHARGE or (
                control is Control.CAPACITY and self.owner_capacity
            )
            return (
                owner_scope
                and self.single_writer
                and self.decoded_readback
                and 0 < self.unit_discharge_w <= UNIT_LIMIT_W
                and self.unit_discharge_w <= self.site_discharge_w <= FLEET_LIMIT_W
            )
        if not (
            self.electrical
            and self.safe_stop_and_loss
            and self.single_writer
            and self.decoded_readback
            and 10 <= self.floor_pct < 100
        ):
            return False
        discharge = bool(self.unit_discharge_w and self.self_discharge and self.zero_discharge)
        if control is Control.DISCHARGE:
            return discharge
        if control is Control.CAPACITY:
            return discharge and self.capacity_verified
        if control is Control.RESERVE:
            return self.native_discharge_soc or discharge
        if control is Control.CHARGE:
            return bool(
                self.unit_charge_w
                and self.self_solar
                and self.zero_charge
                and self.native_charge_soc
            )
        return self.safe_return and self.zero_discharge and self.zero_charge

    @property
    def may_share_p1(self) -> bool:
        return self.shared_p1 and not self.owner_ordinary_cap

    @property
    def may_parallel_owner(self) -> bool:
        return (
            self.owner_parallel_cap and self.owner_ordinary_cap and self.allows(Control.DISCHARGE)
        )

    def discharge_requirements(self) -> list[str]:
        """Explain missing evidence without exposing internal commissioning keys."""
        if self.owner_ordinary_cap:
            return [
                label
                for verified, label in (
                    (self.unit_discharge_w and self.site_discharge_w, "Owner power limits"),
                    (self.single_writer, "No other automatic battery controller"),
                    (self.decoded_readback, "Battery confirms the applied setting"),
                )
                if not verified
            ]
        return [
            label
            for verified, label in (
                (
                    self.electrical and self.unit_discharge_w and self.site_discharge_w,
                    "Installer-approved battery and combined site limits",
                ),
                (self.safe_stop_and_loss, "Local stop and safe behavior if communications drop"),
                (self.single_writer, "No other automatic battery controller"),
                (self.decoded_readback, "Battery confirms the applied setting after the request"),
                (self.self_discharge, "Correct native meter and effective discharge limit"),
                (self.zero_discharge, "A 0 W limit stops discharge when the home needs power"),
                (10 <= self.floor_pct < 100, "Manufacturer-protected minimum battery level"),
            )
            if not verified
        ]
