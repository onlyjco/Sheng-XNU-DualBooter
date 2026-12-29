#!/usr/bin/env python3
"""Host tests for the unixnu dual-boot automation scripts and workflow."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import patch_unixnu_sheng as patch  # noqa: E402

# Representative of the latest UniXNU-sheng board.toml layout: the top-level
# payload runtime uses a bare key while the macOS override is quoted.
BOARD_TOML = """\
schema_version = 2

["board"]
name = "sheng"

["userdata"]
"first_lba" = 3094592
"last_lba" = 64007162
"lba_bytes" = 4096

[payload.runtime]
data_gib = 215

["os_overrides"."macos-27.3-26C5035r"."payload"]
"kernel_args" = ["debug=0x14e", "aks=1", "aks-sls=3", "aks-data-identity=1", "aks-keybag=1", "fingerprint=1"]

["os_overrides"."macos-27.3-26C5035r"."payload"."runtime"]
# keep this comment
"data_gib" = 210
"""

ROOT_LAYOUT_H = """\
static bool findRootLayout (RootLayout *layout, const char **why)
{
  static const char wanted[] = "userdata";
  for (unsigned c = 0; c < sizeof (wanted); c++) {
  }
}
"""

BATTMGR_H = """\
#define SHENG_BATTMGR_KEYBOARD_PLUGIN 0xe4u
"""

BATTMGR_C = """\
static const struct {uint8_t opcode, property, slow;} kFields[] = {
    [BmGauge2Remaining] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa6, 0},
    [BmGauge2Full] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa7, 0},
    [BmSlaveAuthentic] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa5, 1},
};
"""

CHARGE_AUTH_C = """\
enum {Owner = 32778, Get = 0x50, Set = 0x51, VerifyDigest = 1, Authentic = 3, SlaveAuthentic = 0xa5,
      PdVerified = 0x18};
