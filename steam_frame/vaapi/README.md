# VA-API on the Steam Frame: patched qcom-va-driver

Hardware video decode for VA-API applications (FFmpeg, mpv, GStreamer,
Chromium) on the Steam Frame, built inside an Arch ARM64 env. It is
[radxa-pkg/qcom-va-driver](https://github.com/radxa-pkg/qcom-va-driver),
a VA-API backend for the Qualcomm Iris V4L2 stateful codec, plus four patches
that make it work on SteamOS's kernel, which lacks the upstream driver's
kernel patches, and that avoid known firmware crashes. Background on why
there is no VA-API otherwise: [../VIDEO_DECODE.md](../VIDEO_DECODE.md).

Status as of 2026-10-27, SteamOS kernel 6.18 (`linux-618-deckard`), Arch env
with Mesa 26.2 (zink), libva 2.24, FFmpeg 9.0, mpv 0.41, GStreamer 1.28,
Chromium 156.

| What | Result |
|---|---|
| `vainfo` | H.264 CB/Main/High and HEVC Main/Main10 decode (VP9, encode hidden; AV1 not in this decoder) |
| FFmpeg `-hwaccel vaapi` | bit-exact vs. software for H.264 (with/without B-frames) and HEVC, 720p and 1080p |
| mpv `--hwdec=vaapi` / `vaapi-copy` | works, zero-copy on EGL (zink) and Vulkan/libplacebo; ~0.5 s vs 1.6 s CPU for 4 s of 1080p |
| GStreamer `vah264dec` / `vah265dec` | works (needs `GST_VA_ALL_DRIVERS=1`); 1080p at ~300 fps |
| Chromium | H.264 and HEVC at full rate, seeking OK; colours slightly off (see Caveats) |
| Second decoder at the same time | falls back to software by design (session lock) |

## Layout

- `qcom-va-driver/`: git submodule. Branch `steam-frame` = upstream
  `51df9a5` plus the four patch commits. The commits exist only in this
  local checkout until they are pushed to a fork; the submodule URL points to
  upstream.
- `patches/`: the same four commits as `git format-patch` files. Use these
  to reproduce on a fresh upstream clone.

| Patch | Why |
|---|---|
| 0001 Hide codecs and the encoder that crash Steam Frame firmware | VP9 second session ([ValveSoftware/SteamOS#2865](https://github.com/ValveSoftware/SteamOS/issues/2865)) and encode crash the firmware; apps choose HW decode from the advertised profiles |
| 0002 Serialize decode sessions across processes | parallel/rapid sessions cause SMMU faults and oopses ([ValveSoftware/SteamOS#2902](https://github.com/ValveSoftware/SteamOS/issues/2902)); a busy lock makes clients fall back to software |
| 0003 Support Iris kernels without the decode-order patches | SteamOS has no `DISPLAY_DELAY`, no `MIN_BUFFERS_FOR_CAPTURE`, and vb2 caps CAPTURE at 32; the firmware outputs in display order |
| 0004 Keep Chromium off the drain path on display-order kernels | Chromium never calls `vaSyncSurface`; without this every picture after the first became a gray error frame |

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
git -C ~/src/qcom-va-driver checkout -b steam-frame 51df9a5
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

Try it without installing. The build directory only has
`v4l2_drv_video.so`, so name it explicitly. The installed `msm_drv_video.so`
symlink makes this unnecessary later:

```sh
LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build LIBVA_DRIVER_NAME=v4l2 vainfo
```

Short decode test with a hard-kill timeout. Always use `timeout -s KILL` for
Iris experiments: after a firmware crash the process hangs. Pass
`-hwaccel_device` explicitly: over SSH FFmpeg otherwise tries the X11
display first and fails to initialise VA-API.

```sh
ffmpeg -v error -f lavfi -i testsrc2=s=1920x1080:r=30:d=4 -c:v libx264 -bf 2 -pix_fmt yuv420p -y /tmp/test.mp4
```

```sh
LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build LIBVA_DRIVER_NAME=v4l2 timeout -s KILL 20 ffmpeg -y -v error -hwaccel vaapi -hwaccel_device /dev/dri/renderD128 -i /tmp/test.mp4 -f framemd5 /tmp/hw.md5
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

## Install and uninstall

Install system-wide in the env. This writes `/usr/lib/dri/v4l2_drv_video.so`,
the `/usr/lib/dri/msm_drv_video.so` symlink, and README/LICENSE under
`/usr/share`. After that, VA-API applications use it without any environment
variables.

```sh
sudo meson install -C ~/src/qcom-va-driver/build
```

```sh
vainfo
```

Uninstall. `meson install` records the installed files in the build
directory's install log, so keep the build directory:

```sh
sudo ninja -C ~/src/qcom-va-driver/build uninstall
```

If the build directory is gone, remove the files directly:

```sh
sudo rm -f /usr/lib/dri/v4l2_drv_video.so /usr/lib/dri/msm_drv_video.so /usr/share/doc/qcom-va-driver/README.md /usr/share/licenses/qcom-va-driver/LICENSE
```

Update after changing the patches: rebuild with `meson compile` (above), then
install again.

## Using it

Without installing, prefix each command with
`LIBVA_DRIVERS_PATH=$HOME/src/qcom-va-driver/build LIBVA_DRIVER_NAME=v4l2`.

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
| `IRIS_VAAPI_ENABLE_VP9=1` | off | advertise VP9 (crashes firmware on the second session) |
| `IRIS_VAAPI_ENABLE_ENCODE=1` | off | expose the H.264/HEVC encoder (crashed the firmware in tests) |
| `IRIS_VAAPI_DISABLE_HEVC=1` | off | hide HEVC |
| `IRIS_VAAPI_NO_SESSION_LOCK=1` | off | allow parallel sessions (risks SMMU faults) |
| `IRIS_VAAPI_SESSION_WAIT_MS` | 1000 | how long `vaCreateContext` waits for the lock before `HW_BUSY` |
| `IRIS_VAAPI_SESSION_COOLDOWN_MS` | 500 | minimum gap between one session closing and the next opening |
| `IRIS_VAAPI_DRAIN_MS` | 150 | `vaSyncSurface` stall before a STOP/START drain (end of stream) |
| `IRIS_VAAPI_SETTLE_MS` | 100 | max wait in `vaEndPicture` for Chromium-style exported surfaces |
| `IRIS_VAAPI_NO_VUI_REORDER=1` | off | do not inject the zero-reorder VUI into the synthesized SPS |
| `IRIS_VAAPI_DEBUG=1` | off | upstream trace output (submit/decoded tokens, drains, settles) |
| `IRIS_VAAPI_DUMP=FILE` | off | upstream: dump the bitstream sent to Iris |
| `LIBVA_DRIVERS_PATH`, `LIBVA_DRIVER_NAME=v4l2` | | libva: driver location/name (name not needed once installed) |

## How it works on SteamOS's kernel

- Upstream requires its kernel patch 0001 (decode-order output via
  `V4L2_CID_MPEG_VIDEO_DEC_DISPLAY_DELAY`). Mainline Iris does not have it
  either (checked 2026-10-27), and neither do the other Iris VA-API projects
  ([code002-2/sm8750-video-accel](https://github.com/code002-2/sm8750-video-accel)
  ships the same kernel patches). Without it, the firmware outputs in display
  order and withholds pictures for reordering.
- The driver synthesizes the SPS from VA parameters (level 5.1, no VUI). The
  firmware then inferred a 16-frame reorder window and `vaSyncSurface`
  deadlocked. Patch 0003 injects a VUI with `max_num_reorder_frames=0`
  (HEVC: `sps_max_num_reorder_pics=0`). This affects output only, not
  reconstruction. The firmware still lags about two pictures on B-frame
  streams.
- End of stream: FFmpeg syncs the last withheld pictures, so after a stall
  the driver issues `V4L2_DEC_CMD_STOP`, waits for `LAST`, then `START`. A
  drain in the middle of a GOP drops the firmware's references (HEVC: 3/60
  frames correct), so it is only a last resort.
- Chromium imports every surface once and never syncs. Upstream completed
  the picture inside `vaEndPicture`, which here meant a drain on every
  picture. Patch 0004 waits only until the firmware has consumed the
  bitstream (`settle`) and copies later-released pictures into the exported
  buffer during subsequent calls. Reusing a still-withheld surface detaches
  it instead of syncing (Chromium drops preroll frames after seeks).

## Caveats and open issues

- **Chromium colours:** tested on zink, Chromium's hardware frames look
  like they're converted with BT.601 coefficients even when the stream is
  tagged BT.709. SMPTE bars: green 14/222/4 HW vs 0/189/0 SW, red 172/0/1 vs
  188/0/0. Grey and black/white match exactly, and FFmpeg is bit-exact, so
  the decoded pixels are right. The likely cause is the NV12 dmabuf→GL import
  in Chromium/Mesa (zink) ignoring the colour-space hint. Untagged clips
  additionally differ by ~16 levels from Chromium's software path. Not
  investigated further. Ideas: `--use-angle=vulkan`, check which
  `EGL_YUV_COLOR_SPACE_HINT_EXT` Chromium passes and whether zink honours
  it.
- Chromium: the last ~2 pictures of a stream are only finished when the
  context is destroyed. Pictures are copied by the CPU into Chromium's
  buffers (~0.2-1 ms per 1080p frame).
- Only one hardware decode session at a time. The second player or tab
  decodes in software.
- VP9 is hidden. AV1 does not exist on this decoder. Encode is hidden.
- A firmware crash still hangs the process. Kill with `timeout -s KILL`,
  check `dmesg`; killing a wedged process may oops or reboot the device.

## Working on the patches

Edit and commit in the submodule (`steam_frame/vaapi/qcom-va-driver`, branch
`steam-frame`), then regenerate the patch files from the repository root:

```sh
rm -f steam_frame/vaapi/patches/*.patch
```

```sh
git -C steam_frame/vaapi/qcom-va-driver format-patch -o ../patches 51df9a5..steam-frame
```

To build that checkout instead of the patch files, on the PC stream it into
the env:

```sh
git -C steam_frame/vaapi/qcom-va-driver archive --prefix=qcom-va-driver/ steam-frame | steam_frame/frame-env.sh enter -- bash -c 'mkdir -p ~/src && tar -C ~/src -x'
```
