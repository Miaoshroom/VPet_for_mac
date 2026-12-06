"""离线构建基于 vendored adamstark/BTrack (C++ + KissFFT) 的 macOS 音频节拍助手二进制。"""

from __future__ import annotations

import argparse
import platform
import subprocess
import tempfile
from pathlib import Path

HELPER_DIR = Path(__file__).resolve().parent
VENDOR_DIR = HELPER_DIR / "vendor"
BUILD_DIR = HELPER_DIR / "build"
STUB_INC_DIR = BUILD_DIR / "btrack_inc"
OBJ_DIR = BUILD_DIR / "obj"
DEFAULT_OUTPUT_BIN = HELPER_DIR / "bin" / "audio_helper"

MACOS_MIN_VERSION = "14.2"

SAMPLERATE_STUB = """#ifndef VPET_BTRACK_SAMPLERATE_STUB_H
#define VPET_BTRACK_SAMPLERATE_STUB_H
#include <string.h>
#define SRC_SINC_BEST_QUALITY 0
typedef struct {
    const float* data_in;
    float* data_out;
    long input_frames;
    long output_frames;
    double src_ratio;
} SRC_DATA;
static inline int src_simple(SRC_DATA* data, int converter_type, int channels) {
    (void)converter_type;
    (void)channels;
    if (data && data->data_in && data->data_out && data->input_frames > 0 && data->output_frames > 0) {
        long n = data->input_frames < data->output_frames ? data->input_frames : data->output_frames;
        memcpy(data->data_out, data->data_in, (size_t)n * sizeof(float));
    }
    return 0;
}
#endif
"""


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def _needs_rebuild(obj: Path, deps: list[Path]) -> bool:
    if not obj.is_file():
        return True
    obj_mtime = obj.stat().st_mtime
    return any(dep.stat().st_mtime > obj_mtime for dep in deps)


def _compile_native(
    entry_swift: Path,
    output_bin: Path,
    swift_cache_dir: Path | None = None,
) -> Path:
    if not (VENDOR_DIR / "BTrack.cpp").is_file():
        raise FileNotFoundError(f"Missing vendored BTrack source under {VENDOR_DIR}")

    STUB_INC_DIR.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    stub_header = STUB_INC_DIR / "samplerate.h"
    if not stub_header.is_file() or stub_header.read_text(encoding="utf-8") != SAMPLERATE_STUB:
        stub_header.write_text(SAMPLERATE_STUB, encoding="utf-8")

    kiss_h = VENDOR_DIR / "kiss_fft.h"
    kiss_guts_h = VENDOR_DIR / "_kiss_fft_guts.h"
    odf_h = VENDOR_DIR / "OnsetDetectionFunction.h"
    btrack_h = VENDOR_DIR / "BTrack.h"
    circular_h = VENDOR_DIR / "CircularBuffer.h"
    bridge_h = HELPER_DIR / "btrack_bridge.h"
    bridge_cpp = HELPER_DIR / "btrack_bridge.cpp"

    min_flag = f"-mmacosx-version-min={MACOS_MIN_VERSION}"
    inc_flags = [f"-I{VENDOR_DIR}", f"-I{STUB_INC_DIR}"]

    kiss_c = VENDOR_DIR / "kiss_fft.c"
    kiss_obj = OBJ_DIR / "kiss_fft.o"
    if _needs_rebuild(kiss_obj, [kiss_c, kiss_h, kiss_guts_h]):
        _run(["clang", "-O2", min_flag, f"-I{VENDOR_DIR}", "-c", str(kiss_c), "-o", str(kiss_obj)])

    cpp_units = [
        (
            VENDOR_DIR / "BTrack.cpp",
            OBJ_DIR / "BTrack.o",
            [VENDOR_DIR / "BTrack.cpp", btrack_h, odf_h, circular_h, kiss_h, stub_header],
        ),
        (
            VENDOR_DIR / "OnsetDetectionFunction.cpp",
            OBJ_DIR / "OnsetDetectionFunction.o",
            [VENDOR_DIR / "OnsetDetectionFunction.cpp", odf_h, kiss_h, kiss_guts_h],
        ),
        (
            bridge_cpp,
            OBJ_DIR / "btrack_bridge.o",
            [bridge_cpp, bridge_h, btrack_h, odf_h, circular_h, kiss_h],
        ),
    ]
    objs = [kiss_obj]
    for src, obj, deps in cpp_units:
        if _needs_rebuild(obj, deps):
            _run([
                "clang++", "-std=c++17", "-O2", "-DUSE_KISS_FFT", "-Wno-vla-cxx-extension",
                min_flag, *inc_flags, "-c", str(src), "-o", str(obj),
            ])
        objs.append(obj)

    cache_dir = swift_cache_dir or (Path(tempfile.gettempdir()) / "vpet-swift-module-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    output_bin.parent.mkdir(parents=True, exist_ok=True)

    arch = platform.machine() or "arm64"
    _run([
        "swiftc",
        "-O",
        "-target", f"{arch}-apple-macos{MACOS_MIN_VERSION}",
        "-module-cache-path", str(cache_dir),
        "-import-objc-header", str(bridge_h),
        str(HELPER_DIR / "audio_helper.swift"),
        str(entry_swift),
        *[str(o) for o in objs],
        "-lc++",
        "-o", str(output_bin),
    ])
    output_bin.chmod(0o755)
    return output_bin


def build_helper(
    output_bin: Path = DEFAULT_OUTPUT_BIN,
    swift_cache_dir: Path | None = None,
) -> Path:
    """从 vendor/ 离线编译链接单文件 macOS helper 二进制。"""
    return _compile_native(HELPER_DIR / "main.swift", output_bin, swift_cache_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        selftest_bin = _compile_native(
            HELPER_DIR / "selftest" / "main.swift",
            BUILD_DIR / "audio_helper_selftest",
        )
        _run([str(selftest_bin)])
    else:
        print(build_helper())
