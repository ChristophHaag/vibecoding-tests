# Video decode on the Steam Frame: VA-API, Vulkan Video, V4L2

Status as of 2026-10-27. Tested on SteamOS 0.4.5 (build 20261022), kernel
`linux-618-deckard`, inside an Arch Linux ARM64 env (`frame_arch.py`) and on
the host.

## Summary

| Path | Host (SteamOS) | Arch env | Why |
|---|---|---|---|
| VA-API | no | yes, with patched [qcom-va-driver](vaapi/README.md) | No VA driver ships for Adreno/msm; the patched Radxa driver adds H.264/HEVC decode on Iris |
| Vulkan Video | no | no | Turnip exposes no `VK_KHR_video_*` and no video queues |
| zink VA-API (on Vulkan Video) | no | no | Needs Mesa 27.0 *and* Vulkan Video in the driver; neither is present |
| V4L2 stateful M2M (`iris`) | yes | yes | The real hardware codec; decode works, encode crashed the firmware |

The only hardware video path is the Qualcomm **Iris** VPU via V4L2
memory-to-memory (stateful) devices. Anything that only knows VA-API (most
desktop Linux apps, stock Chromium) decodes in software, unless the patched
VA-API driver from [vaapi/](vaapi/README.md) is installed in the env.

## Hardware and devices

- SoC SM8650 (Snapdragon 8 Gen 3), GPU Adreno 750 (Turnip + zink in Mesa).
- Display/render node: `/dev/dri/card0`, `/dev/dri/renderD128`
  (`msm_dpu` display controller, Adreno for rendering).
- Video codec: `qcom-iris aa00000.video-codec`, firmware `vpu33_4v.mbn`.
  - `/dev/video-dec0` → `qcom-iris-decoder` (stable alias; the `/dev/videoN`
    number can change across boots)
  - `/dev/video-enc0` → `qcom-iris-encoder`
- Many other `/dev/video*` nodes are camera ISP (`msm_vfe*`) and a
  `v4l2loopback` device named `SteamVR`; they are not codecs.
- The env gets the codec nodes passed through (accessible to the user).

## Why VA-API does not work

- `vainfo` → `vaInitialize failed with error code -1 (unknown libva error)`
  on both wayland and drm displays.
- libva picks its driver from the DRM driver name (`msm`); there is no
  `msm_drv_video.so` (or any VA driver for Adreno) in Mesa. Mesa's Gallium
  VA frontend only has drivers for radeonsi, r600, nouveau, virtio_gpu and
  d3d12 — freedreno has no video support because the GPU does not decode
  video; the separate Iris block does.
- `LIBVA_DRIVER_NAME=zink` does not help: in Mesa ≤ 26.x zink has no VA
  driver.
- Host: SteamOS ships `libva` 2.21 but **no `*_drv_video.so` at all**.
  Host Mesa is Valve's `deckard-mesa` 26.3.0-devel.
- Flatpak GL runtimes use upstream Mesa → same situation (no Flatpaks were
  installed on the tested host).
- `libva-v4l2-request` (Bootlin) does not apply: it is for *stateless*
  decoders (Hantro, Cedrus, rkvdec); Iris is *stateful*.

## Why Vulkan Video does not work

- `vulkaninfo` on host (Mesa 26.3.0-devel, Vulkan 1.4.362) and in the env
  (Mesa 26.2.5): zero `VK_KHR_video_*` extensions; queue families only have
  graphics/compute/transfer/sparse flags.
- GStreamer on the host lists `vulkanh264dec`/`vulkanh265dec`; those are
  generic plugin elements and fail without driver support.

## zink VA-API on top of Vulkan Video

