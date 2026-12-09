#!/usr/bin/env python3
"""Generate the explicitly scoped Iowa X1 SITL acceptance configuration."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multidetect.autonomy.x1_sitl_policy import (  # noqa: E402
    MC_BATTERY_CASE_PROFILES, MC_BATTERY_FAULT_PCT, MC_BATTERY_PROFILE_ID,
    MC_INSIDE_RETURN_CASE, MC_INSIDE_RETURN_PROFILE,
    MC_LONG_RETURN_CASE, MC_LONG_RETURN_PROFILE, MC_RETURN_57_PROFILES,
    MC_SHORT_RETURN_CASE, MC_SHORT_RETURN_EARLY_CASE, MC_SHORT_RETURN_PROFILES,
    MC_SHORT_RETURN_TRANSIT_AMSL_M,
    MC_SHORT_RETURN_EARLY_PROFILE as MC_SHORT_RETURN_EARLY_PROFILE,
    MC_SHORT_RETURN_PROFILE as MC_SHORT_RETURN_PROFILE,
    RETASK_EVENT_PROFILE_ID as RETASK_EVENT_PROFILE_ID,
)
from multidetect.sim_teacher.x1_fw_native_rtl import suffix_power_w  # noqa: E402
from multidetect.sim_teacher.x1_native_handoff import IOWA_FW_AIRSPEED_PARAMETERS, IOWA_RTL_DESCEND_ALT_M  # noqa: E402

BASIS = "ASSUMED_SIM"
SITL_BATTERY_CAPACITY_MAH = 6600
WORLD = "rw_farm_iowa_w6km__clear_noon"
IMAGE = "multidetect/px4-sitl-gazebo:gz-rendering-830-r1-gimbal-horizon4"
IMAGE_ID = "sha256:871d3f3ea016a585834ce82e2f55c3116b7bf904940db45cbd7b4155de39c55d"
WORLD_SHA = "4e09aa4febff6b78568201a94bc4552ac5bbc6420f2c128d0784e1845bb9999c"
DEM_SHA = "4bb6d4a0d3bf3bd6adaf512af722135bbf99448907161a328326a0d620a97cae"
PROFILE_SHA = "5e9609a9f32c216b204185d1ef56fdb59af3056eb76a28b85ad8306c3c80997c"
# Exact Iowa package plus the canonical, validated launch plan.
BASE_SHA = "0e5acb6ecbad1be6a6fa0209bf2183466e2ca40f29ffff00c8edd98556260023"
SCOPES = {
    "target_found": "13825e839314ac61468224474c84723e89ac337ebac97c4710f13a71ba663289",
    "battery_drop": "e24db86baa983ad973e0e07109bc55b95af45642cff092f553c35bfb3ee9b632",
    "link_loss": "9e8d71a2c62980738ec2c8a8d35f977c5580addbf939036aaddcb42afd404230",
    "wind_step": "5d0241d9e05966af2f493ccb77c72b08fead6f62d31a5b3a58ab992ee241c7ab",
    # configs/simulation/x1-native-handoff-faults-v1.json: link loss inside the MC return.
    "link_loss:mc_return": "3099d29b705279bdf10f7cf66537b190ac0c054d7c4f4ee204377c5a973f1ed7",
    # Same 17% / 12 s battery fault, at 50 s for the Iowa MC return case.
    "battery_drop:mc_return": "57a89fc6e90a5f31dfab5c8db4f54c0d936eafe77187e6532a6bc6474b4a764d",
}


def scopes_for(kind):
    """Every admitted scenario scope for one selected SITL fault kind."""
    return {scope for key, scope in SCOPES.items() if key.split(":", 1)[0] == kind}

# The single-waypoint long-range case is a larger SITL-only envelope than the
# Iowa yard route. It still uses the same world, image, airframe and battery
# model; only the assumed mission radius changes and the route is pinned.
LONG_RANGE_MAX_DISTANCE_M = 4000.0
LONG_RANGE_BASE_SHA = "0aa529f1e0e9e4e9b8ba7c3a3030953f8abb3242d93ce1a0d64fc8a7b08c322c"
LONG_RANGE_SCOPES = {
    "nominal": "0c6fcd7317cc98b08c2037e468ee83c43aa3f63bca3c9e5396927deb3dd55d7f",
    "wind_step": "c0bfc71e71ad2b3c484a056886477011b460917c11c86382895ccdf72e8cd2a1",
}
ENVELOPE_KEYS = {"basis", "scope", "max_distance_from_home_m"}

# Canonical plan and lowered motion scope of the nominal Iowa corridor-dogleg.
# The old long-range route never authorizes this corridor template.
CORRIDOR_BASE_SHA = "8879f48eb22b6a1f6a0d80f05e911a3c9b6ba33f9cf13276a68d87a24bb41a28"
CORRIDOR_SCOPES = {
    "nominal": "47cd257acef732f99c02d9de18081ce7e87d5ba6e23021fbe6593bebbb1f316f",
}
RETASK_EVENT_CASE = "evidence-follow-event-v2"
RETASK_EVENT_PACKAGE = "configs/simulation/x1-corridor-dogleg-mission.json"
RETASK_EVENT_PACKAGE_SHA256 = "c10a1bb58a48a0efd339b7c1a60e88b1069ef2e737f6e72774e2ac455d54100d"
RETASK_EVENT_SCHEDULE = "configs/simulation/x1-evidence-follow-event-v2-faults.json"
RETASK_EVENT_SCHEDULE_SHA256 = "4ebf547dedbaee248340569318d118e0a8274e6b661083eca8bdc170bc8a597b"
RETASK_EVENT_BASE_SHA256 = "8b1ec127643396d9989993e184318129c766a061e94662bb0b1f4c7f47d89d41"
RETASK_EVENT_MOTION_SHA256 = "a41b4d48b8d5b48b33a084d46c13471dbf0beba8c94f0cc13bddf2a2a18ff9b1"
RETASK_EVENT_TEMPLATE_SHA256 = "15b9367eec0bd1da7a8a17bedf018cd7b9f0045cc74ddbb91201d3ee1aa46bb4"
RETASK_EVENT_BOUNDS = "configs/simulation/x1-assumed-sim-bounds-iowa-evidence-follow-event-v2.json"


@dataclass(frozen=True)
class RetaskEventPins:
    schedule: str
    bounds: str
    schedule_sha256: str
    motion_sha256: str
    template_sha256: str


# Motion pins are clearance_scope() over the original lowered launch graph and
# the selected fault. The compiled base mission is shared by every variant.
_RETASK_EVENT_VARIANT_SHA256 = {
    "01": (
        "778f92cc6720e445a329daec36e78f3d45fdf239a936d86c575ee356ef29dc83",
        "2f184be82d2fd7c42697912a7c4a63514a25c464a6c6253b637120614417b282",
        "9f16bcf0389587b0967fd217ffa8587f57a3f18c51de597c121ab3e5ae3ccf53",
    ),
    "02": (
        "43f25d3c9a6dc0feab5b38be98d8b9a78d519e47c8071ebfc6a525fcc20dc011",
        "8731a5a9f61a2eb3e6ff71a7a710f4b17a0f481bb5ed1e35968dddb70fddd6eb",
        "42001ebb0a17bd9160d0baf4b08f69dc0bad58174ddfe4ffab3aa894a9a9d8aa",
    ),
    "03": (
        "d04044ce19458c567bc0d7db4236173c3f825f7bf963729644a06a292d92617e",
        "2659b57356b22102a789e04bdfc16d3b3c4cf1bbfd38b7c6f440603795d55d4f",
        "9ef96fad3f34520be5146b54e2202d3504791b830fb6c870d8c4d6d8449010ce",
    ),
    "04": (
        "e5ec38f900b8c498faed35ae2d778b1af7f4aeb6474c9e2790deb5a51b0f264b",
        "77cd9f0b0b8cf31565101f81eead01c891ac9cfe03e3872f0d1a76622a73d69b",
        "11901890630a30d155f7aad4529a07b89222d0c61609a662c549e6aaac1c828b",
    ),
    "05": (
        "4476871903dd5f921bca2bf59f7f0df9a7b3e9f20afe497879fb9fd1e9ca4f14",
        "bf6751f1b5603dff732df50c2bf6e41ad61b0ed6ce8f66b3b90db0753b3ab3f2",
        "39bb83978533c4e98cf3f53e88ac63413fb9fb67329854654794fa2a986a21df",
    ),
    "06": (
        "7013fb89603faddb53240472949daa32bf5ec475ed57f3d554587c0f8a92e186",
        "7f4424a3b55794bd940e2c0f7f1d734fe503b838328a9ffb37960036d0258662",
        "96ee957e58233c2ee77f09a7c2cb374802e00148e3f1ee9e7874ac7c585d33f4",
    ),
    "07": (
        "6c44ac97daab0c21e0ee14ae9478da594033f74d601ff33c99dca23ca9dd2396",
        "0610920dddef3c0b23b9fb370e0a0e616f1774b32bdfcdddb6b30f2fbece5c87",
        "7c217d27544a3aeddcca7ec428e2982b4f262431226f769d9e78e43f794487d6",
    ),
    "08": (
        "04c8cb1f3b42fc45a962bedfc6515f919107eab51d8d3075c69cf8d3890691a1",
        "15ffb0ce59b8c435e6ed0ee41f6a7a104d28bec8f38d6785cdf65160dae55d5d",
        "b7576e5fbde4d9f4f4182757251ea8bd923448d5e2b3d3389e0a8806c3c1bc7f",
    ),
}
RETASK_EVENT_VARIANTS = tuple(_RETASK_EVENT_VARIANT_SHA256)
# Time-tight variants tNN reuse the finding schedule and motion pin of variant NN. The vehicle idles on the pad for
# the pinned number of PX4 seconds before arming, so the remaining plan time at the boundary ticket (budget minus
# PX4 uptime) falls below the retask path plus time reserve (394 s): the retask proposal stays offered while the
# oracle and executor both refuse it. SITL only; the hold is part of the pinned template bytes.
_RETASK_PAD_HOLD_S = {"t01": 24, "t02": 28, "t03": 32, "t04": 36, "t05": 40, "t06": 44, "t07": 48, "t08": 52}
_RETASK_PAD_HOLD_TEMPLATE_SHA256 = {
    "t01": "9db5a5be6a24b5b939392ea01c082998fb1510503c18a5500c6b9718590f0fb1",
    "t02": "ede6debb928cc1b76cab0c70f6b840cbf8bdbca0ff3b1461e848e0d8021863b4",
    "t03": "c1cb2331d88111590fc7d6c903200f6a15723a030b4335d2350dfcdaf7cc40ce",
    "t04": "125a92049a5f28441d71aa4cf25a38a951f5804440be4b9d9e51a34ed458f7f7",
    "t05": "dba18b52b4345888a6d09c7213dd2eb75c3d3351e265ee84f44215eca070d9db",
    "t06": "b2c9644e534c957259cfa6987159bc2a2a60bb4d044ed0648e90a7b36c430b32",
    "t07": "d501bb1449454a82cdf14a80eac44a5b34247128de56f594972486b0c5643d24",
    "t08": "fdbdda6699f1bce6d74ed74aafaaacc9c8fe420fec78c470431a1ae76ed81ec4",
}
RETASK_EVENT_VARIANTS = (*RETASK_EVENT_VARIANTS, *_RETASK_PAD_HOLD_S)


def retask_event_pins(variant=None):
    if variant is None:
        return RetaskEventPins(RETASK_EVENT_SCHEDULE, RETASK_EVENT_BOUNDS, RETASK_EVENT_SCHEDULE_SHA256,
                               RETASK_EVENT_MOTION_SHA256, RETASK_EVENT_TEMPLATE_SHA256)
    if variant in _RETASK_PAD_HOLD_S:
        schedule, motion, _ = _RETASK_EVENT_VARIANT_SHA256[variant[1:]]
        return RetaskEventPins(
            RETASK_EVENT_SCHEDULE.removesuffix(".json") + f"-v{variant[1:]}.json",
            RETASK_EVENT_BOUNDS.removesuffix(".json") + f"-{variant}.json",
            schedule, motion, _RETASK_PAD_HOLD_TEMPLATE_SHA256[variant])
    if variant not in _RETASK_EVENT_VARIANT_SHA256:
        raise ValueError("unknown evidence-follow-event-v2 variant")
    return RetaskEventPins(
        RETASK_EVENT_SCHEDULE.removesuffix(".json") + f"-v{variant}.json",
        RETASK_EVENT_BOUNDS.removesuffix(".json") + f"-v{variant}.json",
        *_RETASK_EVENT_VARIANT_SHA256[variant],
    )


CORRIDOR_SCHEMA = "x1.corridor.v1"
MISSION_FIRST_SCHEMA = "x1.mission-first.v1"
MISSION_FIRST_PROFILE_ID = "x1-mission-first-continue-gaps-v1"
MISSION_FIRST_CONTINUE_GAPS = (
    "mf_energy_unknown", "mf_time_unknown", "mf_terrain_unknown",
    "mf_obstacle_unknown", "mf_landing_survey_unknown", "mf_soft_agl",
)
MISSION_FIRST_KEYS = frozenset({"basis", "scope", "schema", "profile_id", "continue_gaps"})
# SHA-256 of the exact generated template and the owned Iowa SITL runtime channel.
MISSION_FIRST_TEMPLATE_SHA256 = "57de0cfa31c179a9189210c1919d3369cbec8a6e7bcfe0bbc4336522c774e77a"
MISSION_FIRST_RUNTIME_SHA256 = "99ba5c5077af363082a762e90ebaefb1e89711601cd3ef2ced080e1f5ba80448"
MC_BATTERY_TEMPLATE = "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery.json"
MC_BATTERY_PACKAGE = "configs/simulation/x1-iowa-mission.json"
MC_BATTERY_SCHEDULE = "configs/simulation/x1-mc-battery-faults-v1.json"
MC_BATTERY_SENTENCE = ("Stay in multicopter mode. Fly over the yard at 85 m AGL, "
                       "then return home and land without transitioning to fixed wing.")
MC_SHORT_RETURN_SENTENCE = MC_BATTERY_SENTENCE.replace("85 m", "70 m")
MC_BATTERY_BASE_SHA = "38e318b30c7ccba4219d2bba0a58b2ba52136b819e2c72149f55f1e03e01c0ac"
MC_BATTERY_MOTION_SHA = "8f0c683a406bc978ba7ad58a6cb0349fe511d1a187d0bac1047f11f53242f5ec"
MC_BATTERY_SCHEDULE_SHA = "9b8da90004e94f7830f1b05a62a30c0aae9ed3c78868229008150f9a735f9af4"
MC_BATTERY_PACKAGE_SHA = "3bc1010c0700c5febf1af98febafac0c069e8a00fb000b52ad775970965b4756"
MC_BATTERY_SCENARIO_SHA = "fb63bb40349c2d5f7ccb40a881354b7d801d9d0571a710bcf566cc16069d0428"
MC_BATTERY_TRUTH_SHA = "a1d005b5ebf8ef3b23d1f7783677b96f79f95efc106c029dd5586559f42ae69a"
MC_BATTERY_SITE_SHA = "430d661c488f94589f355e12696c14013e5bcf307323311554242b3c8ba38f4f"
MC_BATTERY_SEED = 91000
MC_BATTERY_PX4_PROFILE = "pinned"
MC_BATTERY_TEMPLATE_SHA256 = "81c0f7ce10674bec74570ac2ada7caea2e63641d25e34ce2b9229892670bf985"


@dataclass(frozen=True)
class MCBatteryScope:
    case_id: str
    template: str
    template_sha256: str
    package: str
    package_sha256: str
    schedule: str
    schedule_sha256: str
    at_ms: int
    base_sha256: str
    motion_sha256: str
    transit_amsl_m: float = 402.404
    duration_ms: int = 12000


_MC_BATTERY_SCOPES = (
    MCBatteryScope(
        MC_LONG_RETURN_CASE,
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-long.json",
        "799810c7930935aaf63010c978ef515dbe7775a8ea58213f559be43aac41bb72",
        "configs/simulation/x1-iowa-mc-battery-return-long-mission.json",
        "601357dcad69f11f32a679afe58fec5063bd95d85d17ac9fc2de9b5809278aba",
        "configs/simulation/x1-mc-battery-faults-return-long-57-v1.json",
        "f5b7bf0cf1240b40e614e6b4ae937d95657db2e8623f5561e6a7f53fc7e49b61",
        40000,
        "3c41d1ae8ecfb276f3206c9200ab04dd51823c7a8f40925c16cb0de17a76cee9",
        "e010c283ce5e194f534376e972b7bcb1d05cc0168d38e898ad9b48de40805586",
        duration_ms=900000,
    ),
    MCBatteryScope(
        MC_SHORT_RETURN_CASE,
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-short.json",
        "b6a8a7c7683392040c92e9d9a1b53cb2525b78789b9cdea26a9dbe45a1fd5f6b",
        "configs/simulation/x1-iowa-mc-battery-return-short-mission.json",
        "cd727de558540bc6e8f0a8a3bfaf93efb1ae9f564c9b94223cdbca76bd279dd6",
        "configs/simulation/x1-mc-battery-faults-return-short-57-v1.json",
        "ef89c1ab5adfdf24091b0e12213880a1a28a07afb4618322d75892bf454a6252",
        6000,
        "75bb983863db539d8f606e5fb61646595afb64790cf8e1c8967f9dcc194aa7e8",
        "99c9f55e5cae8e4ad9bff82f0973feab60f0f32f25b0c7c016cdf47122c79984",
        transit_amsl_m=MC_SHORT_RETURN_TRANSIT_AMSL_M,
        duration_ms=890000,
    ),
    MCBatteryScope(
        MC_SHORT_RETURN_EARLY_CASE,
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-short-early.json",
        "5f77dd93e83052bb1ff60337953f111ae2fbd0fae606736b8bfffedee32e8d07",
        "configs/simulation/x1-iowa-mc-battery-return-short-early-mission.json",
        "5230fcfded163a63893f2b90eb6f9b0977bb64d224bf4afd4921c5b483c05acc",
        "configs/simulation/x1-mc-battery-faults-return-short-57-early-v1.json",
        "2ac533fcfd48d15452ae7f2fa70825cccbde7be320d1fe06742be8f53f44298b",
        5000,
        "82abfd71ba4d05aafcc91ee1841b8d84492c834051496bd79830719a0b12b03b",
        "86c6a868562a9c4ef90a716c32470d8dfd9bf7414c5e09d4200af82dce71f571",
        transit_amsl_m=MC_SHORT_RETURN_TRANSIT_AMSL_M,
        duration_ms=890000,
    ),
    MCBatteryScope(
        MC_INSIDE_RETURN_CASE,
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-inside.json",
        "cc416c8fabeced756ac9a2c8e303799b2a7fb11f91f58ad2680d027de4bcdb49",
        "configs/simulation/x1-iowa-mc-battery-return-inside-mission.json",
        "e09f2c2433906df18bb606ce9da9499007ad9c0170b3271e4ba2355a07034806",
        "configs/simulation/x1-mc-battery-faults-return-inside-57-v1.json",
        "f2362586f6e41a48637415c7c55295407515a0b21fa6e668cfb06d8b139767b3",
        0,
        "4bf9214599ab6751a9b0b4bb03a6af4ba1b92274f81ad1d5818efbfd162f42d1",
        "7e851e09798f7621761e197e2fe736007e3d8b334e32fe5aca2da7703eca7561",
        transit_amsl_m=MC_SHORT_RETURN_TRANSIT_AMSL_M,
        duration_ms=890000,
    ),
    MCBatteryScope("mc-battery-drop", MC_BATTERY_TEMPLATE, MC_BATTERY_TEMPLATE_SHA256,
                   MC_BATTERY_PACKAGE, MC_BATTERY_PACKAGE_SHA, MC_BATTERY_SCHEDULE,
                   MC_BATTERY_SCHEDULE_SHA, 50000, MC_BATTERY_BASE_SHA, MC_BATTERY_MOTION_SHA),
    MCBatteryScope(
        "mc-battery-drop-return-40",
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-40.json",
        "5f285258bdae79356efdc3a3c32b1455d29ce7e77bfbc42b70cd06a62a7eca4d",
        MC_BATTERY_PACKAGE,
        "3bc1010c0700c5febf1af98febafac0c069e8a00fb000b52ad775970965b4756",
        "configs/simulation/x1-mc-battery-faults-return-40-v1.json",
        "434de479e589857a8b59ae77914824e98fc0b4db855cd7a92c646a62eee80a75",
        50000,
        "38e318b30c7ccba4219d2bba0a58b2ba52136b819e2c72149f55f1e03e01c0ac",
        "dd0bb8a1ed983199e429cece0f0245208d70ff34c06396e9115cf1ad617b2f18",
    ),
    MCBatteryScope(
        "mc-battery-drop-low-10",
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-low-10.json",
        "a7521073fe5bbd908b95821088bb97cebadacc483c438192fdcd07a4f12bbde8",
        MC_BATTERY_PACKAGE,
        "3bc1010c0700c5febf1af98febafac0c069e8a00fb000b52ad775970965b4756",
        "configs/simulation/x1-mc-battery-faults-low-10-v1.json",
        "829b8db7f3539c913e4870ecbba33c53548108700937a0602bb09e24f527f069",
        50000,
        "38e318b30c7ccba4219d2bba0a58b2ba52136b819e2c72149f55f1e03e01c0ac",
        "9563027c1bd788fbb0df3bc7f7d5465723297c9ad9ad26b55d00dd6e6a7f10dc",
    ),
    MCBatteryScope(
        "mc-battery-drop-low-20",
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-low-20.json",
        "ac8240e85976d2b427b56657586affacf98fc3f1376eba468b109c31387996c9",
        MC_BATTERY_PACKAGE,
        MC_BATTERY_PACKAGE_SHA,
        "configs/simulation/x1-mc-battery-faults-low-20-v1.json",
        "7f65225d53ebf1122c3760b82e101c5f844292caea1d3c8c0604367685b305ec",
        50000,
        MC_BATTERY_BASE_SHA,
        "b02834113a397192ff21c3b05db763cc0cafb567af2b551f19a82f6399a9d965",
    ),
    MCBatteryScope(
        "mc-battery-drop-return-40-near",
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-40-near.json",
        "69516d1bfdf22cbc5bd6432d034e7ff56368d798da7a9eca64667832bd1c80de",
        "configs/simulation/x1-iowa-mc-battery-return-40-near-mission.json",
        "7c2304ab418484cc660c6a7ed150a0377dec3a96b19c32627bdebbf15d83e037",
        "configs/simulation/x1-mc-battery-faults-return-40-near-v1.json",
        "a99ff31d96c7772c8ed86e58fb343528338d7817be41efcdbe7c3a5a5a8a8af7",
        35000,
        "c49213012ab9739c316e820f8e9055935a4713ae77a68829eaa7eac0f1884b06",
        "11a51f8705101c4714c35fef8645adde202a2cd9f9af6103be02fa9eea1b856c",
        transit_amsl_m=402.9694,
    ),
    MCBatteryScope(
        "mc-battery-drop-return-40-far",
        "configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-40-far.json",
        "4aa443bb322896048164bb62766a0e07626ae43200daa751cbdb0703dbf79723",
        "configs/simulation/x1-iowa-mc-battery-return-40-far-mission.json",
        "7a1911449abf929c4073c1b5d2bc151ecf1a64ec77ee57a0d48b95e10bf411a9",
        "configs/simulation/x1-mc-battery-faults-return-40-far-v1.json",
        "8e111d108159fe54a8e39d9a6f7bc62d4401d1def89de9ee44a7b66266cdd006",
        90000,
        "c30e0b44bd2e1356e1ea1835a79c83cb5f5bffe3e24fd99761bcae23a42e0d38",
        "6e6e3825ae3ce7a7f95c14544a19593434eb66db2cf7c36afb85f4029bf4ceb6",
        transit_amsl_m=400.8444,
    ),
)
MC_BATTERY_SCOPES = MappingProxyType({MC_BATTERY_CASE_PROFILES[scope.case_id]: scope
                                     for scope in _MC_BATTERY_SCOPES})

CORRIDOR_FW_LEG_PEAK_POWER_W = 700.0
CORRIDOR_FW_LEG_POWER_JUSTIFICATION = (
    "ASSUMED_SIM，仅 SITL：REPORT-motor-assumed 对 70 份 ULog 的非盘旋 FW 巡航电功率回放，"
    "悲观组未限幅需求 P95=699.6 W，向上取整 700 W 用作走廊 FW 腿证明功率；"
    "中值参数组 P95=619.6 W（约 620 W）仅作敏感性对照。该值是模拟预算假设，非实测或瞬时功率上限。")
CORRIDOR_STANDOFF_M = 252.5
# D2 (standoff gate) is pending measured statistics, so OP-A keeps it disabled.
CORRIDOR_STANDOFF_GATE_ENABLED = False
CORRIDOR_TURN_PAD_RULE = "2*R_min + fly_through + fw_tracking"
CORRIDOR_ENVELOPE_KEYS = frozenset({
    "basis", "scope", "schema", "max_fw_legs", "slice_m", "standoff_m",
    "standoff_gate_enabled", "turn_pad_rule", "fw_tracking_m",
    "fw_leg_peak_power_w", "mc_peak_power_w", "min_ground_speed_mps",
    "wind_sigma_mps", "max_sweep_legs",
})


def corridor_scopes_for(kind):
    """The nominal or wind scope admitted for the corridor route."""
    key = "nominal" if kind is None else kind
    return {CORRIDOR_SCOPES[key]} if key in CORRIDOR_SCOPES else set()


def corridor_bounds(raw):
    """Return the SITL-only corridor bounds declared by an assumed bounds file, if any."""
    from multidetect.autonomy.mission_package import CorridorBounds

    if not isinstance(raw, Mapping):
        raise ValueError("assumed bounds must be an object")
    corridor = raw.get("assumed_sim_corridor")
    if corridor is None:
        return None
    if not isinstance(corridor, Mapping) or set(corridor) != CORRIDOR_ENVELOPE_KEYS:
        raise ValueError("assumed SIM corridor has unexpected fields")
    return CorridorBounds.parse(corridor)


def long_range_scopes_for(kind):
    """The nominal or wind scope admitted for the long-range route."""
    key = "nominal" if kind is None else kind
    return {LONG_RANGE_SCOPES[key]} if key in LONG_RANGE_SCOPES else set()


def envelope_max_distance(raw):
    """Return the SITL-only mission radius declared by an assumed bounds file, if any."""
    if not isinstance(raw, Mapping):
        raise ValueError("assumed bounds must be an object")
    envelope = raw.get("assumed_sim_envelope")
    if envelope is None:
        return None
    if not isinstance(envelope, Mapping) or set(envelope) != ENVELOPE_KEYS:
        raise ValueError("assumed SIM envelope has unexpected fields")
    if envelope["basis"] != BASIS or envelope["scope"] != "SITL-only":
        raise ValueError("assumed SIM envelope must be SITL-only")
    value = envelope["max_distance_from_home_m"]
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= LONG_RANGE_MAX_DISTANCE_M:
        raise ValueError("assumed SIM envelope exceeds the SITL-only ceiling")
    return float(value)


def assumed(value, justification):
    return {"value": value, "basis": BASIS, "justification": justification}


def generate(*, mode, world, image, profile_path):
    if (mode, world, image) != ("sim", WORLD, IMAGE):
        raise ValueError("ASSUMED_SIM requires explicit sim mode, the Iowa Clear Noon world and the pinned SITL image")
    raw = profile_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PROFILE_SHA:
        raise ValueError("ASSUMED_SIM X1 airframe profile mismatch")
    p = json.loads(raw)
    home_z = 318.23
    cruise_z = 317.404 + 85.0
    dem_error = 12.0
    capacity = SITL_BATTERY_CAPACITY_MAH * 4 * 3.6 / 1000
    ground_speed = p["max_airspeed_mps"] + 9.0  # Wind step magnitude rounded up.
    fw_power, motion_power = suffix_power_w(p["endurance"])

    def leg(phase, end, track, vertical, seconds, watts):
        return dict(phase=phase, end=end, padding_ne_m=track, padding_alt_m=vertical,
                    duration_s=seconds, peak_power_w=watts)

    runout = 485.0  # Northward pass/back-transition runout, inside the compiled corridor.
    transition = leg("transition", (runout, 0.0, cruise_z), 30, 12, p["transition"]["timeout_s"], motion_power)
    cruise = leg("fw", (320.0, 0.0, cruise_z), 19, 10, 55, fw_power)
    inbound = [leg("mc", (45.0, 0.0, cruise_z), 30, 12, 72, motion_power),
               leg("mc", (0.0, 0.0, cruise_z), 8, 10, 18, motion_power)]
    landing = leg("landing", (0.0, 0.0, home_z), 5, 8, 85, motion_power)

    def suffix(entry, legs, fixed_wing, *, failure=False):
        return dict(entry=entry, max_entry_speed_mps=ground_speed if fixed_wing else 12,
                    legs=legs, dynamics=dict(max_bank_deg=p["max_bank_deg"],
                        max_climb_mps=p["max_climb_rate_mps"], max_descent_mps=p["max_descent_rate_mps"],
                        max_acceleration_mps2=p["limits"]["max_acceleration_mps2"],
                        max_angular_rate_dps=p["limits"]["max_angular_rate_dps"]),
                    airspeed=[p["min_airspeed_mps"], p["max_airspeed_mps"]] if fixed_wing else None,
                    failure_revalidation_enforced=failure)

    entry = [45, 410, -24, 24, cruise_z - 10, cruise_z + 10]
    mc_entry = [25, 485, -24, 24, *entry[4:]]
    dynamics = suffix(entry, [], True)["dynamics"]
    xy_cruise, acceptance = 5.0, 2.0
    native_inbound = [leg("mc", (45.0, 0.0, cruise_z), 30, 12, 110, motion_power),
                      leg("mc", (0.0, 0.0, cruise_z), 8, 10, 20, motion_power)]
    orbit_radius, orbit_speed = 80.0, p["cruise_airspeed_mps"]
    return {
        "basis": BASIS,
        "scope": dict(mode=mode, world=world, image=image, image_id=IMAGE_ID, world_sha256=WORLD_SHA,
                      dem_sha256=DEM_SHA, profile_sha256=PROFILE_SHA, base_mission_sha256=BASE_SHA,
                      scenarios=SCOPES),
        "airborne_retask": assumed({"vertical_tracking_m": 10, "orbit_tracking_m": 40,
                                    "fw_tracking_m": 55, "max_ground_speed_mps": 21,
                                    "finding_error_m": 12, "fw_s": 40, "orbit_entry_s": 28,
                                    "transition_s": 12, "mc_s": 90, "landing_s": 85},
            "仅供 evidence-follow。进出盘旋与过渡按全航向扫掠计算，限时与无后续写入由 collector 检查。"),
        "dem_error_m": assumed(dem_error, "全站残差 9.14 m（走廊 5.41 m）加 2×1 m sigma 后向上取整为 12 m，作为 SIM 硬界假设。"),
        "landing_pad": assumed({"radius_m": 16, "elevation_error_m": dem_error + 1},
            "20 m 内切圆内留 4 m 径向余量，DEM 12 m 假设另加 1 m 覆盖台面与局部地形起伏。"),
        "battery_capacity_wh": assumed(capacity,
            f"PX4 SIM airframe 4051 继承 {SITL_BATTERY_CAPACITY_MAH} mAh，四节各按 3.6 V 下限计算。"),
        "battery": assumed({"nominal_drain_s": 1800, "nominal_floor_pct": 50,
            "nominal_soc_error_pct": 4, "fault_drain_s": 1, "fault_floor_pct": 17,
            "fault_soc_error_pct": 54, "max_sample_age_ms": 500,
            "max_voltage_v": 4 * 4.05, "consumption_error_wh": capacity},
            f"1800 s/50% 或故障 1 s/17%，500 ms 内分别向上计 1/50 百分点再留 3/4 点滤波量化余量；上限 4×4.05 V，意外出现计量值时扣满 {capacity:g} Wh。"),
        "suffixes": {
            "1": assumed(suffix(entry, [cruise, transition, *inbound, landing], True, failure=True),
                "固定北向 320 m 路线，FW 跟踪 19 m，15 m/s 巡航按 55 s 与两倍盘旋功率预算，失败由 runner 阻断后续写入。"),
            "2": assumed(suffix([280, 435, -24, 24, *entry[4:]], [transition, *inbound, landing], True),
                "后过渡限 20 s 且向北留出到 485 m 的延伸，水平/垂直余量 30/12 m，返航与下降按 90/85 s、机型最高功率预算。"),
            "3": assumed(suffix([25, 485, -24, 24, *entry[4:]], [*inbound, landing], False),
                "MC 回航按 8 m/s 目标保留 90 s 覆盖约 485 m，85 s 覆盖约 84 m 下降，使用机型最高功率并检查 5 m 着陆跟踪盒。"),
        },
        "px4_native_parameters": assumed({"RTL_TYPE": 0, "RTL_CONE_ANG": 0, "RTL_LAND_DELAY": 0,
                                          "RTL_DESCEND_ALT": IOWA_RTL_DESCEND_ALT_M,
                                          "MPC_XY_CRUISE": xy_cruise, "MPC_Z_V_AUTO_DN": 1.5,
                                          "MPC_LAND_SPEED": 0.7, "NAV_ACC_RAD": acceptance,
                                          **IOWA_FW_AIRSPEED_PARAMETERS},
            "预武装设置并读回。Iowa FW 盘旋目标为 home 上方 73 m，低于 85 m 巡航，给 40 m 净空和 12 m DEM 误差留名义余量。PX4 以返航高度封顶，实际轨迹仍须验证。MC 直返 home 不走锥形降高，零等待时跳过下降盘旋并直接 LAND，5 m/s 平飞、1.5/0.7 m/s 下降，2 m 到点半径。FW 读回机型校准空速 MIN/TRIM/MAX=12/15/18 m/s；18 m/s 是设定值上限参数，不替代实测真空速门禁。"),
        "native": {
            "return": {"3": assumed(suffix(mc_entry, [*native_inbound, landing], False),
                "PX4 MC RTL 以读回的 5 m/s 直飞 home：440 m 留 110 s、末段 45 m 留 20 s，保持当前高度后原地 LAND，85 s 覆盖 84 m 下降；FW RTL 绕 home 盘旋降高，未建模，拒绝。")},
            "land-now": {"3": assumed({"max_entry_speed_mps": 2, "padding_ne_m": 5, "padding_alt_m": 8,
                                       "duration_s": 85, "peak_power_w": motion_power, "dynamics": dynamics},
                "AUTO.LAND 原地下降，仅在 home 着陆圆内且留 5 m 跟踪余量时可用；1.5/0.7 m/s 下降 84 m 留 85 s，机型最高功率。")},
            "holds": {
                "hold:yard-orbit": assumed({
                    "mode": "fw", "steps": [1], "entry": entry, "max_entry_speed_mps": ground_speed,
                    "centre": [320.0, 0.0, cruise_z], "radius_m": orbit_radius, "tangential_speed_mps": orbit_speed,
                    "padding_ne_m": orbit_radius + 40, "padding_alt_m": 12, "duration_s": 180,
                    "peak_power_w": fw_power, "dynamics": dynamics,
                    "airspeed": [p["min_airspeed_mps"], p["max_airspeed_mps"]]},
                    "航点上空 80 m 半径的 DO_ORBIT，15 m/s 为机型校准配平空速；进圆不超过 60 s 加 120 s 驻留，跟踪与风漂移另加 40 m、垂向 12 m，两倍盘旋功率；到期前由 collector 强制重新请求。"),
                "hold:mc-here": assumed({
                    "mode": "mc", "steps": [3], "entry": mc_entry, "max_entry_speed_mps": 12,
                    "padding_ne_m": 20, "padding_alt_m": 5, "duration_s": 120, "peak_power_w": motion_power,
                    "dynamics": dynamics},
                    "MC 原地 AUTO.LOITER：8 m/s 按 2 m/s² 制动约 16 m，取 20 m 水平、5 m 垂向余量，驻留 120 s，机型最高功率。"),
            },
        },
    }


def generate_long_range(*, mode, world, image, profile_path):
    """Generate the single-waypoint long-range SITL envelope template."""
    document = generate(mode=mode, world=world, image=image, profile_path=profile_path)
    document["scope"]["base_mission_sha256"] = LONG_RANGE_BASE_SHA
    document["scope"]["scenarios"] = LONG_RANGE_SCOPES
    document["assumed_sim_envelope"] = {
        "basis": BASIS, "scope": "SITL-only", "max_distance_from_home_m": LONG_RANGE_MAX_DISTANCE_M,
    }
    home_z, cruise_z = 318.23, 390.78
    outbound = [2450.0, 2450.0, cruise_z]
    transition_end = [2566.68, 2566.68, cruise_z]
    document["suffixes"] = {"1": assumed({
        "entry": [20, 2500, 20, 2500, cruise_z - 10, cruise_z + 10],
        "max_entry_speed_mps": 27.0,
        "legs": [
            {"phase": "fw", "end": outbound, "padding_ne_m": 19, "padding_alt_m": 10,
             "duration_s": 260, "peak_power_w": 344.0},
            {"phase": "transition", "end": transition_end, "padding_ne_m": 30, "padding_alt_m": 12,
             "duration_s": 20.0, "peak_power_w": 750.0},
            {"phase": "mc", "end": [45.0, 0.0, cruise_z], "padding_ne_m": 30, "padding_alt_m": 12,
             "duration_s": 470, "peak_power_w": 750.0},
            {"phase": "mc", "end": [0.0, 0.0, cruise_z], "padding_ne_m": 8, "padding_alt_m": 10,
             "duration_s": 18, "peak_power_w": 750.0},
            {"phase": "landing", "end": [0.0, 0.0, home_z], "padding_ne_m": 5, "padding_alt_m": 8,
             "duration_s": 85, "peak_power_w": 750.0},
        ],
        "dynamics": {"max_bank_deg": 35.0, "max_climb_mps": 3.0, "max_descent_mps": 2.0,
                     "max_acceleration_mps2": 2.0, "max_angular_rate_dps": 60.0},
        "airspeed": [12.0, 18.0],
        "failure_revalidation_enforced": True,
    }, "单航点东北远标约 3.5 km 航线，从 FW 段到返航落地按 3.5 km 航段、过渡延伸与保守 MC 返航时间计；仅 SITL assumed，未获准用于真机。")}
    return document


def generate_corridor(*, mode, world, image, profile_path):
    """Generate the SITL-only template pinned to the nominal Iowa dogleg."""
    document = generate_long_range(mode=mode, world=world, image=image, profile_path=profile_path)
    document["scope"]["base_mission_sha256"] = CORRIDOR_BASE_SHA
    document["scope"]["scenarios"] = CORRIDOR_SCOPES
    document["assumed_sim_corridor"] = {
        "basis": BASIS,
        "scope": "SITL-only",
        "schema": CORRIDOR_SCHEMA,
        "max_fw_legs": 4,
        "slice_m": 100.0,
        "standoff_m": CORRIDOR_STANDOFF_M,
        # D2: design value only; measured standoff statistics are pending, default off.
        "standoff_gate_enabled": CORRIDOR_STANDOFF_GATE_ENABLED,
        "turn_pad_rule": CORRIDOR_TURN_PAD_RULE,
        "fw_tracking_m": 19.0,
        "fw_leg_peak_power_w": CORRIDOR_FW_LEG_PEAK_POWER_W,
        "mc_peak_power_w": 750.0,
        "min_ground_speed_mps": 12.0,
        "wind_sigma_mps": 2.0,
        "max_sweep_legs": 384,
    }
    document["assumed_sim_corridor_justification"] = {
        "fw_leg_peak_power_w": CORRIDOR_FW_LEG_POWER_JUSTIFICATION,
    }
    return document


def generate_mission_first(*, mode, world, image, profile_path):
    """Generate the separate versioned corridor template that can issue one SITL policy."""
    document = generate_corridor(mode=mode, world=world, image=image, profile_path=profile_path)
    document["mission_first"] = {
        "basis": BASIS, "scope": "SITL-only", "schema": MISSION_FIRST_SCHEMA,
        "profile_id": MISSION_FIRST_PROFILE_ID,
        "continue_gaps": list(MISSION_FIRST_CONTINUE_GAPS),
    }
    return document


def generate_retask_event(*, mode, world, image, profile_path, retask_variant=None):
    """Separate C1 dogleg scope with one fault-only FW boundary offer."""
    document = generate_mission_first(mode=mode, world=world, image=image, profile_path=profile_path)
    from dataclasses import asdict

    from multidetect.sim_teacher.x1_scenario import load_schedule

    pins = retask_event_pins(retask_variant)
    schedule = Path(__file__).resolve().parents[1] / pins.schedule
    if hashlib.sha256(schedule.read_bytes()).hexdigest() != pins.schedule_sha256:
        raise ValueError("ASSUMED_SIM retask schedule SHA-256 mismatch")
    if retask_variant in _RETASK_PAD_HOLD_S:
        document["scope"]["pad_hold_s"] = _RETASK_PAD_HOLD_S[retask_variant]
    document["scope"]["base_mission_sha256"] = RETASK_EVENT_BASE_SHA256
    document["scope"]["scenarios"] = {"target_found": pins.motion_sha256}
    document["scope"]["retask_event_faults"] = [asdict(fault) for fault in load_schedule(schedule)]
    document["mission_first"]["profile_id"] = RETASK_EVENT_PROFILE_ID
    document["landing_pad"] = assumed(
        {"radius_m": 40.0, "elevation_error_m": document["landing_pad"]["value"]["elevation_error_m"]},
        "独立 retask 格在同一 DEM 和障碍清单上验证 home 圆盘及包围盒。现场仍校验同帧接触覆盖。")
    # Reserve only the existing 28 m sampling boundary around the last FW
    # waypoint. The slot still requires the independent corridor, speed,
    # airspeed, live sweep and installation checks.
    boundary = {**document["suffixes"]["1"]["value"],
                "entry": [-28.0, 28.0, -28.0, 28.0, 395.0, 402.0],
                "max_entry_speed_mps": document["airborne_retask"]["value"]["max_ground_speed_mps"],
                "legs": generate(mode=mode, world=world, image=image,
                                 profile_path=profile_path)["suffixes"]["2"]["value"]["legs"]}
    document["suffixes"]["2"] = assumed(
        boundary, "仅供 dogleg 最后 FW 航点的接续入口。改派路径由同帧姿态与位置、DEM、障碍及 home 盘另算。")
    return document


MC_PHASE_PROFILE_SAFETY_FACTOR = 1.5


def generate_mission_first_mc_battery(*, mode, world, image, profile_path,
                                      profile_id=MC_BATTERY_PROFILE_ID, phase_safety_factor=None):
    """Independent event-only template for the Iowa MC yard out-and-back."""
    doc = generate(mode=mode, world=world, image=image, profile_path=profile_path)
    scope = MC_BATTERY_SCOPES[profile_id]
    doc["scope"]["base_mission_sha256"] = scope.base_sha256
    doc["scope"]["scenarios"] = {scope.case_id: scope.motion_sha256}
    doc["mc_battery"] = dict(
        scenario_id=WORLD, scenario_sha256=MC_BATTERY_SCENARIO_SHA,
        runtime_sha256=MISSION_FIRST_RUNTIME_SHA256, truth_sha256=MC_BATTERY_TRUTH_SHA,
        site_profile_sha256=MC_BATTERY_SITE_SHA, seed=MC_BATTERY_SEED,
        package_sha256=scope.package_sha256, schedule_sha256=scope.schedule_sha256,
        px4_profile=MC_BATTERY_PX4_PROFILE, home_ne_amsl_m=[0.0, 0.0, 318.23],
    )
    if profile_id in MC_RETURN_57_PROFILES:
        short = profile_id in MC_SHORT_RETURN_PROFILES
        doc["mc_battery"].update(at_ms=scope.at_ms, duration_ms=scope.duration_ms)
        doc["mc_continue_speed"] = assumed({
            "entry_radius_m": [25, 30] if short else [20, 30],
            "entry_height_above_home_m": [70, 72] if short else [83, 85],
            "entry_speed_upper_mps": 5, "wind_upper_mps": 0,
            "setpoint_limit_mps": 5.5, "tracking_and_inter_sample_margin_mps": 0.5,
            "ground_speed_upper_mps": 6.0, "reposition_speed_mps": 5.0,
            "min_progress_mps": 5, "max_capture_s": 5, "physics_step_ms": 4,
            "fault_floor_persists_to_boot_exit": True,
        }, "仅限已 ACK 的纯 MC 后缀。假设固定控制器、零风下各相实际地速至多比 5.5 m/s 设定限幅高 0.5 m/s，含瞬态及已钉世界的 4 ms 锁步采样间隙。保持 5 m/s 进度和 5 s 捕获须经 SITL 复核。")
        if profile_id == MC_INSIDE_RETURN_PROFILE:
            limits = doc["mc_continue_speed"]["value"]
            limits.update(entry_radius_m=[0, 8], entry_speed_upper_mps=2)
            doc["mc_continue_speed"]["justification"] += (
                " 圆内格在已起飞的 home 悬停段注入；首票须在原航点 ACK 后以本帧速度、位置和进度取证。"
            )
        doc["px4_native_parameters"]["value"].update(
            MPC_XY_VEL_MAX=5.5, MPC_ACC_HOR=3.0, MPC_ACC_HOR_MAX=5.0,
            MPC_JERK_AUTO=4.0, MPC_TILTMAX_AIR=45.0,
        )
    if profile_id != MC_BATTERY_PROFILE_ID:
        factor = MC_PHASE_PROFILE_SAFETY_FACTOR if phase_safety_factor is None else phase_safety_factor
        if type(factor) not in (int, float) or not 1 <= factor <= 3:
            raise ValueError("MC phase safety factor must be in [1, 3]")
        doc["mc_phase_caps"] = {"profile_safety_factor": factor}
        doc["px4_native_parameters"]["value"].update(
            MPC_LAND_ALT1=10.0, MPC_LAND_ALT3=1.0, MPC_LAND_CRWL=0.3,
        )
        pct = MC_BATTERY_FAULT_PCT[profile_id]
        battery = doc["battery"]
        battery["value"]["fault_floor_pct"] = pct
        battery["justification"] = battery["justification"].replace("1 s/17%", f"1 s/{pct}%")
    elif phase_safety_factor is not None:
        raise ValueError("MC phase safety factor is only available for the independent fault variants")
    doc.pop("airborne_retask")
    # No calibrated continue sweep for either MC leg. An empty set is not clearance.
    doc["suffixes"] = {}
    rtl = doc["native"]["return"]["3"]["value"]
    rtl["entry"] = [-24, 344, -24, 24, scope.transit_amsl_m - 10, scope.transit_amsl_m + 10]
    if profile_id == MC_LONG_RETURN_PROFILE:
        # The estimate's swept padding must also fit a northeast entry.
        rtl["entry"][:4] = [-55, 344, -55, 55]
    rtl["legs"] = [dict(rtl["legs"][1], padding_ne_m=30, padding_alt_m=12, duration_s=130),
                   rtl["legs"][-1]]
    doc["native"] = {"return": {"3": assumed(rtl, "沿用 Iowa MC 保守的 130 s 返航与 85 s 下降预算；仅在同帧参数、位置、风界和扫掠均通过时可用。")},
                     "land-now": doc["native"]["land-now"]}
    # No planned climb in the MC RTL model; the configured height is below the transit plane.
    if profile_id != MC_BATTERY_PROFILE_ID:
        # Anchored to the common transit plane of the pinned compiled MC steps.
        rtl["legs"][0]["end"] = [0.0, 0.0, scope.transit_amsl_m]
        doc["native"]["return"]["3"]["justification"] = (
            "SITL 静态扫掠沿用 130 s 返航和 85 s 下降。能量与时长由同帧分相 envelope 独立计算。"
        )
        doc["native"]["land-now"]["3"]["justification"] = (
            "AUTO.LAND 仅在 home 着陆圆内可用，沿用 5 m 跟踪余量与 85 s 静态扫掠。"
            "同帧分相 envelope 独立计算下降与触地的能量和时长。"
        )
    doc["px4_native_parameters"]["value"]["RTL_RETURN_ALT"] = IOWA_RTL_DESCEND_ALT_M
    if profile_id in MC_SHORT_RETURN_PROFILES:
        # The same 73 m descend parameter is capped by the actual return plane.
        doc["px4_native_parameters"]["value"]["RTL_RETURN_ALT"] = 60
        doc["px4_native_parameters"]["justification"] += (
            " 短返航格 RTL_RETURN_ALT=60 m，入口下界高于它，仍需逐帧读回与无爬升证明。"
        )
        rtl["entry"] = [-55, 55, -55, 55, scope.transit_amsl_m - 10, scope.transit_amsl_m + 10]
        rtl["legs"][0].update(duration_s=22, peak_power_w=1329.0)
        rtl["legs"][1].update(duration_s=67, peak_power_w=1249.0)
        doc["native"]["return"]["3"]["justification"] = (
            "短返航静态扫掠分配 22 s 捕获与平移、67 s 下降与触地，按分相重放峰值及机载负载计价。"
            "wire 能量与时长仍由同帧分相 envelope 独立计算。"
        )
    doc["mission_first"] = {
        "basis": BASIS, "scope": "SITL-only", "schema": MISSION_FIRST_SCHEMA,
        "profile_id": profile_id, "continue_gaps": list(MISSION_FIRST_CONTINUE_GAPS),
    }
    return doc


def generate_electrical_counter_bounds(*, mode, world, image, profile_path, profile_id):
    """Generate a companion for review without changing the pinned MC template."""
    from multidetect.sim_teacher.x1_sitl_electrical_counter import manifest

    if profile_id not in MC_RETURN_57_PROFILES:
        raise ValueError("electrical counters require a pinned 57% return profile")
    # Reuse the usual exact world, image and airframe checks.
    generate_mission_first_mc_battery(mode=mode, world=world, image=image,
                                      profile_path=profile_path, profile_id=profile_id)
    scope = MC_BATTERY_SCOPES[profile_id]
    return manifest(template_sha256=scope.template_sha256, scope_sha256=scope.motion_sha256,
                    schedule_sha256=scope.schedule_sha256, image_id=IMAGE_ID, profile_id=profile_id)


def load_electrical_counter_bounds(path, *, profile_id=MC_LONG_RETURN_PROFILE):
    from multidetect.sim_teacher.x1_sitl_electrical_counter import load_bounds

    return load_bounds(path, generate_electrical_counter_bounds(
        mode="sim", world=WORLD, image=IMAGE,
        profile_path=Path(__file__).resolve().parents[1] / "configs/airframes/delta_tailsitter_gimbal.json",
        profile_id=profile_id,
    ))


def mission_first_policy_section(raw, *, profile_id=MISSION_FIRST_PROFILE_ID):
    """Validate the versioned policy fragment with an exact key set and values."""
    value = raw.get("mission_first") if isinstance(raw, Mapping) else None
    if not isinstance(value, Mapping) or set(value) != MISSION_FIRST_KEYS:
        raise ValueError("ASSUMED_SIM mission-first section has unexpected fields")
    if (value["basis"] != BASIS or value["scope"] != "SITL-only"
            or value["schema"] != MISSION_FIRST_SCHEMA
            or value["profile_id"] != profile_id
            or value["continue_gaps"] != list(MISSION_FIRST_CONTINUE_GAPS)):
        raise ValueError("ASSUMED_SIM mission-first policy version or values mismatch")
    return value


def main():
    from scripts import x1_phase_cell_scope as phase_cell

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--world", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--profile", type=Path, default=Path("configs/airframes/delta_tailsitter_gimbal.json"))
    parser.add_argument("--variant", default="iowa",
                        choices=("iowa", "longrange", "corridor", "mission-first", "mission-first-mc-battery",
                                 *phase_cell.PROFILES.values(),
                                 RETASK_EVENT_PROFILE_ID,
                                 *(key for key in MC_BATTERY_SCOPES if key != MC_BATTERY_PROFILE_ID)))
    parser.add_argument("--retask-variant", choices=RETASK_EVENT_VARIANTS, metavar="NN")
    parser.add_argument("--mc-phase-safety-factor", type=float)
    parser.add_argument("--electrical-counter-bounds", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        generators = {"iowa": generate, "longrange": generate_long_range, "corridor": generate_corridor,
                 "mission-first": generate_mission_first, RETASK_EVENT_PROFILE_ID: generate_retask_event,
                 "mission-first-mc-battery": generate_mission_first_mc_battery}
        options = dict(mode=args.mode, world=args.world, image=args.image, profile_path=args.profile)
        if args.retask_variant is not None:
            if (args.variant != RETASK_EVENT_PROFILE_ID or args.electrical_counter_bounds
                    or args.mc_phase_safety_factor is not None):
                raise ValueError("--retask-variant requires the evidence-follow-event-v2 bounds generator")
            options["retask_variant"] = args.retask_variant
        if args.variant in phase_cell.PROFILES.values():
            if args.mc_phase_safety_factor is not None:
                raise ValueError("phase-cell collection requires the pinned phase settings")
            scenario_id = next(key for key, profile in phase_cell.PROFILES.items() if profile == args.variant)
            document = phase_cell.generate(**options, scenario_id=scenario_id)
            if args.electrical_counter_bounds:
                document = phase_cell.generate_counter(document)
        elif args.electrical_counter_bounds:
            if args.mc_phase_safety_factor is not None:
                raise ValueError("electrical counter companion requires the pinned phase settings")
            document = generate_electrical_counter_bounds(**options, profile_id=args.variant)
        elif args.variant in MC_BATTERY_SCOPES:
            document = generate_mission_first_mc_battery(
                **options, profile_id=args.variant, phase_safety_factor=args.mc_phase_safety_factor,
            )
        else:
            if args.mc_phase_safety_factor is not None:
                raise ValueError("MC phase safety factor is only available for the independent fault variants")
            document = generators[args.variant](**options)
    except ValueError as exc:
        parser.error(str(exc))
    args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
