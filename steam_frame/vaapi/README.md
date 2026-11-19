# VA-API on the Steam Frame: patched qcom-va-driver

Hardware video decode and encode for VA-API applications (FFmpeg, mpv,
GStreamer, Chromium) on the Steam Frame, built inside an Arch ARM64 env. It
is [radxa-pkg/qcom-va-driver](https://github.com/radxa-pkg/qcom-va-driver),
a VA-API backend for the Qualcomm Iris V4L2 stateful codec, plus three
patches that make it work on SteamOS's upstream 7.2 Iris kernel, which lacks
the upstream driver's out-of-tree decode-order kernel patches. Background on
why there is no VA-API otherwise: [../VIDEO_DECODE.md](../VIDEO_DECODE.md).

Status as of 2026-11-19 on SteamOS 0.5.10 (`linux-72-deckard`, upstream
`qcom-iris`), Arch env with Mesa 26.3.1 (zink), libva 2.24.1, FFmpeg 9.0.2,
mpv 0.42, GStreamer 1.28.9, Chromium 157.

| What | Result |
|---|---|
| `vainfo` | H.264 CB/Main/High, HEVC Main/Main10, VP9 Profile 0/2, and AV1 Profile 0 decode; H.264 and HEVC encode |
| FFmpeg `-hwaccel vaapi` | bit-exact vs. software for H.264 (with B-frames), HEVC, VP9 (3× consecutive), and AV1 (720p); 3× parallel decode (H.264 + HEVC + AV1) clean |
| FFmpeg `h264_vaapi` / `hevc_vaapi` | works (720p, 60/60 valid frames) |
| mpv `--hwdec=vaapi-copy` | works for H.264, HEVC, VP9, and AV1 (`--hwdec=vaapi` zero-copy on EGL/Vulkan also verified on 6.18) |
| GStreamer `va*dec` | `vah264dec`, `vah265dec`, `vavp9dec`, `vaav1dec` all work (need `GST_VA_ALL_DRIVERS=1`) |
| Chromium 157 | H.264, HEVC, VP9, and AV1 all hardware-decoded via Iris VA-API at full rate (4 sessions, 240/240 frames, 0 damaged); BT.709 colours match software (±1) |

## Layout

- `qcom-va-driver/`: git submodule. Branch `steam-frame` = upstream
  `0980a1d` plus the three patch commits. The commits exist only in this
  local checkout until they are pushed to a fork; the submodule URL points to
  upstream.
- `patches/`: the same three commits as `git format-patch` files. Use these
  to reproduce on a fresh upstream clone.

| Patch | Why |
|---|---|
| 0001 Support Iris kernels without the decode-order patches | Mainline Iris in SteamOS 7.2 has no `DISPLAY_DELAY` and vb2 caps CAPTURE at 32; the firmware outputs in display order |
| 0002 Keep Chromium off the drain path on display-order kernels | Chromium never calls `vaSyncSurface`; without this every picture after the first became a gray error frame |
| 0003 encoder: allow CAPTURE S_PARM EINVAL on mainline Iris | Mainline `qcom-iris` 7.2 accepts encoder `VIDIOC_S_PARM` on `OUTPUT_MPLANE` and returns `EINVAL` on `CAPTURE_MPLANE` |

(On SteamOS 0.4.5 / `linux-618-deckard`, two additional workaround patches
hid VP9/encode and serialized decode sessions across processes to avoid
firmware crashes in Valve's old `vcodec/iris` fork. Those workarounds were
removed after SteamOS 0.5.10 switched to upstream `qcom-iris`.)

## Build and test inside the env

All commands below run inside the env (`steam_frame/frame-env.sh enter`), unless
marked "on the PC". Paths assume `~/src`.

Install build dependencies and test tools:

```sh
sudo pacman -S --needed base-devel git meson pkgconf libva libdrm libva-utils ffmpeg mpv gstreamer gst-plugins-bad
```

On the PC, from the repository root, copy the patches into the env:

```sh
tar -C steam_frame/vaapi -c patches | steam_frame/frame-env.sh enter -- bash -c 'mkdir -p ~/src/qcom-va-patches && tar -C ~/src/qcom-va-patches --strip-components=1 -x'
```

Get the upstream source at the tested base commit and apply the patches. The
`-c user.*` options are only needed if git has no identity configured in the
env:

```sh
git clone https://github.com/radxa-pkg/qcom-va-driver ~/src/qcom-va-driver
```

```sh
git -C ~/src/qcom-va-driver checkout -b steam-frame 0980a1d
```

```sh
git -C ~/src/qcom-va-driver -c user.name=local -c user.email=local@localhost am ~/src/qcom-va-patches/*.patch
```

Configure and build. CDSP VPP, Vulkan VPP and the GPU copy path are disabled:
they are not needed for decode and were not tested on the Frame.

```sh
meson setup ~/src/qcom-va-driver/build ~/src/qcom-va-driver --prefix=/usr --buildtype=release -Dcdsp_vpp=disabled -Dvulkan_vpp=disabled -Dgpu_copy=disabled
```

```sh
meson compile -C ~/src/qcom-va-driver/build
```

Use it directly from the build directory without installing system-wide.
Adding an `msm_drv_video.so` symlink in the build directory lets libva
auto-select it with only `LIBVA_DRIVERS_PATH` (no `LIBVA_DRIVER_NAME`
needed):

```sh
ln -sf qcom_drv_video.so ~/src/qcom-va-driver/build/msm_drv_video.so
```

```sh
LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build vainfo
```

Short decode test with a hard-kill timeout. Always use `timeout -s KILL` for
Iris experiments: after a firmware crash the process hangs. Pass
`-hwaccel_device` explicitly: over SSH FFmpeg otherwise tries the X11
display first and fails to initialise VA-API.

```sh
ffmpeg -v error -f lavfi -i testsrc2=s=1920x1080:r=30:d=4 -c:v libx264 -bf 2 -pix_fmt yuv420p -y /tmp/test.mp4
```

```sh
LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build timeout -s KILL 20 ffmpeg -y -v error -hwaccel vaapi -hwaccel_device /dev/dri/renderD128 -i /tmp/test.mp4 -f framemd5 /tmp/hw.md5
```

```sh
timeout -s KILL 20 ffmpeg -y -v error -i /tmp/test.mp4 -pix_fmt nv12 -f framemd5 /tmp/sw.md5
```

```sh
diff <(grep -v '^#' /tmp/sw.md5) <(grep -v '^#' /tmp/hw.md5) && echo bit-exact
```

Afterwards check the kernel log for new `qcom-iris` errors (works without root):

```sh
dmesg | grep -i -E 'iris|smmu' | tail
```

## Optional: system-wide install and uninstall

Prefer keeping the driver in `~/src/qcom-va-driver/build` and setting
`LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build` (above). If you do want
to install it system-wide in the env (writes `/usr/lib/dri/qcom_drv_video.so`,
`/usr/lib/dri/msm_drv_video.so`, `/usr/lib/dri/v4l2_drv_video.so`, and
README/LICENSE under `/usr/share`), stage to `/tmp` first so `meson install`
does not need container-root write access to `~/src`:

```sh
DESTDIR=/tmp/qcom-va-stage meson install --no-rebuild -C ~/src/qcom-va-driver/build
sudo cp -a /tmp/qcom-va-stage/. /
rm -rf /tmp/qcom-va-stage
```

```sh
vainfo
```

Uninstall:

```sh
sudo rm -f /usr/lib/dri/qcom_drv_video.so /usr/lib/dri/msm_drv_video.so /usr/lib/dri/v4l2_drv_video.so /usr/share/doc/qcom-va-driver/README.md /usr/share/licenses/qcom-va-driver/LICENSE
```

Update after changing the patches: rebuild with `meson compile` (above), then
install again.

## Using it

Prefix each command with `LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build`
(with the `msm_drv_video.so` symlink created above; omit if installed
system-wide).

```sh
mpv --hwdec=vaapi /tmp/test.mp4
```

```sh
mpv --hwdec=vaapi-copy /tmp/test.mp4
```

```sh
GST_VA_ALL_DRIVERS=1 gst-launch-1.0 filesrc location=/tmp/test.mp4 ! qtdemux ! h264parse ! vah264dec ! autovideosink
```

Chromium needs the VA-API features enabled and the driver allow-list bypassed
(`VaapiIgnoreDriverChecks`):

```sh
chromium --ozone-platform=wayland --enable-features=VaapiVideoDecoder,VaapiIgnoreDriverChecks,AcceleratedVideoDecodeLinuxGL,AcceleratedVideoDecodeLinuxZeroCopyGL
```

Check `chrome://media-internals` for `VaapiVideoDecoder`/`VideoDecoderPipeline`.
With `--enable-logging=stderr` and `IRIS_VAAPI_DEBUG=1`, `replaced damaged
picture` lines mean the firmware returned error buffers (gray frames).

`mpv --hwdec=vaapi --vo=null` does nothing (there is no interop without a real
output). The "surface pixel format does not match RT format" and "unsupported
profile" messages mpv logs while probing are harmless.

## Environment variables

| Variable | Default | Effect |
|---|---|---|
| `IRIS_VAAPI_DRAIN_MS` | 150 | `vaSyncSurface` stall before a STOP/START drain (end of stream) |
| `IRIS_VAAPI_SETTLE_MS` | 100 | max wait in `vaEndPicture` for Chromium-style exported surfaces |
| `IRIS_VAAPI_NO_VUI_REORDER=1` | off | do not inject the zero-reorder VUI into the synthesized SPS |
| `IRIS_VAAPI_DEBUG=1` | off | upstream trace output (submit/decoded tokens, drains, settles) |
| `IRIS_VAAPI_DUMP=FILE` | off | upstream: dump the bitstream sent to Iris |
| `LIBVA_DRIVERS_PATH`, `LIBVA_DRIVER_NAME=qcom` | | libva: driver location/name (name not needed with the `msm_drv_video.so` symlink or once installed) |

## How it works on SteamOS's kernel

- Upstream requires its kernel patch 0001 (decode-order output via
  `V4L2_CID_MPEG_VIDEO_DEC_DISPLAY_DELAY`). Mainline Iris does not have it
  either (checked 2026-11-19 on `linux-72-deckard`), and neither do the other
  Iris VA-API projects
  ([code002-2/sm8750-video-accel](https://github.com/code002-2/sm8750-video-accel)
  ships the same kernel patches). Without it, the firmware outputs in display
  order and withholds pictures for reordering.
- The driver synthesizes the SPS from VA parameters (level 5.1, no VUI). The
  firmware then inferred a 16-frame reorder window and `vaSyncSurface`
  deadlocked. Patch 0001 injects a VUI with `max_num_reorder_frames=0`
  (HEVC: `sps_max_num_reorder_pics=0`). This affects output only, not
  reconstruction. The firmware still lags about two pictures on B-frame
  streams.
- End of stream: FFmpeg syncs the last withheld pictures, so after a stall
  the driver issues `V4L2_DEC_CMD_STOP`, waits for `LAST`, then `START`. A
  drain in the middle of a GOP drops the firmware's references (HEVC: 3/60
  frames correct), so it is only a last resort.
- Chromium imports every surface once and never syncs. Upstream completed
  the picture inside `vaEndPicture`, which here meant a drain on every
  picture. Patch 0002 waits only until the firmware has consumed the
  bitstream (`settle`) and copies later-released pictures into the exported
  buffer during subsequent calls. Reusing a still-withheld surface detaches
  it instead of syncing (Chromium drops preroll frames after seeks).
- Encoder frame rate: mainline `qcom-iris` 7.2 accepts encoder `VIDIOC_S_PARM`
  on `OUTPUT_MPLANE` and returns `EINVAL` on `CAPTURE_MPLANE`. Patch 0003 sets
  `OUTPUT` first and ignores `EINVAL` on `CAPTURE`.

## Caveats and open issues

- **Chromium colours (resolved on Chromium 157 / Mesa 26.3.1):** the earlier
  BT.709→BT.601 matrix mismatch seen on Chromium 156 / Mesa 26.2 is gone;
  BT.709 SMPTE bars now match software decode within ±1 on both default
  GL/zink and `--use-angle=vulkan`.
- Chromium: the last ~2 pictures of a stream are only finished when the
  context is destroyed. Pictures are copied by the CPU into Chromium's
  buffers (~0.2-1 ms per 1080p frame).
- A firmware crash still hangs the process. Kill with `timeout -s KILL`,
  check `dmesg`.

## Working on the patches

Edit and commit in the submodule (`steam_frame/vaapi/qcom-va-driver`, branch
`steam-frame`), then regenerate the patch files from the repository root:

```sh
rm -f steam_frame/vaapi/patches/*.patch
```

```sh
git -C steam_frame/vaapi/qcom-va-driver format-patch -o ../patches 0980a1d..steam-frame
```

To build that checkout instead of the patch files, on the PC stream it into
the env:

```sh
git -C steam_frame/vaapi/qcom-va-driver archive --prefix=qcom-va-driver/ steam-frame | steam_frame/frame-env.sh enter -- bash -c 'mkdir -p ~/src && tar -C ~/src -x'
```
