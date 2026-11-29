"""Capability registry: maps policy capability keys to the specialists that implement them.

Architecture placement: "Capability registry (deterministic)". The Workflow manager
resolves every InvestigationTask's capability through this registry; the Supervisor never
names an agent. validate() runs at startup against the pinned pack and fails closed if a
capability the pack requires has no implementation or its specialist does not support the
pack's version.
"""

from __future__ import annotations

from collections.abc import Iterable

from roboguard.policy import PolicyPack
from roboguard.specialists.catalog import (
    CAPABILITY_TRAITS,
    SPECIALISTS,
    CapabilityTraits,
    SpecialistSpec,
)


class CapabilityError(RuntimeError):
    """The pinned policy pack requires a capability this deployment cannot serve."""


class CapabilityRegistry:
    def __init__(self, specs: Iterable[SpecialistSpec] = SPECIALISTS) -> None:
        self._by_capability: dict[str, SpecialistSpec] = {}
        self._by_name: dict[str, SpecialistSpec] = {}
        for spec in specs:
            if spec.name in self._by_name:
                raise CapabilityError(f"duplicate specialist {spec.name!r}")
            self._by_name[spec.name] = spec
            for cap in spec.capabilities:
                if cap in self._by_capability:
                    raise CapabilityError(f"capability {cap!r} registered twice")
                self._by_capability[cap] = spec

    def validate(self, pack: PolicyPack) -> None:
        missing = sorted(pack.capabilities - self._by_capability.keys())
        if missing:
            raise CapabilityError(f"no specialist implements {missing}")
        unsupported = sorted(
            spec.name
            for cap in pack.capabilities
            if not (spec := self._by_capability[cap]).supports(pack.policy_id, pack.version)
        )
        if unsupported:
            raise CapabilityError(f"{unsupported} do not support {pack.policy_id} {pack.version}")

    def specialist_for(self, capability: str) -> SpecialistSpec:
        try:
            return self._by_capability[capability]
        except KeyError:
            raise CapabilityError(f"no specialist implements {capability!r}") from None

    def intake(self) -> SpecialistSpec:
        """The specialist that builds the manifest; it runs first on every case."""
        found = [s for s in self._by_name.values() if s.builds_manifest]
        if len(found) != 1:
            raise CapabilityError(f"expected exactly one intake specialist, found {len(found)}")
        return found[0]

    def traits(self, capability: str) -> CapabilityTraits:
        return CAPABILITY_TRAITS.get(capability, CapabilityTraits())

    def specialist(self, name: str) -> SpecialistSpec:
        return self._by_name[name]

    @property
    def specialists(self) -> tuple[SpecialistSpec, ...]:
        return tuple(self._by_name.values())
