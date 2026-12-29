#!/usr/bin/env python3
"""Patch a fresh UniXNU-sheng checkout for macOS dual-boot on a GPT 'unixnu' partition.

Minimal changes:
  * drivers/ShengUfs/RootLayout.h: GPT partition name "userdata" -> "unixnu".
  * board.toml: [userdata] first_lba/last_lba -> the new unixnu partition geometry
    (same arithmetic as UniXNU/scripts/dual_sys/gpt.py split), data_gib ->
    the selected Data seed size, keeping default macOS kernel_args (including
    aks-data-identity=1, aks-keybag=1, and native Touch ID lock screen).
  * package/ShengBattmgr.h, package/ShengBattmgr.c, package/ShengChargeAuth.c:
    OS4.0.4.0.XNXCNXM battmgr property ID +1 shift (UniXNU-sheng#259):
    0xe4u -> 0xe5u, 0xa5 -> 0xa6, 0xa6 -> 0xa7, 0xa7 -> 0xa8.
  * drivers/QcomIris/{kernel/VtHost.cpp,kernel/VtHevcCapabilities.h,
    src/IrisSession.c,tests/session_host.c}:
    Backport UniXNU/QcomIris#4 (3944d59434), UniXNU/QcomIris#6 (1e8b549dd2),
    and UniXNU/QcomIris#8 (HEVC Main/Main 10 VideoToolbox dcap capabilities),
    each idempotently skipped if already present upstream.
  * package/WifiNet.cpp:
    Emit APPLE80211_M_SCAN_CACHE_UPDATED (kEvScanCacheUpdated = 15) if missing
    upstream (idempotently skipped on v1.1.0+).
  * package/ButtonProbe.cpp:
    Backport UniXNU-sheng#373 (check live backlight BL_EN gating so power key
    wakes an already-dark panel instead of re-entering sleep; idempotently
    skipped if already present upstream).

The [userdata] section name is intentionally kept so the current UniXNU build
scripts work unchanged; only the partition name used by the XNU driver and the
LBA/capacity values are changed.  Run on a fresh checkout; the script refuses
to guess if the expected upstream layout is missing.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import tomllib

MIB = 1 << 20
GIB = 1 << 30
ROOT_RESERVE_GIB = 20
MIN_PARTITION_GIB = 64
MIN_DATA_GIB = 8
MAX_KERNEL_ARGS_BYTES = 1000

MACOS_PROFILE = "macos-27.3-26C5035r"
MACOS_PAYLOAD_SECTION = ("os_overrides", MACOS_PROFILE, "payload")

OS4_BATTMGR_PATCHES: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "package/ShengBattmgr.h",
        (
            (
                "#define SHENG_BATTMGR_KEYBOARD_PLUGIN 0xe4u",
                "#define SHENG_BATTMGR_KEYBOARD_PLUGIN 0xe5u",
            ),
        ),
    ),
    (
        "package/ShengBattmgr.c",
        (
            (
                "[BmGauge2Remaining] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa6, 0},",
                "[BmGauge2Remaining] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa7, 0},",
            ),
            (
                "[BmGauge2Full] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa7, 0},",
                "[BmGauge2Full] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa8, 0},",
            ),
            (
                "[BmSlaveAuthentic] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa5, 1},",
                "[BmSlaveAuthentic] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa6, 1},",
            ),
        ),
    ),
    (
        "package/ShengChargeAuth.c",
        (
            (
                "SlaveAuthentic = 0xa5,",
                "SlaveAuthentic = 0xa6,",
            ),
        ),
    ),
)

QCOM_IRIS_VTHOST_PATH = "drivers/QcomIris/kernel/VtHost.cpp"
QCOM_IRIS_HEVC_CAP_PATH = "drivers/QcomIris/kernel/VtHevcCapabilities.h"
QCOM_IRIS_SESSION_PATH = "drivers/QcomIris/src/IrisSession.c"
QCOM_IRIS_SESSION_TEST_PATH = "drivers/QcomIris/tests/session_host.c"

QCOM_IRIS_HEVC_CAP_CONTENT = """\
// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once

#include "VtWire.h"

