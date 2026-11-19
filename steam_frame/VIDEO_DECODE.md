# Video decode on the Steam Frame: VA-API, Vulkan Video, V4L2

Status as of 2026-11-19. Tested on SteamOS 0.5.10 (build `20261118.6185655`),
kernel `linux-72-deckard` (`7.2.0-g04c7e99cb73a`), inside an Arch Linux ARM64
env (`frame_arch.py`) and on the host.

## Summary

| Path | Host (SteamOS) | Arch env | Why |
|---|---|---|---|
| VA-API | no | yes, with patched [qcom-va-driver](vaapi/README.md) | No VA driver ships for Adreno/msm; the patched Radxa driver adds VA-API decode/encode on Iris |
| Vulkan Video | no | no | Turnip exposes no `VK_KHR_video_*` and no video queues |
| zink VA-API (on Vulkan Video) | no | no | Host Mesa is now 27.0-devel, but Turnip still has no Vulkan Video (and host ships no `*_drv_video.so`) |
| V4L2 stateful M2M (`iris`) | yes | yes | Upstream `qcom-iris` in 7.2; H.264/HEVC/VP9/AV1 decode and H.264/HEVC encode all work in quick tests |

The only hardware video path is still the Qualcomm **Iris** VPU via V4L2
memory-to-memory (stateful) devices. Anything that only knows VA-API (most
desktop Linux apps, stock Chromium) still decodes in software unless the
patched VA-API driver from [vaapi/](vaapi/README.md) is used in the env
(via `LIBVA_DRIVERS_PATH` or installed).

## Hardware and devices

- SoC SM8650 (Snapdragon 8 Gen 3), GPU Adreno 750 (Turnip + zink in Mesa).
- Display/render node: `/dev/dri/card0`, `/dev/dri/renderD128`
  (`msm_dpu` display controller, Adreno for rendering).
- Video codec: upstream `qcom-iris` (`drivers/media/platform/qcom/iris/qcom-iris.ko`,
  `aa00000.video-codec`), firmware `qcom/vpu/vpu33_4v.mbn`.
  - `/dev/video-dec0` → `iris_decoder` (`iris_driver`, driver version 7.2.0;
    stable alias, `/dev/videoN` can change across boots)
    - Output (bitstream): `H264`, `HEVC`, `VP90`, `AV01` (AV1 OBU Stream)
    - Capture (raw/compressed): `NV12`, `Q08C`, `P010`, `Q10C`
    - Controls include `min_number_of_capture_buffers` (1..32, read-only),
      plus H.264/HEVC/VP9/AV1 profile and level controls.
      `V4L2_CID_MPEG_VIDEO_DEC_DISPLAY_DELAY` is **not** present.
  - `/dev/video-enc0` → `iris_encoder` (`iris_driver`)
    - Output: `NV12`, `Q08C`; Capture: `H264`, `HEVC`;
      `min_number_of_output_buffers` (1..32, read-only).
- Many other `/dev/video*` nodes are camera ISP (`msm_vfe*`) and a
  `v4l2loopback` device named `SteamVR`; they are not codecs.
- The env gets the codec nodes passed through (accessible to the user).

## Why VA-API does not work

- `vainfo` → `vaInitialize failed with error code -1 (unknown libva error)`
  on both wayland and drm displays (without the patched driver).
- libva picks its driver from the DRM driver name (`msm`); there is no
  `msm_drv_video.so` (or any VA driver for Adreno) in Mesa. Mesa's Gallium
  VA frontend only has drivers for radeonsi, r600, nouveau, virtio_gpu and
  d3d12 — freedreno has no video support because the GPU does not decode
  video; the separate Iris block does.
- `LIBVA_DRIVER_NAME=zink` does not help: in the env (Mesa 26.3.1) zink has
  no VA driver, and on the host (Mesa 27.0.0-devel) Turnip still lacks
  Vulkan Video and no `*_drv_video.so` is shipped.
- Host: SteamOS ships `libva` 2.22.0-1 and `deckard-mesa-linux-aarch64`
  `27.0.0_devel+git4e819fca-1`, but **no `*_drv_video.so` at all**.
- Flatpak GL runtimes use upstream Mesa → same situation (no Flatpaks were
  installed on the tested host).
- `libva-v4l2-request` (Bootlin) does not apply: it is for *stateless*
  decoders (Hantro, Cedrus, rkvdec); Iris is *stateful*.

