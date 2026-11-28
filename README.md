# zero-camera

CCTV-style camera on a **Radxa Zero 3W** (RK3566) with a **Sony IMX415** module:

- 1080p30 H.264 live stream (hardware encoder): WebRTC in a browser, RTSP for VLC/NVRs, HLS
- Live picture on the HDMI screen (no desktop needed), with a touch control bar: Night, Snapshot, Record, Files (gallery with photo view and video playback)
- Live colour tuning from a web page (brightness, contrast, saturation, hue, white balance, mirror/flip)
- Board LED as status light: blinking until the stream is up, off while it runs, blinking again if it fails

| URL | What |
|---|---|
| `http://<board>:8889/cam` | Live view (WebRTC, low latency) |
| `rtsp://<board>:8554/cam` | RTSP (VLC, NVR) |
| `http://<board>:8888/cam` | HLS |
| `http://<board>:8080` | Tuning page |

Clone with the overlay submodule:

```sh
git clone --recursive https://github.com/timothyhalim/zero-camera.git
```

## Layout

| Path | Role |
|---|---|
| `overlay/` | Device-tree overlay for the IMX415 (submodule, [radxa-zero-3w-imx-415](https://github.com/timothyhalim/radxa-zero-3w-imx-415)) |
| `aiqd/` | 3A daemon (auto exposure / white balance) replacing Rockchip's `rkaiq_3A_server`, plus a live control socket |
| `streaming/` | mediamtx config + service, udev rule for the hardware codec |
| `tuning/` | Tuning web page and helpers (`iq-apply`, `iq-snap`) |
| `screen/` | Touch UI on the HDMI screen (`camui.py`) |
| `board/` | Board LED status rule |

## How it fits together

```
IMX415 --MIPI 4 lanes--> csi2_dphy0 --> ISP (rkisp)
                                         |- mainpath /dev/video0 1080p NV12 -> mpph264enc -> mediamtx -> WebRTC/RTSP/HLS
                                         '- selfpath /dev/video1 800x480    -> camui (text overlays + touch) -> kmssink -> HDMI screen
aiqd <-- 3A stats/params (/dev/video8, video9) --> ISP;  iq-web --/run/aiqd/aiqd.sock--> aiqd
```

## Install

Commands run on the board as user `radxa` unless noted. Times are for a Zero 3W.

### 1. OS (~15 min)

Flash **Armbian, Ubuntu 26.04 Minimal, vendor kernel 6.1** for the Radxa Zero 3. The vendor (Rockchip BSP) kernel is required: mainline has no ISP, VICAP or IMX415 driver.

Check `/boot/armbianEnv.txt` has `fdtfile=rockchip/rk3566-radxa-zero3.dtb` (the image sets it). Without it the board will not boot the vendor kernel.

### 2. Overlay (~2 min)

```sh
sudo armbian-add-overlay overlay/imx_415.dts
sudo reboot
```

Check: `dmesg | grep imx415` shows `Detected imx415 id 0000e0`.

### 3. Packages (~10 min)

```sh
sudo apt update
sudo apt install -y git cmake meson ninja-build pkg-config build-essential libdrm-dev libdrm2 \
  libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev gstreamer1.0-tools \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-rtsp \
  v4l-utils i2c-tools python3
```

### 4. rkaiq (3A library) and tuning file (~5 min)

```sh
cd /tmp
wget https://dl.radxa.com/tools/windows/camera_engine_rkaiq_rk3568_rkaiq_v6.9.0_arm64.deb
sudo apt install -y ./camera_engine_rkaiq_rk3568_rkaiq_v6.9.0_arm64.deb

IQ=/etc/iqfiles/imx415_CMK-OT2022-PX1_IR0147-50IRC-8M-F20.json
sudo wget -O $IQ "https://gitlab.com/firefly-linux/external/camera_engine_rkaiq/-/raw/rk356x/firefly-5.10/rkaiq/iqfiles/isp21/imx415_CMK-OT2022-PX1_IR0147-50IRC-8M-F20.json"
# rkaiq looks for <sensor>_<module>_<lens>.json; module/lens names come from the overlay
sudo ln -sf $(basename $IQ) /etc/iqfiles/imx415_RADXA-CAMERA-4K_default.json
# fixed 30 fps: by default auto exposure drops to 20 fps in low light
sudo python3 - $IQ <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
m = d["main_scene"][0]["sub_scene"][0]["scene_isp21"]["ae_calib"]["CommCtrl"]["AecFrameRateMode"]
m["isFpsFix"], m["FpsValue"] = 1, 30
json.dump(d, open(sys.argv[1], "w"), indent="\t")
EOF
sudo cp $IQ ${IQ%.json}.json.baseline        # what "Reset to baseline" restores
sudo chgrp video $IQ && sudo chmod 664 $IQ   # tuning page saves here
```

The tuning file was made for a different IMX415 module, so colours are close but not perfect; tune them on the web page.

### 5. Hardware codec: MPP, librga, GStreamer plugin (~25 min, mostly compiling)

```sh
mkdir -p ~/build && cd ~/build
git clone -b develop --depth=1 https://github.com/rockchip-linux/mpp.git
cmake -S mpp -B mpp/b -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON -DBUILD_TEST=OFF
make -C mpp/b -j4 && sudo make -C mpp/b install && sudo ldconfig

git clone -b linux-rga-multi --depth=1 https://github.com/JeffyCN/mirrors.git rga
meson setup rga/build rga --prefix=/usr --libdir=lib/aarch64-linux-gnu --buildtype=release
ninja -C rga/build && sudo ninja -C rga/build install && sudo ldconfig

git clone -b gstreamer-rockchip --depth=1 https://github.com/JeffyCN/mirrors.git gst-rk
meson setup gst-rk/build gst-rk --prefix=/usr --libdir=lib/aarch64-linux-gnu --buildtype=release
ninja -C gst-rk/build && sudo ninja -C gst-rk/build install
```

Give the `video` group access to the codec devices (back in this repo):

```sh
sudo install -m644 streaming/99-rockchip-media.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger --action=add
gst-inspect-1.0 mpph264enc | head -3   # should list the encoder
```

### 6. aiqd (~2 min)

```sh
g++ -O2 -Wall -std=c++17 $(find /usr/include/rkaiq -type d | sed 's/^/-I/') aiqd/aiqd.cpp -o aiqd/aiqd -lrkaiq -lpthread
sudo install -m755 aiqd/aiqd /usr/local/bin/
sudo install -m644 aiqd/aiqd.service /etc/systemd/system/
sudo install -m664 -g video aiqd/aiqd.conf /etc/aiqd.conf   # mirrorflip 1 1 = 180 degrees; edit for your mount
sudo systemctl disable --now rkaiq_3A; sudo systemctl mask rkaiq_3A
sudo systemctl daemon-reload && sudo systemctl enable --now aiqd
```

### 7. Streaming (~3 min)

```sh
cd /tmp && wget https://github.com/bluenviron/mediamtx/releases/download/v1.21.4/mediamtx_v1.21.4_linux_arm64.tar.gz
tar xzf mediamtx_v1.21.4_linux_arm64.tar.gz mediamtx && sudo install -m755 mediamtx /usr/local/bin/
cd -   # back to this repo
sudo install -m644 streaming/mediamtx.yml /etc/mediamtx.yml
sudo install -m644 streaming/mediamtx.service /etc/systemd/system/
sudo install -m644 board/99-board-led.rules /etc/udev/rules.d/ && sudo udevadm trigger --action=add --subsystem-match=leds
sudo systemctl daemon-reload && sudo systemctl enable --now mediamtx
```


### 8. Tuning page (~2 min)

```sh
sudo install -m755 tuning/iq-apply tuning/iq-snap tuning/iq-web.py /usr/local/bin/
sudo install -m440 tuning/iq-web.sudoers /etc/sudoers.d/91-iq-web && sudo visudo -cf /etc/sudoers.d/91-iq-web
sudo install -d -o radxa -g video /var/lib/iq-web
sudo install -m644 tuning/iq-web.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now iq-web
```

The page has no password: anyone on your LAN can change the tuning. It runs as `radxa`, and its sudo rule only allows restarting `aiqd` and `mediamtx`.

### 9. Touch screen UI (~3 min)

For an 800x480 HDMI screen with USB touch (tested: a panel whose touch shows up as `wch.cn USB2IIC_CTP_CONTROL`).

```sh
sudo apt install -y python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 python3-evdev gstreamer1.0-x
sudo install -m755 screen/camui.py /usr/local/bin/
sudo install -m644 screen/camui.service /etc/systemd/system/
sudo install -m440 screen/camui.sudoers /etc/sudoers.d/92-camui && sudo visudo -cf /etc/sudoers.d/92-camui
sudo systemctl daemon-reload && sudo systemctl enable --now camui
```

Tap the screen to show the bar (hides after 5 s): **Night** toggles day/night live, **Snapshot** saves a JPEG and **Record** a 1080p MP4 (copied from the stream, no re-encode) to `~/captures/`. A red `REC mm:ss` shows while recording.

**Files** opens a thumbnail gallery (3x2 per page, newest first). Tap a photo to view it full screen, a video to play it. In the viewer, tap the left/right edge for the previous/next file and **◀ Back** (or the middle) for the grid. On photos, **pinch to zoom** (up to 4x) and **drag to pan**; a tap while zoomed resets to 1x. Opening the gallery stops the camera stream to save power (refused while recording); **◀ Back**, or 2 minutes without a touch, starts it again. **Power off** (gallery, tap twice) shuts the board down; unplug when the LED is off. The sudo rule lets the UI stop/start `mediamtx` and power off, nothing else. For another screen size, change `W, H`, the `/dev/video1` caps and the `pixel-aspect-ratio` in `camui.py` (see the note there).

### 10. Clean HDMI screen (optional, ~1 min + reboot)

Hide the console so only the camera shows. Auto-login moves to tty2 (Ctrl+Alt+F2).

```sh
sudo systemctl mask getty@tty1
sudo sed -i 's/^console=both/console=serial/; s/^extraargs=\(.*\)$/extraargs=\1 vt.global_cursor_default=0/' /boot/armbianEnv.txt
sudo reboot
```

## Tuning

Open `http://<board>:8080`. Sliders apply live; **Save** writes them to the tuning file (`Mirror`/`Flip`/`Night mode` go to `/etc/aiqd.conf`), so they survive restarts. Every save keeps a backup in `/var/lib/iq-web/`.

From a shell, `aiqd` takes one command per datagram on `/run/aiqd/aiqd.sock`:

```
brightness|contrast|saturation|hue <0-255>     (128 = neutral; saturation 0 = black and white)
wb auto | wb manual <rgain 0.5-4> <bgain 0.5-4>
mirrorflip <0|1> <0|1>
night <0|1>                                    (1 = IR-cut filter out + black and white)
```

`iq-snap [out.jpg]` saves a frame from the live stream.

## Notes

- **Sensor address is 0x37**, not the usual 0x1a, on this module.
- **IR-cut filter** is software-controlled: module pin 5 (IR-CUT) -> Zero 3W CSI pin 18 (`CIF_CLKOUT`) = `GPIO4_C0`, high = filter in (day), low = filter out (night). `aiqd` holds the line, sets day at startup (or what `/etc/aiqd.conf` says), and switches it with the tuning page's **Night mode** (which also turns the picture black and white). While `aiqd` drives the pin, the module's manual switch has no effect.
- **Raw capture:** do not stream `rkisp_rawwr0` (`/dev/video2`). On this ISP in normal mode it crashes the kernel driver (NULL dereference in `dmatx_is_stream_stopped`). Raw needs the VICAP path instead (not set up).
- **Heat:** the board runs at ~84 °C with the camera on (~69 °C idle) and throttles the CPU. Capping CPU/DDR clocks only saves 1-3 °C because the heat comes from the ISP and memory; use a heatsink.
- **HDMI screen path:** the UI draws with `textoverlay` straight onto NV12 (~8% of one core with the bar hidden). Two faster-looking routes fail on this kernel: asking the ISP selfpath for RGB (`XR24`) causes an IOMMU fault that wedges that output until the ISP restarts, and `rgavideoconvert` rejects the camera buffers (`failed to map job info`).
- **Screen letterbox:** the test screen's EDID reports 410x260 mm, so `kmssink` thinks its pixels are non-square and shrinks the picture to 800x450 (cropping the UI). `camui.py` sets a matching `pixel-aspect-ratio=123/130` on the source to fill 800x480.
- **Encoder copy:** the encoder copies each frame (GStreamer logs `gst_dmabuf_memory_get_fd` assertions). Harmless; costs ~20% of one core.
- **4K:** the sensor runs at 3864x2192@30 and the ISP scales to 1080p. 4K stills work at full speed, but the RK3566 video encoder (rated 1080p60) only records 4K at ~11 fps (H.265) / ~10 fps (H.264). Measured clips: [overlay README](https://github.com/timothyhalim/radxa-zero-3w-imx-415#reference-videos-and-the-4k-bottleneck).