namespace vtwire {

// The decoder list selects the implementation. AVFoundation separately queries
// HEVC profiles through dcap before opening a decompression session.
inline void hevcCapabilities(Writer &w, const Header &h, Plist &p) {
    // Main and Main 10, through level 5.0 (general_level_idc 150, UHD at 30 fps).
    const int profiles[] = {p.integer(1), p.integer(2)};
    const int names[] = {p.string("1"), p.string("2")};
    const int keys[] = {p.string("VTIsHardwareAccelerated"), p.string("VTMaxDecodeLevel"), p.string("VTMaxPlaybackLevel")};
    const int values[] = {p.boolean(true), p.integer(150), p.integer(150)};
    const int limits = p.dict(keys, values, 3);
    const int details[] = {limits, limits};
    const int fields[] = {p.string("VTSupportedProfiles"), p.string("VTPerProfileSupport")};
    const int data[] = {p.array(profiles, 2), p.dict(names, details, 2)};
    w.header(h.type, FlagReply, h.uuid, h.request);
    w.s32(cc(",err"), 0);
    w.plist(cc(",dca"), p, p.dict(fields, data, 2));
}

} // namespace vtwire
"""

QCOM_IRIS_PR8_VTHOST_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        '#include "VtWire.h"\n#include "IrisMedia.h"',
        '#include "VtWire.h"\n#include "VtHevcCapabilities.h"\n#include "IrisMedia.h"',
    ),
    (
        "    return offered != 0;\n"
        "}\n"
        "\n"
        "void decoderList(Client *c, const Header &h) {",
        "    return offered != 0;\n"
        "}\n"
        "\n"
        "void decoderCapabilities(Client *c, const Header &h, const uint8_t *m, uint32_t n) {\n"
        "    int32_t codec = 0;\n"
        "    if (!(h.flags & FlagRequest)) return;\n"
        '    if (!paramS32(m, n, cc(",cod"), codec) || codec != int32_t(cc("hvc1")) ||\n'
        "        !hevcOffered() || decoderDevice() == ~0u) {\n"
        "        replyStatus(c, h, -12900);\n"
        "        return;\n"
        "    }\n"
        "    Plist *p = new Plist();\n"
        "    uint8_t *buffer = static_cast<uint8_t *>(IOMallocZero(1024));\n"
        "    Writer w(buffer, 1024);\n"
        "    if (p && buffer) hevcCapabilities(w, h, *p);\n"
        "    if (p && buffer && w.ok()) sendToGuest(c, w, buffer);\n"
        "    else replyStatus(c, h, -12904);\n"
        "    delete p;\n"
        "    if (buffer) IOFree(buffer, 1024);\n"
        "}\n"
        "\n"
        "void decoderList(Client *c, const Header &h) {",
    ),
    (
        '    case cc("decs"): decoderList(c, h); break;',
        '    case cc("decs"): decoderList(c, h); break;\n'
        '    case cc("dcap"): decoderCapabilities(c, h, m, n); break;',
    ),
)

BUTTON_PROBE_PATH = "package/ButtonProbe.cpp"
BUTTON_PROBE_PR373_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "extern volatile uint32_t native_legacy_panel_off __attribute__((weak_import));",
        "extern volatile uint32_t native_legacy_panel_off __attribute__((weak_import));\n"
        "extern volatile uint32_t native_backlight_bl_en[6] __attribute__((weak_import));",
    ),
    (
        "    return mask;\n"
        "}\n"
        "\n"
        "bool setup() {",
        "    return mask;\n"
        "}\n"
        "\n"
        "#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n"
        "// native_legacy_panel_off only tracks the compositor's latest blank intent. After WindowServer disables the display,\n"
        "// lock-screen UI swaps can still be submitted and clear it back to 0 while the panel stays dark, so a power press\n"
        "// would be mistaken for a locked-with-panel-on press, swallowed, and turned into another sleepSystem(). Check the\n"
        "// live backlight BL_EN gate too, and only when BL_EN gating is enabled: the 0% slider remains enabled at a dim DBV,\n"
        "// so mask 0 means display-off/sleep (or lid closed), not brightness zero.\n"
        "bool displayAlreadyDark() {\n"
        "    if (&native_legacy_panel_off && __atomic_load_n(&native_legacy_panel_off, __ATOMIC_ACQUIRE) != 0u) return true;\n"
        "    if (&native_backlight_bl_en && __atomic_load_n(&native_backlight_bl_en[0], __ATOMIC_ACQUIRE) != 0u &&\n"
        "        __atomic_load_n(&native_backlight_bl_en[5], __ATOMIC_ACQUIRE) == 0u) return true;\n"
        "    return false;\n"
        "}\n"
        "#endif\n"
        "\n"
        "bool setup() {",
    ),
    (
        "    bool physicalPowerDown = false;\n"
        "    bool lockScreenPowerSleep = false;\n"
        "#endif",
        "    bool physicalPowerDown = false;\n"
        "    bool lockScreenPowerSleep = false;\n"
        "    bool powerKeyWakesDisplay = false;\n"
        "#endif",
    ),
    (
        "            powerHoldUntil = 0;\n"
        "            lockScreenPowerSleep = false;\n"
        "#endif",
        "            powerHoldUntil = 0;\n"
        "            lockScreenPowerSleep = false;\n"
        "            powerKeyWakesDisplay = false;\n"
        "#endif",
    ),
    (
        "            if (physicalPowerPressed) {\n"
        "                const bool panelOff = &native_legacy_panel_off &&\n"
        "                                      __atomic_load_n(&native_legacy_panel_off, __ATOMIC_ACQUIRE) != 0u;\n"
        "                if (!panelOff) {\n"
        "                    bool locked = false;\n"
        "                    if (&native_aks_keybag_locked_fast) locked = native_aks_keybag_locked_fast() != 0;\n"
        "                    else if (&native_aks_query_keybag_state) native_aks_query_keybag_state(nullptr, &locked, nullptr, nullptr);\n"
        "                    if (locked) lockScreenPowerSleep = true;\n"
        "                }\n"
        "            }\n"
        "            if (lockScreenPowerSleep) mask &= ~kReportPower;\n"
        "            if (physicalPowerReleased && lockScreenPowerSleep) {\n"
        "                lockScreenPowerSleep = false;\n"
        "                if (IOPMrootDomain *root = IOService::getPMRootDomain()) (void)root->sleepSystem();\n"
        "            }",
        "            if (physicalPowerPressed) {\n"
        "                if (displayAlreadyDark()) {\n"
        "                    // The panel is already off: this press must wake the display, never enter another sleep.\n"
        "                    powerKeyWakesDisplay = true;\n"
        '                    if (IOPMrootDomain *root = IOService::getPMRootDomain()) root->requestUserActive(root, "sheng power key");\n'
        "                } else {\n"
        "                    bool locked = false;\n"
        "                    if (&native_aks_keybag_locked_fast) locked = native_aks_keybag_locked_fast() != 0;\n"
        "                    else if (&native_aks_query_keybag_state) native_aks_query_keybag_state(nullptr, &locked, nullptr, nullptr);\n"
        "                    if (locked) lockScreenPowerSleep = true;\n"
        "                }\n"
        "            }\n"
        "            if (lockScreenPowerSleep || powerKeyWakesDisplay) mask &= ~kReportPower;\n"
        "            if (physicalPowerReleased) {\n"
        "                if (lockScreenPowerSleep) {\n"
        "                    lockScreenPowerSleep = false;\n"
        "                    if (IOPMrootDomain *root = IOService::getPMRootDomain()) (void)root->sleepSystem();\n"
        "                }\n"
        "                powerKeyWakesDisplay = false;\n"
        "            }",
    ),
)

QCOM_IRIS_VTHOST_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "// IOSurface.framework's selectors (IOSurfaceRootUserClient, iPadOS 27 / macOS 27).\n"
        "enum : uint32_t { SurfaceRelease = 1, SurfaceLookup = 4, SurfaceLookupFromPort = 0x22, SurfaceCreatePort = 0x23 };",
        "// IOSurface.framework's selectors & traps (IOSurfaceRootUserClient, iPadOS 27 / macOS 27).\n"
        "enum : uint32_t { SurfaceRelease = 1, SurfaceLookup = 4, SurfaceLookupFromPort = 0x22, SurfaceCreatePort = 0x23,\n"
        "                  SurfaceTrapRelease = 4, SurfaceTrapDestroyMap = 5 };",
    ),
    (
        "void releaseSurface(IOUserClient *client, uint32_t id) {\n"
        "    const uint64_t input = id;\n"
        "    if (client && id) {\n"
        "        const IOReturn r = surfaceMethod(client, SurfaceRelease, &input, 1, nullptr, 0, nullptr, 0);\n"
        "        if (r != kIOReturnSuccess) failed(43, r);\n"
        "    }\n"
        "}",
        "#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n"
        "IOReturn surfaceTrap(IOUserClient *client, uint32_t index, uint32_t id) {\n"
        "    IOService *target = nullptr;\n"
        "    IOExternalTrap *trap = client ? client->getTargetAndTrapForIndex(&target, index) : nullptr;\n"
        "    if (!trap || !target || !trap->func) return kIOReturnUnsupported;\n"
        "    IOTrap func = trap->func;\n"
        "    return (target->*func)(reinterpret_cast<void *>(uintptr_t(id)), nullptr, nullptr, nullptr, nullptr, nullptr);\n"
        "}\n"
        "#endif\n"
        "\n"
        "void releaseSurface(IOUserClient *client, uint32_t id) {\n"
        "    if (client && id) {\n"
        "#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n"
        "        // Matches macOS 27 IOSurfaceClientRelease: IOConnectTrap1(4, id) then IOConnectTrap1(5, id).\n"
        "        IOReturn r = surfaceTrap(client, SurfaceTrapRelease, id);\n"
        "        if (r == kIOReturnSuccess) r = surfaceTrap(client, SurfaceTrapDestroyMap, id);\n"
        "#else\n"
        "        const uint64_t input = id;\n"
        "        const IOReturn r = surfaceMethod(client, SurfaceRelease, &input, 1, nullptr, 0, nullptr, 0);\n"
        "#endif\n"
        "        if (r != kIOReturnSuccess) failed(43, r);\n"
        "    }\n"
        "}",
    ),
    (
        "        if (obuType == 1u) return true;   // OBU_SEQUENCE_HEADER\n"
        "        if (!hasSize) return false;\n"
        "        uint64_t obuSize = 0;\n"
        "        bool done = false;\n"
        "        for (unsigned k = 0; k < 5 && off < size; ++k) {\n"
        "            const uint8_t b = p[off++];\n"
        "            obuSize |= uint64_t(b & 0x7fu) << (7u * k);\n"
        "            if ((b & 0x80u) == 0) { done = true; break; }\n"
        "        }\n"
        "        if (!done || obuSize > uint64_t(size - off)) return false;\n"
        "        off += uint32_t(obuSize);\n"
        "    }\n"
        "    return false;\n"
        "}",
        "        if (obuType == 1u) return true;   // OBU_SEQUENCE_HEADER\n"
        "        if (obuType == 3u || obuType == 6u) return false;   // frame header / frame precedes no seq header\n"
        "        if (!hasSize) return false;\n"
        "        uint64_t obuSize = 0;\n"
        "        bool done = false;\n"
        "        for (unsigned k = 0; k < 5 && off < size; ++k) {\n"
        "            const uint8_t b = p[off++];\n"
        "            obuSize |= uint64_t(b & 0x7fu) << (7u * k);\n"
        "            if ((b & 0x80u) == 0) { done = true; break; }\n"
        "        }\n"
        "        if (!done || obuSize > uint64_t(size - off)) return false;\n"
        "        off += uint32_t(obuSize);\n"
        "    }\n"
        "    return false;\n"
        "}\n"
        "\n"
        "// If an AV1 sample begins with an OBU_TEMPORAL_DELIMITER (type 2), return its byte length so\n"
        "// av1C configOBU can be inserted immediately after it (preserving canonical TU ordering).\n"
        "uint32_t av1LeadingTdLength(const uint8_t *p, uint32_t size) {\n"
        "    if (size < 2u || (p[0] & 0x80u) || ((p[0] >> 3) & 0x0fu) != 2u) return 0;\n"
        "    uint32_t off = 1u;\n"
        "    if (p[0] & 0x04u) {\n"
        "        if (off >= size) return 0;\n"
        "        ++off;\n"
        "    }\n"
        "    if ((p[0] & 0x02u) == 0u) return 0;\n"
        "    uint64_t obuSize = 0;\n"
        "    bool done = false;\n"
        "    for (unsigned k = 0; k < 5 && off < size; ++k) {\n"
        "        const uint8_t b = p[off++];\n"
        "        obuSize |= uint64_t(b & 0x7fu) << (7u * k);\n"
        "        if ((b & 0x80u) == 0u) { done = true; break; }\n"
        "    }\n"
        "    if (!done || obuSize > uint64_t(size - off)) return 0;\n"
        "    return off + uint32_t(obuSize);\n"
        "}",
    ),
    (
        "    const uint8_t start[4] = {0, 0, 0, 1};\n"
        "    if (!s->parametersSent) {\n"
        "        const bool skipDupSeq = s->codec == cc(\"av01\") && s->parameterSetsSize &&\n"
        "                                av1HasSequenceHeader(sdat.body, sdat.size);\n"
        "        if (s->parameterSetsSize && !skipDupSeq) {\n"
        "            memcpy(bytes, s->parameterSets, s->parameterSetsSize);\n"
        "            at = s->parameterSetsSize;\n"
        "        }\n"
        "        s->parametersSent = true;\n"
        "    }\n"
        "    const uint32_t prefix = at;\n"
        "    const uint8_t *p = sdat.body, *end = sdat.body + sdat.size;\n"
        "    // The temporal layer of the frame's first VCL NAL unit (HEVC types 0-31; nuh_temporal_id_plus1 the low 3 bits of byte 2).\n"
        "    uint8_t tid = 0;\n"
        "    bool vcl = !hevcSession(s);\n"
        "    if (s->nalLength == 0) {\n"
        "        if (at + sdat.size <= capacity) {\n"
        "            memcpy(bytes + at, sdat.body, sdat.size);\n"
        "            at += sdat.size;\n"
        "        } else failed(7, int32_t(sdat.size));",
        "    const uint8_t start[4] = {0, 0, 0, 1};\n"
        "    uint32_t bodyOff = 0;\n"
        "    if (!s->parametersSent) {\n"
        "        const bool isAv1 = s->codec == cc(\"av01\");\n"
        "        const bool skipDupSeq = isAv1 && s->parameterSetsSize &&\n"
        "                                av1HasSequenceHeader(sdat.body, sdat.size);\n"
        "        if (s->parameterSetsSize && !skipDupSeq) {\n"
        "            const uint32_t tdLen = isAv1 ? av1LeadingTdLength(sdat.body, sdat.size) : 0;\n"
        "            if (tdLen && tdLen <= capacity) {\n"
        "                memcpy(bytes, sdat.body, tdLen);\n"
        "                at = tdLen;\n"
        "                bodyOff = tdLen;\n"
        "            }\n"
        "            if (at + s->parameterSetsSize <= capacity) {\n"
        "                memcpy(bytes + at, s->parameterSets, s->parameterSetsSize);\n"
        "                at += s->parameterSetsSize;\n"
        "            }\n"
        "        }\n"
        "        s->parametersSent = true;\n"
        "    }\n"
        "    const uint32_t prefix = at;\n"
        "    const uint8_t *p = sdat.body + bodyOff, *end = sdat.body + sdat.size;\n"
        "    // The temporal layer of the frame's first VCL NAL unit (HEVC types 0-31; nuh_temporal_id_plus1 the low 3 bits of byte 2).\n"
        "    uint8_t tid = 0;\n"
        "    bool vcl = !hevcSession(s);\n"
        "    if (s->nalLength == 0) {\n"
        "        const uint32_t rem = sdat.size - bodyOff;\n"
        "        if (at + rem <= capacity) {\n"
        "            memcpy(bytes + at, sdat.body + bodyOff, rem);\n"
        "            at += rem;\n"
        "        } else failed(7, int32_t(rem));",
    ),
)

QCOM_IRIS_SESSION_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "    case HFI_PROP_AV1_FILM_GRAIN_PRESENT:\n"
        "        s->src_subcr.film_grain = cap_value(s, QcomIrisCapFilmGrain);\n"
        "        return property_u32(s, type, port_of(s, true), HFI_PAYLOAD_U32, s->src_subcr.film_grain);\n"
        "    case HFI_PROP_AV1_SUPER_BLOCK_ENABLED:\n"
        "        s->src_subcr.super_block = cap_value(s, QcomIrisCapSuperBlock);\n"
        "        return property_u32(s, type, port_of(s, true), HFI_PAYLOAD_U32, s->src_subcr.super_block);",
        "    case HFI_PROP_AV1_FILM_GRAIN_PRESENT:\n"
        "        s->src_subcr.film_grain = cap_value(s, QcomIrisCapFilmGrain);\n"
        "        return property_u32(s, type, port_of(s, true), HFI_PAYLOAD_U32_ENUM, s->src_subcr.film_grain);\n"
        "    case HFI_PROP_AV1_SUPER_BLOCK_ENABLED:\n"
        "        s->src_subcr.super_block = cap_value(s, QcomIrisCapSuperBlock);\n"
        "        return property_u32(s, type, port_of(s, true), HFI_PAYLOAD_U32_ENUM, s->src_subcr.super_block);",
    ),
    (
        "    case HFI_PROP_UBWC_STRIDE_SCANLINE: {\n"
        "        if (s->encoder || s->codec != QcomIrisCodecAv1) return 0;   /* AV1 decoder only */\n"
        "        const bool p010 = (s->caps[QcomIrisCapBitDepth].value == BIT_DEPTH_10);\n"
        "        uint32_t y_stride, y_scan, uv_stride, uv_scan;\n"
        "        if (p010) {\n"
        "            y_stride = ALIGN_UP(ALIGN_UP(s->dst_width, 192u) * 4u / 3u, 256u);\n"
        "            y_scan = ALIGN_UP(s->dst_height, 16u);\n"
        "            uv_stride = y_stride;\n"
        "            uv_scan = ALIGN_UP((s->dst_height + 1u) >> 1, 16u);\n"
        "        } else {\n"
        "            y_stride = ALIGN_UP(s->dst_width, 128u);\n"
        "            y_scan = ALIGN_UP(s->dst_height, 32u);\n"
        "            uv_stride = y_stride;\n"
        "            uv_scan = ALIGN_UP((s->dst_height + 1u) >> 1, 32u);\n"
        "        }\n"
        "        uint32_t payload[2] = {(y_stride << 16) | y_scan, (uv_stride << 16) | uv_scan};\n"
        "        return property(s, type, port, HFI_PAYLOAD_64_PACKED, payload, 8);\n"
        "    }",
        "    case HFI_PROP_UBWC_STRIDE_SCANLINE:\n"
        "        /* iris_hfi_gen2_set_ubwc_stride_scanline: only sent for compressed UBWC output formats (QC08C/QC10C, 4x u32\n"
        "         * HFI_PAYLOAD_U32_ARRAY including metadata planes). QcomIris outputs linear NV12/P010 only, so omit it. */\n"
        "        return 0;",
    ),
    (
        "static const uint32_t dec_sub_out_avc[] = {HFI_PROP_PICTURE_TYPE, HFI_PROP_CABAC_SESSION};\n"
        "static const uint32_t dec_sub_out_other[] = {HFI_PROP_PICTURE_TYPE};",
        "static const uint32_t dec_sub_out_avc[] = {HFI_PROP_PICTURE_TYPE, HFI_PROP_CABAC_SESSION};\n"
        "static const uint32_t dec_sub_out_av1[] = {HFI_PROP_PICTURE_TYPE, HFI_PROP_WORST_COMPRESSION_RATIO, HFI_PROP_WORST_COMPLEXITY_FACTOR};\n"
        "static const uint32_t dec_sub_out_other[] = {HFI_PROP_PICTURE_TYPE};",
    ),
    (
        "    if (input) {list = dec_sub_in; n = COUNT(dec_sub_in);}\n"
        "    else if (s->codec == QcomIrisCodecH264) {list = dec_sub_out_avc; n = COUNT(dec_sub_out_avc);}\n"
        "    else {list = dec_sub_out_other; n = COUNT(dec_sub_out_other);}",
        "    if (input) {list = dec_sub_in; n = COUNT(dec_sub_in);}\n"
        "    else if (s->codec == QcomIrisCodecH264) {list = dec_sub_out_avc; n = COUNT(dec_sub_out_avc);}\n"
        "    else if (s->codec == QcomIrisCodecAv1) {list = dec_sub_out_av1; n = COUNT(dec_sub_out_av1);}\n"
        "    else {list = dec_sub_out_other; n = COUNT(dec_sub_out_other);}",
    ),
)

QCOM_IRIS_SESSION_TEST_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "        assert(find(out_before, HFI_PROP_UBWC_STRIDE_SCANLINE, HFI_PORT_RAW) >= 0);",
        "        /* Linear NV12/P010 output must not send HFI_PROP_UBWC_STRIDE_SCANLINE. */\n"
        "        assert(find(out_before, HFI_PROP_UBWC_STRIDE_SCANLINE, HFI_PORT_RAW) < 0);",
    ),
)

QCOM_IRIS_PR6_VTHOST_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "void workerMain(void *argument, wait_result_t) {\n"
        "    Session *s = static_cast<Session *>(argument);\n"
        "    bool idle = false;\n"
        "    for (;;) {",
        "void workerMain(void *argument, wait_result_t) {\n"
        "    Session *s = static_cast<Session *>(argument);\n"
        "    bool idle = false;\n"
        "    uint64_t idleTicks;\n"
        "    nanoseconds_to_absolutetime(uint64_t(IdleCloseMs) * 1000000, &idleTicks);\n"
        "    for (;;) {",
    ),
    (
        "            // the host ran out (and the reference decoder refused the ninth). A session with every frame handed over after a dfin, or given\n"
        "            // none for IdleCloseMs, let its device session go. Only the first now: the player opens the next clip's session ahead,\n"
        "            // gives it its first frame (the clip's one sync sample) and nothing more for seconds -- closed then, it had nothing to\n"
        "            // start again from (11-04). Sessions left open are makeRoom's.\n"
        "            if (sessionQuiet(s) && s->finished && !s->pendingFrames) {\n"
        "                idle = true;\n"
        "                break;\n"
        "            }\n"
        "            AbsoluteTime deadline;\n"
        "            clock_interval_to_deadline(IdleCloseMs, kMillisecondScale, &deadline);",
        "            // the host ran out (and the reference decoder refused the ninth). A session with every frame handed over after a dfin,\n"
        "            // and no frame given for IdleCloseMs, lets its device session go. The player sends a dfin after every frame: closing\n"
        "            // at once let the device session go and made the next frame resume it and replay every frame since its sync sample\n"
        "            // again, up to MaxReplay where the replay was dropped (12-25). The player also opens the next clip's session ahead:\n"
        "            // a frame given, then nothing for seconds -- its replay keeps the sync sample, so it starts again from that (11-04).\n"
        "            // Sessions left open are makeRoom's.\n"
        "            const bool quiet = sessionQuiet(s) && s->finished && !s->pendingFrames;\n"
        "            // Let a device session go only when the frames since its last sync sample are still kept (replayable): let go\n"
        "            // without them, the next non-sync frame is handed over dropped, and the player invalidates its decoder (12-25).\n"
        "            if (quiet && s->replayable && mach_absolute_time() - s->lastInputAt >= idleTicks) {\n"
        "                idle = true;\n"
        "                break;\n"
        "            }\n"
        "            AbsoluteTime deadline;\n"
        "            clock_interval_to_deadline(IdleCloseMs, kMillisecondScale, &deadline);\n"
        "            if (quiet && s->replayable && s->lastInputAt + idleTicks < deadline)\n"
        "                deadline = s->lastInputAt + idleTicks;",
    ),
    (
        "            if (finish) replyStatus(s->client, h, 0);\n"
        "            if (evicted) logEnd(s, \"let go\");\n"
        "            closeDevice(s);\n"
        "            IOLockLock(s->lock);\n"
        "            break;",
        "            if (finish) replyStatus(s->client, h, 0);\n"
        "            if (idle) IOLog(\"vt %u idle close (replay %u)\\n\", s->v4l2, s->replayCount);\n"
        "            if (evicted) logEnd(s, \"let go\");\n"
        "            closeDevice(s);\n"
        "            IOLockLock(s->lock);\n"
        "            if (s->finishWanted) {\n"
        "                // A dfin that came in while the device session was closing (the handler reads workerRunning under this\n"
        "                // lock): the worker never reaches answerFinish() again, so answer it here.\n"
        "                Header f;\n"
        "                f.type = cc(\"dfin\");\n"
        "                memcpy(f.uuid, s->uuid, 16);\n"
        "                f.request = s->finishRequest;\n"
        "                s->finishWanted = s->draining = false;\n"
        "                IOLockUnlock(s->lock);\n"
        "                replyStatus(s->client, f, 0);\n"
        "                IOLockLock(s->lock);\n"
        "            }\n"
        "            break;",
    ),
    (
        "    s->outputStreaming = true;\n"
        "    s->stopping = false;\n"
        "    s->workerRunning = true;",
        "    s->outputStreaming = true;\n"
        "    // A fresh device session can only start at a sync sample: after VideoToolbox invalidated its old decoder, the\n"
        "    // player makes a new one in the middle of the stream, and a mid-GOP first frame decodes to nothing (12-25).\n"
        "    s->resync = true;\n"
        "    s->stopping = false;\n"
        "    s->workerRunning = true;",
    ),
    (
        "    if (s->resync) {\n"
        "        if (!sync && !(s->idleClosed && s->replayable && s->replayCount)) {\n"
        "            handOverDropped(s, frame, false);\n"
        "            vt_host_frames_in = vt_host_frames_in + 1;\n"
        "            return 0;\n"
        "        }",
        "    if (s->resync) {\n"
        "        if (!sync && !(s->idleClosed && s->replayable && s->replayCount)) {\n"
        "            IOLog(\"vt %u resync drop %lld (sync %d, idleClosed %d replayable %d replay %u)\\n\",\n"
        "                  s->v4l2, frame, sync, s->idleClosed, s->replayable, s->replayCount);\n"
        "            handOverDropped(s, frame, false);\n"
        "            vt_host_frames_in = vt_host_frames_in + 1;\n"
        "            return 0;\n"
        "        }",
    ),
    (
        "            IOLog(\"vt %u again at %lld (%u replayed)\\n\", s->v4l2, frame,\n"
        "                  sync ? 0 : s->replayCount);\n"
        "        }\n"
        "        s->resync = false;\n"
        "    }",
        "            IOLog(\"vt %u again at %lld (%u replayed)\\n\", s->v4l2, frame,\n"
        "                  sync ? 0 : s->replayCount);\n"
        "        }\n"
        "        IOLog(\"vt %u resync pass %lld (sync %d, idleClosed %d replay %u)\\n\",\n"
        "              s->v4l2, frame, sync, s->idleClosed, s->replayCount);\n"
        "        s->resync = false;\n"
        "    }",
    ),
    (
        "    case cc(\"dfin\"):\n"
        "        if (s && s->workerRunning) {\n"
        "            IOLockLock(s->lock);\n"
        "            s->finishWanted = true;\n"
        "            s->finishRequest = h.request;\n"
        "            clock_interval_to_deadline(FinishMs, kMillisecondScale, &s->finishDeadline);\n"
        "            s->pendingAtDeadline = s->pendingFrames;\n"
        "            IOLockUnlock(s->lock);\n"
        "            IOLockWakeup(s->lock, &s->events, false);\n"
        "        } else {",
        "    case cc(\"dfin\"):\n"
        "        if (s) {\n"
        "            IOLockLock(s->lock);\n"
        "            if (s->workerRunning) {\n"
        "                s->finishWanted = true;\n"
        "                s->finishRequest = h.request;\n"
        "                clock_interval_to_deadline(FinishMs, kMillisecondScale, &s->finishDeadline);\n"
        "                s->pendingAtDeadline = s->pendingFrames;\n"
        "                IOLockUnlock(s->lock);\n"
        "                IOLockWakeup(s->lock, &s->events, false);\n"
        "            } else {\n"
        "                IOLockUnlock(s->lock);\n"
        "                replyStatus(c, h, 0);\n"
        "            }\n"
        "        } else {",
    ),
)

WIFI_NET_PATH = "package/WifiNet.cpp"
WIFI_NET_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "enum { kEvPowerChanged = 1, kEvSsidChanged = 2, kEvBssidChanged = 3, kEvLinkChanged = 4, kEvAssocDone = 9, kEvScanDone = 10 };",
        "enum { kEvPowerChanged = 1, kEvSsidChanged = 2, kEvBssidChanged = 3, kEvLinkChanged = 4, kEvAssocDone = 9, kEvScanDone = 10, kEvScanCacheUpdated = 15 };",
    ),
    (
        '  if (code != kEvScanDone || error) log(6, "wifi-net: event %u bytes %u -> %d", code, static_cast<unsigned>(length), error);',
        '  if ((code != kEvScanDone && code != kEvScanCacheUpdated) || error) log(6, "wifi-net: event %u bytes %u -> %d", code, static_cast<unsigned>(length), error);',
    ),
    (
        "      if (gScanCursor >= static_cast<unsigned>(count) || nw_wifi_bss_get(static_cast<int>(gScanCursor), &b)) { gScanCursor = 0; return EIO; }   // after the last record",
        "      if (gScanCursor >= static_cast<unsigned>(count) || nw_wifi_bss_get(static_cast<int>(gScanCursor), &b)) { const bool hadResults = gScanCursor > 0; gScanCursor = 0; if (hadResults) post_event(kEvScanCacheUpdated, nullptr, 0); return EIO; }   // after the last record",
    ),
)


class PatchError(RuntimeError):
    pass


def replace_exact_once(text: str, old: str, new: str, label: str) -> str:
    old_count = text.count(old)
    new_count = text.count(new)
    if new_count == 1 and old_count == new.count(old):
        return text  # idempotent rerun
    if old_count == 1 and new_count == 0:
        return text.replace(old, new, 1)
    raise PatchError(
        f"{label}: expected exact single match for {old!r} "
        f"(found old={old_count}, new={new_count})"
    )


def _parse_section_path(line: str) -> tuple[str, ...] | None:
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    try:
        table = tomllib.loads(stripped + "\n")
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    cur: object = table
    while isinstance(cur, dict) and len(cur) == 1:
        key, cur = next(iter(cur.items()))
        path.append(key)
    if not path or not isinstance(cur, dict) or cur:
        return None
    return tuple(path)


def compute_geometry(userdata: dict, partition_gib: int) -> dict:
    if partition_gib < MIN_PARTITION_GIB:
        raise PatchError(
            f"partition size {partition_gib} GiB is too small; need at least "
            f"{MIN_PARTITION_GIB} GiB (16.4 GiB root images + logs/headroom)"
        )
    try:
        first = int(userdata["first_lba"])
        last = int(userdata["last_lba"])
        sector = int(userdata.get("lba_bytes", 4096))
    except (KeyError, TypeError, ValueError) as exc:
        raise PatchError("board.toml [userdata] needs integer first_lba/last_lba/lba_bytes") from exc
    if sector <= 0 or MIB % sector:
        raise PatchError(f"unsupported lba_bytes {sector} for 1 MiB alignment")
    align = MIB // sector
    if align <= 0:
        raise PatchError(f"lba_bytes {sector} is too large")
    end = ((last + 1) // align) * align - 1
    size_bytes = partition_gib * GIB
    if size_bytes % sector:
        raise PatchError("partition size is not aligned to lba_bytes")
    start = end + 1 - size_bytes // sector
    if start <= first or (start - first) * sector < MIB:
        raise PatchError(
            f"{partition_gib} GiB unixnu partition leaves no usable userdata "
            f"(original userdata {first}..{last})"
        )
    return {
        "old_userdata_first_lba": first,
        "old_userdata_last_lba": last,
        "lba_bytes": sector,
        "unixnu_first_lba": start,
        "unixnu_last_lba": end,
        "unixnu_bytes": size_bytes,
        "new_userdata_end_lba": start - 1,
        "new_userdata_bytes": (start - first) * sector,
    }


def patch_board_text(text: str, first_lba: int, last_lba: int, data_gib: int) -> str:
    lines = text.splitlines(keepends=True)
    section: tuple[str, ...] | None = None
    seen_first = seen_last = seen_data = seen_macos_kargs = 0
    out: list[str] = []

    for raw in lines:
        newline = "\n" if raw.endswith("\n") else ""
        body = raw[:-1] if raw.endswith("\n") else raw
        parsed_section = _parse_section_path(body)
        if parsed_section is not None:
            section = parsed_section
        if section == ("userdata",):
            match = re.match(r'^(\s*)"?first_lba"?\s*=\s*\d+(.*)$', body)
            if match:
                body = f'{match.group(1)}"first_lba" = {first_lba}{match.group(2)}'
                seen_first += 1
            else:
                match = re.match(r'^(\s*)"?last_lba"?\s*=\s*\d+(.*)$', body)
                if match:
                    body = f'{match.group(1)}"last_lba" = {last_lba}{match.group(2)}'
                    seen_last += 1
        elif section == MACOS_PAYLOAD_SECTION:
            if re.match(r'^\s*"?kernel_args"?\s*=\s*\[', body):
                seen_macos_kargs += 1
        match = re.match(r'^(\s*)"?data_gib"?\s*=\s*\d+(.*)$', body)
        if match:
            body = f'{match.group(1)}"data_gib" = {data_gib}{match.group(2)}'
            seen_data += 1
        out.append(body + newline)

    if seen_first != 1 or seen_last != 1:
        raise PatchError(
            f"board.toml: expected one first_lba and last_lba in [userdata], "
            f"found first={seen_first} last={seen_last}"
        )
    if seen_data < 1:
        raise PatchError("board.toml: no data_gib entries found to update")
    if seen_macos_kargs != 1:
        raise PatchError(
            f"board.toml: expected one kernel_args entry in [{'.'.join(MACOS_PAYLOAD_SECTION)}], "
            f"found {seen_macos_kargs}"
        )
    return "".join(out)


def patch_root_layout_text(text: str) -> str:
    return replace_exact_once(
        text,
        'static const char wanted[] = "userdata";',
        'static const char wanted[] = "unixnu";',
        "RootLayout.h",
    )


def patch_os4_battmgr_text(rel_path: str, text: str, replacements: tuple[tuple[str, str], ...]) -> str:
    updated = text
    for old, new in replacements:
        updated = replace_exact_once(updated, old, new, rel_path)
    return updated


def prepare_qcom_iris_updates(device_dir: Path) -> tuple[list[tuple[Path, str]], str, str, str]:
    vthost_path = device_dir / QCOM_IRIS_VTHOST_PATH
    hevc_cap_path = device_dir / QCOM_IRIS_HEVC_CAP_PATH
    session_path = device_dir / QCOM_IRIS_SESSION_PATH
    test_path = device_dir / QCOM_IRIS_SESSION_TEST_PATH
    if not vthost_path.is_file():
        raise PatchError(f"QcomIris VtHost.cpp not found at {vthost_path}")
    if not session_path.is_file():
        raise PatchError(f"QcomIris IrisSession.c not found at {session_path}")

    vthost_text = vthost_path.read_text(encoding="utf-8")
    updated_vthost = vthost_text
    updates: list[tuple[Path, str]] = []

    if "SurfaceTrapRelease" in updated_vthost:
        pr4_status = "already_present"
    else:
        updated_vthost = patch_os4_battmgr_text(
            QCOM_IRIS_VTHOST_PATH, updated_vthost, QCOM_IRIS_VTHOST_REPLACEMENTS
        )
        updated_session = patch_os4_battmgr_text(
            QCOM_IRIS_SESSION_PATH,
            session_path.read_text(encoding="utf-8"),
            QCOM_IRIS_SESSION_REPLACEMENTS,
        )
        updates.append((session_path, updated_session))
        if test_path.is_file():
            updated_test = patch_os4_battmgr_text(
                QCOM_IRIS_SESSION_TEST_PATH,
                test_path.read_text(encoding="utf-8"),
                QCOM_IRIS_SESSION_TEST_REPLACEMENTS,
            )
            updates.append((test_path, updated_test))
        pr4_status = "patched"

    if "vt %u idle close (replay %u)" in updated_vthost:
        pr6_status = "already_present"
    else:
        updated_vthost = patch_os4_battmgr_text(
            QCOM_IRIS_VTHOST_PATH, updated_vthost, QCOM_IRIS_PR6_VTHOST_REPLACEMENTS
        )
        pr6_status = "patched"

    if "decoderCapabilities(" in updated_vthost or hevc_cap_path.is_file():
        pr8_status = "already_present"
    else:
        updated_vthost = patch_os4_battmgr_text(
            QCOM_IRIS_VTHOST_PATH, updated_vthost, QCOM_IRIS_PR8_VTHOST_REPLACEMENTS
        )
        updates.append((hevc_cap_path, QCOM_IRIS_HEVC_CAP_CONTENT))
        pr8_status = "patched"

    if updated_vthost != vthost_text:
        updates.insert(0, (vthost_path, updated_vthost))
    return updates, pr4_status, pr6_status, pr8_status


def prepare_wifi_scan_cache_updates(device_dir: Path) -> tuple[list[tuple[Path, str]], str]:
    wifi_path = device_dir / WIFI_NET_PATH
    if not wifi_path.is_file():
        raise PatchError(f"WifiNet.cpp not found at {wifi_path}")
    text = wifi_path.read_text(encoding="utf-8")
    if "kEvScanCacheUpdated" in text:
        return [], "already_present"
    updated = patch_os4_battmgr_text(WIFI_NET_PATH, text, WIFI_NET_REPLACEMENTS)
    return [(wifi_path, updated)], "patched"


def prepare_button_probe_updates(device_dir: Path) -> tuple[list[tuple[Path, str]], str]:
    button_path = device_dir / BUTTON_PROBE_PATH
    if not button_path.is_file():
        raise PatchError(f"ButtonProbe.cpp not found at {button_path}")
    text = button_path.read_text(encoding="utf-8")
    if "displayAlreadyDark" in text:
        return [], "already_present"
    updated = patch_os4_battmgr_text(BUTTON_PROBE_PATH, text, BUTTON_PROBE_PR373_REPLACEMENTS)
    return [(button_path, updated)], "patched"


def apply_patch(device_dir: Path, partition_gib: int, data_gib: int | None = None,
                *, output: dict | None = None) -> dict:
    device_dir = device_dir.resolve()
    board_path = device_dir / "board.toml"
    root_layout_path = device_dir / "drivers/ShengUfs/RootLayout.h"
    if not board_path.is_file():
        raise PatchError(f"board.toml not found under {device_dir}")
    if not root_layout_path.is_file():
        raise PatchError(f"ShengUfs RootLayout.h not found at {root_layout_path}")
    for rel_path, _ in OS4_BATTMGR_PATCHES:
        target = device_dir / rel_path
        if not target.is_file():
            raise PatchError(f"required file not found at {target}")

    try:
        board = tomllib.loads(board_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise PatchError(f"cannot parse {board_path}: {exc}") from exc
    userdata = board.get("userdata")
    if not isinstance(userdata, dict):
        raise PatchError("board.toml has no [userdata] section")

    geometry = compute_geometry(userdata, partition_gib)
    if data_gib is None:
        data_gib = partition_gib - ROOT_RESERVE_GIB
    if not isinstance(data_gib, int) or isinstance(data_gib, bool):
        raise PatchError("data_gib must be an integer")
    if data_gib < MIN_DATA_GIB:
        raise PatchError(f"data_gib {data_gib} GiB is too small; need at least {MIN_DATA_GIB} GiB")
    if data_gib > 1024:
        raise PatchError("data_gib exceeds the supported maximum of 1024 GiB")
    if partition_gib - data_gib < ROOT_RESERVE_GIB:
        raise PatchError(
            f"partition {partition_gib} GiB with data_gib {data_gib} GiB leaves "
            f"{partition_gib - data_gib} GiB, less than the {ROOT_RESERVE_GIB} GiB reserve "
            "for root images, logs and headroom"
        )

    board_text = patch_board_text(
        board_path.read_text(encoding="utf-8"),
        geometry["unixnu_first_lba"],
        geometry["unixnu_last_lba"],
        data_gib,
    )
    root_text = patch_root_layout_text(root_layout_path.read_text(encoding="utf-8"))
    battmgr_updates: list[tuple[Path, str]] = []
    for rel_path, replacements in OS4_BATTMGR_PATCHES:
        target = device_dir / rel_path
        patched_text = patch_os4_battmgr_text(
            rel_path, target.read_text(encoding="utf-8"), replacements
        )
        battmgr_updates.append((target, patched_text))
    iris_updates, iris_pr4_status, iris_pr6_status, iris_pr8_status = prepare_qcom_iris_updates(device_dir)
    wifi_updates, wifi_status = prepare_wifi_scan_cache_updates(device_dir)
    button_updates, button_status = prepare_button_probe_updates(device_dir)

    # Validate the patched TOML before writing any file.
    try:
        patched = tomllib.loads(board_text)
    except tomllib.TOMLDecodeError as exc:
        raise PatchError(f"patched board.toml is invalid: {exc}") from exc
    if int(patched["userdata"]["first_lba"]) != geometry["unixnu_first_lba"]:
        raise PatchError("patched board.toml first_lba validation failed")
    if int(patched["userdata"]["last_lba"]) != geometry["unixnu_last_lba"]:
        raise PatchError("patched board.toml last_lba validation failed")
    value = patched.get("payload", {}).get("runtime", {}).get("data_gib")
    if value is not None and value != data_gib:
        raise PatchError("patched board.toml data_gib validation failed")
    macos = patched.get("os_overrides", {}).get(MACOS_PROFILE, {})
    value = macos.get("payload", {}).get("runtime", {}).get("data_gib")
    if value is not None and value != data_gib:
        raise PatchError("patched macOS data_gib validation failed")

    macos_kargs = macos.get("payload", {}).get("kernel_args")
    if not isinstance(macos_kargs, list) or not all(isinstance(x, str) for x in macos_kargs):
        raise PatchError("patched macOS kernel_args validation failed")
    if "aks-keybag=1" not in macos_kargs:
        raise PatchError("patched macOS kernel_args missing aks-keybag=1")
    if "aks-screen-lock=0" in macos_kargs:
        raise PatchError("patched macOS kernel_args must not disable soft screen-lock when Touch ID is enabled")
    if "aks-data-identity=1" not in macos_kargs:
        raise PatchError("patched macOS kernel_args missing aks-data-identity=1")
    if "data-reset=1" in macos_kargs or "aks-data-identity=2" in macos_kargs:
        raise PatchError("patched macOS kernel_args must not enable data-reset or aks-data-identity=2")
    kargs_bytes = len(" ".join(macos_kargs).encode("utf-8"))
    if kargs_bytes >= MAX_KERNEL_ARGS_BYTES:
        raise PatchError(
            f"patched macOS kernel_args length {kargs_bytes} bytes must be < {MAX_KERNEL_ARGS_BYTES}"
        )

    # Check GitHub output format early too.
    report = {
        "device_dir": str(device_dir),
        "partition_gib": partition_gib,
        "data_gib": data_gib,
        "macos_kernel_args_bytes": kargs_bytes,
        "os4_battmgr_patched": True,
        "aks_screen_lock_disabled": False,
        "qcom_iris_pr4": iris_pr4_status,
        "qcom_iris_pr6": iris_pr6_status,
        "qcom_iris_pr8": iris_pr8_status,
        "wifi_scan_cache_updated": wifi_status,
        "button_probe_pr373": button_status,
        **geometry,
    }

    root_layout_path.write_text(root_text, encoding="utf-8", newline="\n")
    board_path.write_text(board_text, encoding="utf-8", newline="\n")
    for target, patched_text in battmgr_updates:
        target.write_text(patched_text, encoding="utf-8", newline="\n")
    for target, patched_text in iris_updates:
        target.write_text(patched_text, encoding="utf-8", newline="\n")
    for target, patched_text in wifi_updates:
        target.write_text(patched_text, encoding="utf-8", newline="\n")
    for target, patched_text in button_updates:
        target.write_text(patched_text, encoding="utf-8", newline="\n")

    if output is not None:
        output.append(report)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device", type=Path, help="fresh UniXNU-sheng checkout")
    ap.add_argument("--partition-gib", type=int, required=True, help="new unixnu GPT partition size in GiB")
    ap.add_argument("--data-gib", type=int, default=None,
                    help=f"Data seed size in GiB (default: partition - {ROOT_RESERVE_GIB})")
    ap.add_argument("--report", type=Path, help="write patch report JSON here")
    ap.add_argument("--github-output", type=Path, help="append key=value workflow outputs to this file")
    args = ap.parse_args(argv)

    try:
        report = apply_patch(args.device, args.partition_gib, args.data_gib)
    except (PatchError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    if args.github_output:
        args.github_output.parent.mkdir(parents=True, exist_ok=True)
        with args.github_output.open("a") as out:
            for key in (
                "partition_gib", "data_gib", "unixnu_first_lba", "unixnu_last_lba",
                "unixnu_bytes", "new_userdata_end_lba", "new_userdata_bytes",
            ):
                out.write(f"{key}={report[key]}\n")
    print(
        f"patched {report['device_dir']}: unixnu LBA "
        f"{report['unixnu_first_lba']}..{report['unixnu_last_lba']} "
        f"({report['partition_gib']} GiB), data_gib={report['data_gib']}, "
        f"remaining userdata {report['new_userdata_bytes'] / GIB:.3f} GiB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