Merged to Mesa main on 2026-10-16 for **Mesa 27.0** (Q1 2027), by Mike
Blumenkrantz (Valve) and David Airlie (Red Hat), MR
[mesa!31517](https://gitlab.freedesktop.org/mesa/mesa/-/merge_requests/31517).
Initially H.264 decode only, mostly tested on RADV. It cannot help on the
Frame until Turnip implements Vulkan Video, which would mean wiring the
separate Iris block into the Vulkan driver — nothing indicates that is
planned.

## What works: V4L2 M2M (Iris)

Decoders exposed by FFmpeg (`ffmpeg -decoders | grep v4l2m2m`): h263, h264,
hevc, mpeg1/2/4, vc1, vp8, vp9 (`*_v4l2m2m`). Encoders: h263, h264, hevc,
mpeg4, vp8. What the firmware really accepts is narrower; check with
`v4l2-ctl -d /dev/video-dec0 --list-formats-out`.

Tested in the env (FFmpeg 9.0.2):

```sh
steam_frame/frame-env.sh enter -- bash -c '
  cd /tmp
  timeout -s KILL 20 ffmpeg -hide_banner -loglevel error -y -f lavfi \
    -i testsrc2=size=1280x720:rate=30 -t 3 -c:v libx264 -preset ultrafast \
    -pix_fmt yuv420p t.mp4
  timeout -s KILL 10 ffmpeg -hide_banner -c:v h264_v4l2m2m -i t.mp4 -f null -
  rm -f t.mp4'
```

- **H.264 decode: works.** `Using device /dev/video-dec0`, `driver
  'iris_driver' on card 'iris_decoder' in mplane mode`, NV12 output; 90
  frames of 720p at ~50× realtime.
- **H.264 encode (`h264_v4l2m2m`, 720p NV12): crashed the VPU firmware**
  (`qcom-iris … received system error of type 0x5000003`, then firmware
  reload). FFmpeg hung in a futex and ignored SIGTERM; it had to be
  `kill -9`ed. Happened twice in a row.

Other V4L2 consumers (untested here):

- GStreamer `v4l2h264dec` / `v4l2h265dec` / `v4l2vp9dec` (host has
  gst-plugins-good 1.24.2).
- mpv `--hwdec=v4l2m2m-copy`; Firefox can use V4L2 M2M through its FFmpeg
  path according to the sm8750 project below.

## Known Iris driver/firmware problems

The Frame does **not** run the upstream `drivers/media/platform/qcom/iris`
driver. It runs Valve's fork of an early (2023 RFC) version under
`drivers/media/platform/qcom/vcodec/iris`; Valve's 7.2 kernel ships the same
fork, so upstream fixes from 6.19–7.1 are missing.

- [ValveSoftware/SteamOS#2865](https://github.com/ValveSoftware/SteamOS/issues/2865):
  every second VP9 session crashes the firmware (`0x5000003`); H.264 was
  10/10 clean. Killing the hung process afterwards can oops the kernel and
  hard-reboot the headset. Same error seen on Snapdragon X Elite laptops
  with Firefox/YouTube.
- [ValveSoftware/SteamOS#2902](https://github.com/ValveSoftware/SteamOS/issues/2902)
  ([repro](https://github.com/utrack/issue-report-steam-frame-vpu-crashes)):
  parallel H.264 sessions or rapid open/close cause SMMU faults, app
  segfaults, firmware crashes and a NULL deref in `vidc_close`. Missing
  upstream fixes: `8fc707d13df5`, `3d9593ad1a58`.
- SteamOS ships `iris-driver-rebind.service`
  (`/usr/lib/deckard-hw-support/iris_driver_rebind`), which rebinds the
  driver when it sees `CORE_DEINIT` — Valve knows the firmware falls over.

**Testing rules:** keep clips tiny, wrap every decoder/encoder call in
`timeout -s KILL <seconds>`, and check `dmesg | grep -i iris` afterwards. A
plain `timeout` (SIGTERM) does not stop a hung process and just burns the
whole outer timeout. Avoid VP9 and the encoder unless that is what you are
testing; expect a possible reboot.

## Who uses which path

- **Steam streaming** (`~/.local/share/Steam/steamrtarm64/streaming_client`):
  own V4L2 decoder (`CV4L2Accel`, `/dev/video-dec%d`) with DRM/EGL/Vulkan
  frame outputs.
- **Steam's CEF** (`steamrtarm64/libcef.so`, the steamwebhelper): built with
  `V4L2FlatStatefulVideoDecoder` / `V4L2FlatVideoDecoder`, so Steam's own
  browser can likely use Iris.
- **Arch Linux ARM Chromium** (156 in the env): only VA-API decoder classes,
  no V4L2 stateful decoder → software decode (string inspection, not a
  playback test). Upstream desktop Linux Chromium is built without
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

## Trial: patched qcom-va-driver in an Arch env

Result: **VA-API hardware decode works in the env for H.264 and HEVC** with
four patches on top of upstream `51df9a5`. Build, install, uninstall and usage
instructions are in [vaapi/README.md](vaapi/README.md); the patches are in
`vaapi/patches/`, and the patched tree is the `vaapi/qcom-va-driver` submodule.
The host is unchanged, and the driver is not installed by default.

| Client | Result |
|---|---|
| FFmpeg `-hwaccel vaapi` | bit-exact vs. software (H.264 with/without B-frames, HEVC, up to 1080p) |
| mpv `--hwdec=vaapi`/`vaapi-copy` | works, zero-copy on zink EGL and Vulkan |
| GStreamer `vah264dec`/`vah265dec` | works with `GST_VA_ALL_DRIVERS=1` |
| Chromium 156 | H.264 and HEVC at full rate, seeking OK; colour matrix wrong (below) |

What had to change (details in `vaapi/README.md`):

- **Hide crashing features:** VP9 and encode are no longer advertised
  (opt-in variables exist). Apps pick HW decode from the advertised profiles.
- **One session at a time:** a cross-process `flock` serialises sessions,
  with a short cooldown ([ValveSoftware/SteamOS#2902](https://github.com/ValveSoftware/SteamOS/issues/2902)). If the lock is busy, `vaCreateContext`
  returns `HW_BUSY` and the client falls back to software.
- **Display-order firmware:**
  - Missing controls are optional, and CAPTURE buffers are capped to the
    vb2 limit.
  - A zero-reorder VUI is injected into the SPS the driver synthesises.
    Without it the firmware held 16 pictures and syncs deadlocked.
  - A STOP/START drain is a last resort only, at end of stream. A
    mid-GOP drain destroys references and every later picture comes back as
    an error buffer.
- **Chromium:** never calls `vaSyncSurface`, and upstream finished every
  picture in `vaEndPicture`. On this kernel that meant one drain per frame,
  so all frames came out gray.
  - Now `vaEndPicture` only waits until the bitstream is consumed, and
    late pictures are copied in subsequent calls.
  - Surfaces reused while still withheld (after seeks) are detached instead
    of synced.

Open issue, deferred: Chromium's HW frames on zink are colour-converted as
if BT.601, even for BT.709-tagged streams (bars: green 14/222/4 HW vs 0/189/0
SW). Untagged clips are also ~16 levels off. The decoded pixels are correct
(FFmpeg is bit-exact; grey/black/white match), so the suspect is Chromium's
NV12 dmabuf import on zink (`EGL_YUV_COLOR_SPACE_HINT_EXT`). Next step: try
`--use-angle=vulkan` and compare with mpv on the same clip.
