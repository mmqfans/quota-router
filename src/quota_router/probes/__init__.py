"""Built-in quota probe adapters and registry."""

from quota_router.probes.base import ProbeRegistry, ProbeScheduler, QuotaProbe
from quota_router.probes.commandcode import CommandCodeProbe
from quota_router.probes.manual import ManualPoolProbe
from quota_router.probes.metering import MeteringPoolProbe
from quota_router.probes.opencode_go import OpenCodeGoProbe
from quota_router.probes.volcengine_ark import VolcengineArkProbe


def create_default_registry() -> ProbeRegistry:
    reg = ProbeRegistry()
    reg.register("opencode_go", OpenCodeGoProbe)
    reg.register("commandcode", CommandCodeProbe)
    reg.register("volcengine_ark", VolcengineArkProbe)
    reg.register("manual", ManualPoolProbe)
    reg.register("metering", MeteringPoolProbe)
    return reg


__all__ = [
    "QuotaProbe",
    "ProbeRegistry",
    "ProbeScheduler",
    "create_default_registry",
    "OpenCodeGoProbe",
    "CommandCodeProbe",
    "VolcengineArkProbe",
    "ManualPoolProbe",
    "MeteringPoolProbe",
]