## Why Vulkan Video does not work

- `vulkaninfo` on host (`deckard-mesa` 27.0.0-devel, Vulkan 1.4.363) and in
  the env (Mesa 26.3.1): zero `VK_KHR_video_*` extensions; queue families
  only have graphics/compute/transfer/sparse flags (`unifiedImageLayoutsVideo
  = false`).
- GStreamer on the host (1.28.1) still cannot use `vulkanh264dec`/`vulkanh265dec`
  without driver support.

## zink VA-API on top of Vulkan Video

Merged to Mesa main on 2026-10-16 for **Mesa 27.0** (Q1 2027), by Mike
Blumenkrantz (Valve) and David Airlie (Red Hat), MR
[mesa!31517](https://gitlab.freedesktop.org/mesa/mesa/-/merge_requests/31517).
Initially H.264 decode only, mostly tested on RADV. Even though SteamOS 0.5.10
now ships Mesa 27.0.0-devel on the host, it still cannot help on the Frame
because Turnip does not implement Vulkan Video (wiring the separate Iris block
into the Vulkan driver is not present, and no VA driver is built on the host).

## What works: V4L2 M2M (Iris)

Decoders exposed by FFmpeg (`ffmpeg -decoders | grep v4l2m2m`): h263, h264,
hevc, mpeg1/2/4, vc1, vp8, vp9 (`*_v4l2m2m`; FFmpeg 9.0.2 has no `av1_v4l2m2m`
wrapper). Encoders: h263, h264, hevc, mpeg4, vp8. What the hardware actually
accepts is `H264`, `HEVC`, `VP90`, `AV01` for decode and `H264`, `HEVC` for
encode (`v4l2-ctl -d /dev/video-dec0 --list-formats-out` and
`/dev/video-enc0 --list-formats`).

GStreamer 1.28.9 in the env exposes `v4l2h264dec`, `v4l2h265dec`, `v4l2vp9dec`,
**`v4l2av1dec`**, `v4l2h264enc`, and `v4l2h265enc`.

Tested in the env on SteamOS 0.5.10 / `linux-72-deckard` (FFmpeg 9.0.2,
GStreamer 1.28.9, 1 s 640×360 test clips, zero new `dmesg` iris/SMMU errors):

```sh
steam_frame/frame-env.sh enter -- bash -c '
  cd /tmp
  timeout -s KILL 20 ffmpeg -hide_banner -loglevel error -y -f lavfi \
    -i testsrc2=size=1280x720:rate=30 -t 3 -c:v libx264 -preset ultrafast \
    -pix_fmt yuv420p t.mp4
  timeout -s KILL 10 ffmpeg -hide_banner -c:v h264_v4l2m2m -i t.mp4 -f null -
  rm -f t.mp4'
```

- **H.264 decode (`h264_v4l2m2m`):** works (~38× realtime at 360p; 2 parallel
  sessions + 5 rapid sequential sessions all succeeded cleanly).
- **HEVC decode (`hevc_v4l2m2m`):** works (~34× realtime at 360p).
- **VP9 decode (`vp9_v4l2m2m`):** works — 3/3 consecutive sessions succeeded
  cleanly (~26–31× realtime), with no firmware crash.
- **AV1 decode (`v4l2av1dec` in GStreamer):** works — 30/30 NV12 frames
  decoded cleanly from an SVT-AV1 IVF clip (`ivfparse ! av1parse ! v4l2av1dec`).
  Not accessible through FFmpeg's `*_v4l2m2m` decoders (no `av1_v4l2m2m`).
- **H.264 and HEVC encode (`h264_v4l2m2m`, `hevc_v4l2m2m` on `/dev/video-enc0`):**
  both now work (~50× realtime at 360p NV12, 2 Mbps, valid output files, zero
  firmware errors). On SteamOS 0.4.5 / `linux-618-deckard`, H.264 encode
  crashed the VPU firmware (`0x5000003`) twice in a row.

Other V4L2 consumers (untested here):

- mpv `--hwdec=v4l2m2m-copy`; Firefox can use V4L2 M2M through its FFmpeg
  path according to the sm8750 project below.

## Iris driver transition and stability status

SteamOS 0.5.10 (`linux-72-deckard`, `7.2.0-g04c7e99cb73a`) **switched from
Valve's fork of the 2023 RFC (`drivers/media/platform/qcom/vcodec/iris`) to
the upstream mainline `drivers/media/platform/qcom/iris` driver
(`qcom-iris.ko`)**.

What changed compared to SteamOS 0.4.5 (`linux-618-deckard`):

- **AV1 decode (`AV01`)** and **`min_number_of_capture_buffers`** are now
  exposed on `/dev/video-dec0` (alongside `Q08C`, `P010`, `Q10C` capture
  formats).
- **Previously crashing paths passed quick V4L2 smoke tests** with zero kernel
  or SMMU errors in `dmesg`:
  - [ValveSoftware/SteamOS#2865](https://github.com/ValveSoftware/SteamOS/issues/2865)
    (every second VP9 session crashing firmware with `0x5000003`): 3/3
    consecutive VP9 sessions succeeded cleanly.
  - [ValveSoftware/SteamOS#2902](https://github.com/ValveSoftware/SteamOS/issues/2902)
    (parallel/rapid H.264 open/close causing SMMU faults and `vidc_close`
    oopses): 2 parallel + 5 rapid sequential H.264 sessions succeeded cleanly.
    (Heavy multi-process stress testing has not been run yet.)
  - H.264 and HEVC V4L2 encode: both succeeded cleanly.
- `iris-driver-rebind.service` is still installed and enabled in systemd, but
  is now skipped at boot because its condition
  `ConditionPathExists=/sys/bus/platform/drivers/qcom-iris/aa00000.video-codec/core_state`
  is unmet — `core_state` was a sysfs node from the old Valve fork.
- **Still missing upstream:** Radxa's decode-order control
  (`V4L2_CID_MPEG_VIDEO_DEC_DISPLAY_DELAY`) is **not** in mainline Iris, so
  the driver still outputs in display order.

**Testing rules:** still keep clips tiny, wrap decoder/encoder calls in
`timeout -s KILL <seconds>`, and check `dmesg | grep -iE 'iris|smmu'`
afterwards until longer stress tests confirm no lingering firmware hangs.

## Who uses which path

- **Steam streaming** (`~/.local/share/Steam/steamrtarm64/streaming_client`):
  own V4L2 decoder (`CV4L2Accel`, `/dev/video-dec%d`) with DRM/EGL/Vulkan
  frame outputs.
- **Steam's CEF** (`steamrtarm64/libcef.so`, the steamwebhelper): built with
  `V4L2FlatStatefulVideoDecoder` / `V4L2FlatVideoDecoder`, so Steam's own
  browser can likely use Iris.
- **Arch Linux ARM Chromium** (157 in the env): only VA-API decoder classes,
  no V4L2 stateful decoder → software decode unless pointed at the patched
  VA-API driver. Upstream desktop Linux Chromium is built without
  `use_v4l2_codec`.
- **Flathub Chromium**: what Valve recommends (with
  `org.chromium.Chromium.Codecs` + `org.freedesktop.Platform.codecs-extra`
  for Widevine); VA-API only → software decode.
- **WebXR Chromium for the Frame**
  ([saphid/chromium-webxr-steam-frame](https://github.com/saphid/chromium-webxr-steam-frame)):
  GN args have `proprietary_codecs`/`ffmpeg_branding="Chrome"` but no V4L2 →
  software decode; no Widevine. Upstream WebXR on Linux lands in Chromium
  157 behind `--enable-features=OpenXR`.
- **Android apps (Lepton)**: `/dev/video-dec0` is not passed into the
  container.
  [steam-for-linux#13727](https://github.com/ValveSoftware/steam-for-linux/issues/13727)
  showed HEVC Main/Main10 hardware decode with an opt-in passthrough; Valve
  closed it as a duplicate of its own (empty) Lepton work item. Whirligig's
  Lepton build ships without GPU decoding.

There is hardly any public discussion of browser/VA-API decode on the Frame
(no Steam Frame forum hits for "vaapi" or "mpv"); what exists is about the
Iris crashes above.

## VA-API on top of V4L2: existing projects

None report testing on SM8650 / the Frame or on Valve's forked driver.

| Project | Scope |
|---|---|
| [radxa-pkg/qcom-va-driver](https://github.com/radxa-pkg/qcom-va-driver) | Iris-specific, stateful M2M. Decode H.264/HEVC/VP9/AV1, encode H.264/HEVC. Tested with FFmpeg, GStreamer, mpv, VLC, Chromium, Kodi on SC8280XP and X1E80100. Most mature and active. |
| [code002-2/sm8750-video-accel](https://github.com/code002-2/sm8750-video-accel) | Iris on SM8750 (mainline kernel): Radxa backend plus kernel patches and detection scripts. |
| [Halhadus/va-v4l2](https://github.com/Halhadus/va-v4l2) | Generic VA-API for stateful and stateless V4L2 (combines Radxa, vaapi-v4l2-bridge and omacom code); tested on poco-f5, rk3588. |
| [snowf14k3/venus-vaapi-driver](https://github.com/snowf14k3/venus-vaapi-driver) | Venus (the older Qualcomm block), stateful. |
| [Sky1-Linux/libva-v4l2-stateful](https://github.com/Sky1-Linux/libva-v4l2-stateful) | Generic stateful, aimed at Firefox/Chromium. |
| [mxsrc/libva-v4l2](https://github.com/mxsrc/libva-v4l2), [bootlin/libva-v4l2-request](https://github.com/bootlin/libva-v4l2-request) | Stateless (Request API) only. |

Both Iris projects (Radxa and sm8750-video-accel, which packages the Radxa
driver) depend on Radxa's kernel patch for decode-order output
(`V4L2_CID_MPEG_VIDEO_DEC_DISPLAY_DELAY`). Neither SteamOS nor mainline Iris
has it, so neither works unmodified on the Frame.

## Patched qcom-va-driver in an Arch env

Result: **VA-API hardware decode works in the env for H.264, HEVC, VP9, and
AV1, plus H.264/HEVC encode**, with three patches on top of upstream
`0980a1d` (rebased after SteamOS 0.5.10 switched to upstream `qcom-iris`).
Build, install, uninstall and usage instructions are in
[vaapi/README.md](vaapi/README.md); the patches are in `vaapi/patches/`, and
the patched tree is the `vaapi/qcom-va-driver` submodule. The host is
unchanged.

| Client | Result |
|---|---|
| FFmpeg `-hwaccel vaapi` | bit-exact vs. software for H.264 (with B-frames), HEVC, VP9 (3× consecutive), and AV1; 3× parallel decode clean |
| FFmpeg `h264_vaapi` / `hevc_vaapi` | works (60/60 valid frames at 720p) |
| mpv `--hwdec=vaapi-copy` | works for H.264, HEVC, VP9, and AV1 (`--hwdec=vaapi` zero-copy on EGL/Vulkan also verified) |
| GStreamer `va*dec` | `vah264dec`, `vah265dec`, `vavp9dec`, `vaav1dec` all work with `GST_VA_ALL_DRIVERS=1` |
| Chromium 157 | H.264, HEVC, VP9, and AV1 all hardware-decoded via Iris VA-API at full rate (240/240 frames, 0 damaged); BT.709 colours match software (±1) |

What is still patched on top of upstream (details in `vaapi/README.md`):

- **Display-order firmware:**
  - `DISPLAY_DELAY` is optional, and CAPTURE buffers are capped to the vb2
    limit.
  - A zero-reorder VUI is injected into the synthesized H.264/HEVC SPS.
    Without it the firmware held 16 pictures and syncs deadlocked.
  - A STOP/START drain is a last resort only, at end of stream. A
    mid-GOP drain destroys references and every later picture comes back as
    an error buffer.
- **Chromium:** never calls `vaSyncSurface`, and upstream finished every
  picture in `vaEndPicture`. On display-order kernels that meant one drain
  per frame, so all frames came out gray.
  - Now `vaEndPicture` only waits until the bitstream is consumed, and
    late pictures are copied in subsequent calls.
  - Surfaces reused while still withheld (after seeks) are detached instead
    of synced.
- **Encoder `S_PARM`:** mainline `qcom-iris` 7.2 accepts encoder
  `VIDIOC_S_PARM` on `OUTPUT_MPLANE` and returns `EINVAL` on
  `CAPTURE_MPLANE`; `CAPTURE` `EINVAL` is now ignored.

(The old SteamOS 0.4.5 workarounds — hiding VP9/encode and the cross-process
session lock — are no longer needed on `linux-72-deckard` and have been
removed.)

Previously (Chromium 156 / Mesa 26.2), Chromium's HW frames on zink used
BT.601 coefficients even for BT.709-tagged streams. Re-tested on Chromium
157 / Mesa 26.3.1 (both default GL/zink and `--use-angle=vulkan`): BT.709
SMPTE bars now match software decode within ±1 across all bars.