"""

VTHOST_CPP = "\n\n".join(
    old
    for old, _ in (
        patch.QCOM_IRIS_VTHOST_REPLACEMENTS
        + patch.QCOM_IRIS_PR6_VTHOST_REPLACEMENTS
        + patch.QCOM_IRIS_PR8_VTHOST_REPLACEMENTS
    )
) + "\n"
IRIS_SESSION_C = "\n\n".join(old for old, _ in patch.QCOM_IRIS_SESSION_REPLACEMENTS) + "\n"
IRIS_SESSION_TEST_C = "\n\n".join(old for old, _ in patch.QCOM_IRIS_SESSION_TEST_REPLACEMENTS) + "\n"
WIFI_NET_CPP = "\n\n".join(old for old, _ in patch.WIFI_NET_REPLACEMENTS) + "\n"
BUTTON_PROBE_CPP = "\n\n".join(old for old, _ in patch.BUTTON_PROBE_PR373_REPLACEMENTS) + "\n"


def make_device(base: Path) -> Path:
    device = base / "device"
    (device / "drivers/ShengUfs").mkdir(parents=True)
    (device / "drivers/QcomIris/kernel").mkdir(parents=True)
    (device / "drivers/QcomIris/src").mkdir(parents=True)
    (device / "drivers/QcomIris/tests").mkdir(parents=True)
    (device / "package").mkdir(parents=True)
    (device / "board.toml").write_text(BOARD_TOML, encoding="utf-8")
    (device / "drivers/ShengUfs/RootLayout.h").write_text(ROOT_LAYOUT_H, encoding="utf-8")
    (device / "package/ShengBattmgr.h").write_text(BATTMGR_H, encoding="utf-8")
    (device / "package/ShengBattmgr.c").write_text(BATTMGR_C, encoding="utf-8")
    (device / "package/ShengChargeAuth.c").write_text(CHARGE_AUTH_C, encoding="utf-8")
    (device / patch.QCOM_IRIS_VTHOST_PATH).write_text(VTHOST_CPP, encoding="utf-8")
    (device / patch.QCOM_IRIS_SESSION_PATH).write_text(IRIS_SESSION_C, encoding="utf-8")
    (device / patch.QCOM_IRIS_SESSION_TEST_PATH).write_text(IRIS_SESSION_TEST_C, encoding="utf-8")
    (device / patch.WIFI_NET_PATH).write_text(WIFI_NET_CPP, encoding="utf-8")
    (device / patch.BUTTON_PROBE_PATH).write_text(BUTTON_PROBE_CPP, encoding="utf-8")
    return device


def reference_geometry(first: int, last: int, sector: int, gib: int) -> tuple[int, int]:
    """Same arithmetic as UniXNU/scripts/dual_sys/gpt.py GPT.split for whole GiB."""
    mib = 1 << 20
    align = mib // sector
    end = (last + 1) // align * align - 1
    start = end + 1 - gib * (1 << 30) // sector
    return start, end


class PatchUnixnuShengTests(unittest.TestCase):
    def test_geometry_and_patch_match_latest_board(self) -> None:
        for gib in (64, 128, 192):
            with tempfile.TemporaryDirectory() as tmp:
                device = make_device(Path(tmp))
                report = patch.apply_patch(device, gib)
                start, end = reference_geometry(3094592, 64007162, 4096, gib)
                self.assertEqual(report["unixnu_first_lba"], start)
                self.assertEqual(report["unixnu_last_lba"], end)
                self.assertEqual(report["unixnu_bytes"], gib << 30)
                self.assertEqual(report["new_userdata_end_lba"], start - 1)
                self.assertEqual(report["data_gib"], gib - 20)

                board = tomllib.loads((device / "board.toml").read_text())
                self.assertEqual(board["userdata"]["first_lba"], start)
                self.assertEqual(board["userdata"]["last_lba"], end)
                self.assertEqual(board["payload"]["runtime"]["data_gib"], gib - 20)
                macos = board["os_overrides"]["macos-27.3-26C5035r"]["payload"]["runtime"]
                self.assertEqual(macos["data_gib"], gib - 20)
                self.assertEqual(board["board"]["name"], "sheng")

                header = (device / "drivers/ShengUfs/RootLayout.h").read_text(encoding="utf-8")
                self.assertIn('static const char wanted[] = "unixnu";', header)
                self.assertNotIn('static const char wanted[] = "userdata";', header)

                kargs = board["os_overrides"]["macos-27.3-26C5035r"]["payload"]["kernel_args"]
                self.assertIn("aks-keybag=1", kargs)
                self.assertNotIn("aks-screen-lock=0", kargs)
                self.assertIn("aks-data-identity=1", kargs)
                self.assertFalse(report["aks_screen_lock_disabled"])
                self.assertLess(len(" ".join(kargs).encode("utf-8")), 1000)

                self.assertIn(
                    "#define SHENG_BATTMGR_KEYBOARD_PLUGIN 0xe5u",
                    (device / "package/ShengBattmgr.h").read_text(encoding="utf-8"),
                )
                bm_c = (device / "package/ShengBattmgr.c").read_text(encoding="utf-8")
                self.assertIn("[BmGauge2Remaining] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa7, 0},", bm_c)
                self.assertIn("[BmGauge2Full] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa8, 0},", bm_c)
                self.assertIn("[BmSlaveAuthentic] = {SHENG_BATTMGR_OP_BOARD_GET, 0xa6, 1},", bm_c)
                self.assertIn(
                    "SlaveAuthentic = 0xa6,",
                    (device / "package/ShengChargeAuth.c").read_text(encoding="utf-8"),
                )
                self.assertEqual(report["qcom_iris_pr4"], "patched")
                self.assertEqual(report["qcom_iris_pr6"], "patched")
                self.assertEqual(report["qcom_iris_pr8"], "patched")
                vthost = (device / patch.QCOM_IRIS_VTHOST_PATH).read_text(encoding="utf-8")
                self.assertIn("SurfaceTrapRelease = 4", vthost)
                self.assertIn("av1LeadingTdLength", vthost)
                self.assertIn("vt %u idle close (replay %u)", vthost)
                self.assertIn("s->resync = true;", vthost)
                self.assertIn('#include "VtHevcCapabilities.h"', vthost)
                self.assertIn('case cc("dcap"): decoderCapabilities(c, h, m, n); break;', vthost)
                self.assertTrue((device / patch.QCOM_IRIS_HEVC_CAP_PATH).is_file())
                iris_c = (device / patch.QCOM_IRIS_SESSION_PATH).read_text(encoding="utf-8")
                self.assertIn("HFI_PROP_WORST_COMPRESSION_RATIO", iris_c)
                self.assertIn("HFI_PAYLOAD_U32_ENUM, s->src_subcr.film_grain", iris_c)
                self.assertIn(
                    "assert(find(out_before, HFI_PROP_UBWC_STRIDE_SCANLINE, HFI_PORT_RAW) < 0);",
                    (device / patch.QCOM_IRIS_SESSION_TEST_PATH).read_text(encoding="utf-8"),
                )
                self.assertEqual(report["wifi_scan_cache_updated"], "patched")
                wifi_cpp = (device / patch.WIFI_NET_PATH).read_text(encoding="utf-8")
                self.assertIn("kEvScanDone = 10, kEvScanCacheUpdated = 15", wifi_cpp)
                self.assertIn("(code != kEvScanDone && code != kEvScanCacheUpdated) || error", wifi_cpp)
                self.assertIn("if (hadResults) post_event(kEvScanCacheUpdated, nullptr, 0);", wifi_cpp)
                self.assertEqual(report["button_probe_pr373"], "patched")
                button_cpp = (device / patch.BUTTON_PROBE_PATH).read_text(encoding="utf-8")
                self.assertIn("native_backlight_bl_en[6]", button_cpp)
                self.assertIn("bool displayAlreadyDark()", button_cpp)
                self.assertIn("powerKeyWakesDisplay = true;", button_cpp)

    def test_button_probe_idempotent_skip_and_strict_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            updates, status = patch.prepare_button_probe_updates(device)
            self.assertEqual(status, "patched")
            self.assertEqual(len(updates), 1)
            updates[0][0].write_text(updates[0][1], encoding="utf-8", newline="\n")
            updates2, status2 = patch.prepare_button_probe_updates(device)
            self.assertEqual(status2, "already_present")
            self.assertEqual(updates2, [])

        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            (device / patch.BUTTON_PROBE_PATH).write_text("// mismatched\n", encoding="utf-8")
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 142, data_gib=122)
            self.assertEqual((device / "board.toml").read_text(encoding="utf-8"), BOARD_TOML)

    def test_wifi_scan_cache_idempotent_skip_and_strict_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            updates, status = patch.prepare_wifi_scan_cache_updates(device)
            self.assertEqual(status, "patched")
            self.assertEqual(len(updates), 1)
            updates[0][0].write_text(updates[0][1], encoding="utf-8", newline="\n")
            updates2, status2 = patch.prepare_wifi_scan_cache_updates(device)
            self.assertEqual(status2, "already_present")
            self.assertEqual(updates2, [])

        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            (device / patch.WIFI_NET_PATH).write_text("// mismatched\n", encoding="utf-8")
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 142, data_gib=122)
            self.assertEqual((device / "board.toml").read_text(encoding="utf-8"), BOARD_TOML)

    def test_qcom_iris_idempotent_skip_and_strict_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            updates, pr4, pr6, pr8 = patch.prepare_qcom_iris_updates(device)
            self.assertEqual((pr4, pr6, pr8), ("patched", "patched", "patched"))
            self.assertEqual(len(updates), 4)
            for target, text in updates:
                target.write_text(text, encoding="utf-8", newline="\n")
            updates2, pr4_2, pr6_2, pr8_2 = patch.prepare_qcom_iris_updates(device)
            self.assertEqual((pr4_2, pr6_2, pr8_2), ("already_present", "already_present", "already_present"))
            self.assertEqual(updates2, [])

        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            (device / patch.QCOM_IRIS_SESSION_PATH).write_text("// mismatched\n", encoding="utf-8")
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 142, data_gib=122)
            self.assertEqual((device / "board.toml").read_text(encoding="utf-8"), BOARD_TOML)
            self.assertEqual((device / patch.QCOM_IRIS_VTHOST_PATH).read_text(encoding="utf-8"), VTHOST_CPP)

    def test_os4_battmgr_and_kernel_args_idempotent_and_strict(self) -> None:
        # Idempotent reruns of text-level helpers succeed unchanged.
        for rel_path, replacements in patch.OS4_BATTMGR_PATCHES:
            sample = {
                "package/ShengBattmgr.h": BATTMGR_H,
                "package/ShengBattmgr.c": BATTMGR_C,
                "package/ShengChargeAuth.c": CHARGE_AUTH_C,
            }[rel_path]
            once = patch.patch_os4_battmgr_text(rel_path, sample, replacements)
            twice = patch.patch_os4_battmgr_text(rel_path, once, replacements)
            self.assertEqual(once, twice)

        board_once = patch.patch_board_text(BOARD_TOML, 26782464, 64006911, 122)
        board_twice = patch.patch_board_text(board_once, 26782464, 64006911, 122)
        self.assertEqual(board_once, board_twice)

        # Missing expected upstream pattern must fail without modifying any file.
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            (device / "package/ShengBattmgr.h").write_text("#define OTHER 1\n", encoding="utf-8")
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 142, data_gib=122)
            self.assertEqual((device / "board.toml").read_text(encoding="utf-8"), BOARD_TOML)
            self.assertEqual((device / "drivers/ShengUfs/RootLayout.h").read_text(encoding="utf-8"), ROOT_LAYOUT_H)

        # Exceeding 1000 bytes on macOS kernel_args must fail.
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            padded = " ".join(f'"arg{i}=1234567890",' for i in range(60))
            huge_board = BOARD_TOML.replace(
                '"aks-keybag=1"',
                f'{padded} "aks-keybag=1"',
            )
            (device / "board.toml").write_text(huge_board, encoding="utf-8")
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 142, data_gib=122)

    def test_explicit_data_gib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            report = patch.apply_patch(device, 128, data_gib=100)
            self.assertEqual(report["data_gib"], 100)
            board = tomllib.loads((device / "board.toml").read_text())
            self.assertEqual(board["payload"]["runtime"]["data_gib"], 100)

    def test_rejects_invalid_sizes_without_modifying_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            for kwargs in (
                {"partition_gib": 63},
                {"partition_gib": 32},
                {"partition_gib": 256},
                {"partition_gib": 64, "data_gib": 45},
                {"partition_gib": 64, "data_gib": 7},
            ):
                with self.assertRaises(patch.PatchError):
                    patch.apply_patch(device, **kwargs)
                self.assertEqual((device / "board.toml").read_text(), BOARD_TOML)
                self.assertEqual((device / "drivers/ShengUfs/RootLayout.h").read_text(), ROOT_LAYOUT_H)

    def test_refuses_to_repatch_and_root_layout_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(Path(tmp))
            patch.apply_patch(device, 128)
            with self.assertRaises(patch.PatchError):
                patch.apply_patch(device, 128)
            header = (device / "drivers/ShengUfs/RootLayout.h").read_text()
            self.assertEqual(patch.patch_root_layout_text(header), header)

    def test_rejects_missing_or_duplicate_root_layout_line(self) -> None:
        with self.assertRaises(patch.PatchError):
            patch.patch_root_layout_text("no wanted line here")
        with self.assertRaises(patch.PatchError):
            patch.patch_root_layout_text(
                'static const char wanted[] = "userdata";\n'
                'static const char wanted[] = "userdata";\n'
            )


class WorkflowAndScriptChecks(unittest.TestCase):
    def test_workflow_inputs_and_artifacts(self) -> None:
        text = (ROOT / ".github/workflows/package.yml").read_text()
        self.assertIn("macos_partition_gib:", text)
        self.assertIn('default: "128"', text)
        self.assertIn("required: true", text)
        self.assertIn("repository: UniXNU/UniXNU-sheng", text)
        self.assertIn("sheng_ref:", text)
        self.assertIn('default: "v1.1.1"', text)
        self.assertIn("device/configs/companion-pins.toml", text)
        self.assertIn("tools/patch_unixnu_sheng.py", text)
        self.assertNotIn("--device-dir", text)
        self.assertIn('args=(device --partition-gib "$MACOS_PARTITION_GIB"', text)
        self.assertIn("tools/build_dualboot_images.py", text)
        self.assertIn("name: installation-seed-", text)
        self.assertIn("name: images-", text)
        self.assertIn("name: dualboot-images-", text)
        self.assertIn("path: dualboot-images/", text)
        self.assertIn("porting-inputs/boot.img", text)
        self.assertIn("-lt 64", text)
        self.assertIn(">= 64", text)

    def test_local_scripts_exist_and_reference_tools(self) -> None:
        build = (ROOT / "scripts/build-dualboot.sh").read_text()
        self.assertIn("scripts/fetch-unixnu-sheng.sh", build)
        self.assertIn("tools/patch_unixnu_sheng.py", build)
        self.assertIn("scripts/package.sh", build)
        self.assertIn("tools/build_dualboot_images.py", build)
        self.assertTrue((ROOT / "scripts/fetch-unixnu-sheng.sh").is_file())

    def test_vroot_table_hash_matches_manifest_format(self) -> None:
        sys.path.insert(0, str(ROOT / "tools"))
        import hashlib
        import io
        import struct
        import make_unixnu_root as root

        raw = bytes(range(256)) * 40  # 10240 bytes: 2 full blocks + partial block
        expected_table = b"".join(
            hashlib.sha256(raw[i : i + 4096]).digest() for i in range(0, len(raw), 4096)
        )
        sink = io.BytesIO()
        total, count, image_sha, table_sha = root.hash_chunks([raw[:1000], raw[1000:], b""], sink)
        self.assertEqual(total, len(raw))
        self.assertEqual(count, 3)
        self.assertEqual(image_sha, hashlib.sha256(raw).hexdigest())
        self.assertEqual(table_sha, hashlib.sha256(expected_table).hexdigest())
        self.assertEqual(sink.getvalue(), expected_table)

        header = struct.pack(
            "<8s4I2Q16s32s32s32sQ",
            b"VROOT01\0", 1, 160, 4096, 0, len(raw), count,
            b"\x11" * 16, hashlib.sha256(raw).digest(),
            hashlib.sha256(expected_table).digest(), b"\x22" * 32, 1,
        ) + b"\0" * 384
        parsed = root.parse_header(header)
        self.assertEqual(parsed["image_bytes"], len(raw))
        self.assertEqual(parsed["block_count"], count)
        self.assertEqual(parsed["image_sha256"], image_sha)
        self.assertEqual(parsed["table_sha256"], table_sha)
        self.assertEqual(root.DEFAULT_PARTITION_GIB, 128)
        self.assertEqual(root.MIN_PARTITION_GIB, 64)
        self.assertEqual(root.partition_bytes(128), 128 << 30)
        self.assertEqual(root.partition_bytes(64), 64 << 30)
        with self.assertRaises(SystemExit):
            root.partition_bytes(63)
        self.assertIn("--raw", (ROOT / "tools/make_unixnu_root.py").read_text())


if __name__ == "__main__":
    unittest.main()
