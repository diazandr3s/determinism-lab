"""Fail-closed access to reviewed platform build and qualification policy."""

from __future__ import annotations

import pathlib
import re
from typing import Any

from .errors import ValidationError
from .util import load_json


_BUILD_FIELDS = {"gpu_mode", "engine_target", "hololink", "cuda_arch"}
_CLOCK_FIELDS = {
    "backend", "profile", "nvsmi_index", "target_sm_mhz", "target_mem_mhz",
}


def platform_descriptors(repo: pathlib.Path) -> dict[str, dict[str, Any]]:
    path = repo / "catalog/catalog.json"
    catalog = load_json(path, None)
    rows = catalog.get("platforms") if isinstance(catalog, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValidationError(f"{path} has no platform descriptors")
    descriptors: dict[str, dict[str, Any]] = {}
    for index, value in enumerate(rows):
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            raise ValidationError(f"{path} platforms[{index}] is invalid")
        platform_id = value["id"]
        if platform_id in descriptors:
            raise ValidationError(f"{path} contains duplicate platform {platform_id!r}")
        qualification = value.get("qualification")
        if qualification not in {"qualified", "experimental"}:
            raise ValidationError(f"platform {platform_id!r} has invalid qualification")
        profile = value.get("build_profile")
        if qualification == "qualified":
            if (not isinstance(profile, dict) or set(profile) != _BUILD_FIELDS
                    or profile.get("gpu_mode") not in {"igpu", "dgpu"}
                    or not isinstance(profile.get("engine_target"), str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}",
                                        profile["engine_target"])
                    or type(profile.get("hololink")) is not bool
                    or not isinstance(profile.get("cuda_arch"), str)
                    or not re.fullmatch(r"[0-9]{2,3}", profile["cuda_arch"])):
                raise ValidationError(
                    f"qualified platform {platform_id!r} has invalid build_profile"
                )
            clock = value.get("clock_profile")
            if (not isinstance(clock, dict) or set(clock) != _CLOCK_FIELDS
                    or clock.get("backend") not in {"nvidia-smi", "devfreq"}
                    or not isinstance(clock.get("profile"), str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", clock["profile"])
                    or type(clock.get("nvsmi_index")) is not int
                    or clock["nvsmi_index"] < 0
                    or type(clock.get("target_sm_mhz")) is not int
                    or clock["target_sm_mhz"] <= 0
                    or (clock.get("target_mem_mhz") is not None
                        and (type(clock["target_mem_mhz"]) is not int
                             or clock["target_mem_mhz"] <= 0))):
                raise ValidationError(
                    f"qualified platform {platform_id!r} has invalid clock_profile"
                )
        elif profile is not None:
            raise ValidationError(
                f"experimental platform {platform_id!r} must not imply a build_profile"
            )
        descriptors[platform_id] = value
    return descriptors


def platform_build_profile(repo: pathlib.Path, family: str) -> dict[str, Any] | None:
    descriptor = platform_descriptors(repo).get(family)
    if descriptor is None:
        return None
    profile = descriptor.get("build_profile")
    return dict(profile) if isinstance(profile, dict) else None


def platform_clock_profile(repo: pathlib.Path, family: str) -> dict[str, Any] | None:
    descriptor = platform_descriptors(repo).get(family)
    if descriptor is None:
        return None
    profile = descriptor.get("clock_profile")
    return dict(profile) if isinstance(profile, dict) else None


def platform_qualification(repo: pathlib.Path, family: str) -> str:
    descriptor = platform_descriptors(repo).get(family)
    return str(descriptor.get("qualification")) if descriptor else "experimental"
