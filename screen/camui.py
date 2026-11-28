#!/usr/bin/env python3
"""Touch UI on the HDMI screen: live camera picture with a control bar.

Camera: ISP selfpath (/dev/video1, 800x480 NV12) -> textoverlay elements (UI) -> kmssink.
textoverlay blends text straight onto NV12, so there is no per-frame colour conversion.
(The selfpath's own RGB output crashes the ISP driver, and RGA rejects the camera buffers.)
Touch: USB multitouch panel via evdev. Tap to show the bar; it hides after 5 s.
Buttons: Night (live, via aiqd), Snapshot (JPEG from the stream), Record (1080p MP4
from the stream, no re-encode; the live stream keeps running). Files go to ~/captures.
"""
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import evdev
import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

W, H = 800, 480
BAR_Y = H - 90  # taps below this line hit the buttons
BAR_TIMEOUT = 5.0
CAPTURES = Path.home() / "captures"
MIN_FREE = 200 * 1024 * 1024  # refuse snapshot/record below this
TOUCH_NAME = "USB2IIC_CTP_CONTROL"
CONF = Path("/etc/aiqd.conf")
# buttons: name -> (x0, x1) tap zone; drawn left / centre / right aligned to match
ZONES = {"night": (0, W // 3), "snap": (W // 3, 2 * W // 3), "rec": (2 * W // 3, W)}
OVL = "textoverlay font-desc=\"Sans {size}\" valignment={v} halignment={h} xpad=16 ypad=14 silent=true"
PIPELINE = " ! ".join([
    # The screen's EDID claims 410x260 mm (non-square pixels), so kmssink would shrink the picture
    # to 800x450 and crop the overlay text. Matching pixel aspect (410*480 : 260*800) fills 800x480.
    "v4l2src device=/dev/video1 pixel-aspect-ratio=123/130",
    "video/x-raw,format=NV12,width=800,height=480,framerate=30/1",
    "queue leaky=downstream max-size-buffers=2",
    OVL.format(size=14, v="top", h="left") + " name=status shaded-background=true",
    OVL.format(size=16, v="top", h="right") + " name=recdot",
    OVL.format(size=20, v="center", h="center") + " name=toast shaded-background=true",
    OVL.format(size=24, v="bottom", h="left") + " name=b_night",
    OVL.format(size=24, v="bottom", h="center") + " name=b_snap",
    OVL.format(size=24, v="bottom", h="right") + " name=b_rec",
    "kmssink sync=false",
])


def button(label, active):
    bg = "#c01818" if active else "#000000"
    return f"<span background='{bg}' bgalpha='75%' foreground='white'>  {label}  </span>"


class UI:
    def __init__(self, pipe):
        self.el = {n: pipe.get_by_name(n) for n in ("status", "recdot", "toast", "b_night", "b_snap", "b_rec")}
        self.bar_until = 0.0
        self.toast, self.toast_until = "", 0.0
        self.night = self.saved_night()
        self.rec = None  # recording subprocess
        self.rec_start = 0.0
        self.rec_path = None

    @staticmethod
    def saved_night():
        try:
            return any(line.split() == ["night", "1"] for line in CONF.read_text().splitlines())
        except OSError:
            return False

    def say(self, text, secs=3.0):
        self.toast, self.toast_until = text, time.monotonic() + secs

    # ---- actions ----
    def aiqd(self, cmd):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.bind("")
        s.settimeout(2)
        try:
            s.sendto(cmd.encode(), "/run/aiqd/aiqd.sock")
            return s.recv(128).decode()
        except OSError as e:
            return f"err {e}"
        finally:
            s.close()

    def toggle_night(self):
        reply = self.aiqd(f"night {int(not self.night)}")
        if reply == "ok":
            self.night = not self.night
            self.say("Night mode" if self.night else "Day mode")
        else:
            self.say(f"Night failed: {reply}")

    def room_ok(self):
        CAPTURES.mkdir(exist_ok=True)
        if shutil.disk_usage(CAPTURES).free < MIN_FREE:
            self.say("Disk almost full")
            return False
        return True

    def snapshot(self):
        if not self.room_ok():
            return
        path = CAPTURES / time.strftime("snap-%Y%m%d-%H%M%S.jpg")
        self.say("Saving snapshot...")

        def run():
            ok = subprocess.run(["/usr/local/bin/iq-snap", str(path)], capture_output=True).returncode == 0
            self.say(f"Saved {path.name}" if ok else "Snapshot failed")

        threading.Thread(target=run, daemon=True).start()

    def toggle_rec(self):
        if self.rec:
            self.stop_rec()
            return
        if not self.room_ok():
            return
        self.rec_path = CAPTURES / time.strftime("rec-%Y%m%d-%H%M%S.mp4")
        # copies the H.264 stream into MP4 (no re-encode); -e finalizes the file on SIGINT
        self.rec = subprocess.Popen(
            ["gst-launch-1.0", "-q", "-e", "rtspsrc", "location=rtsp://localhost:8554/cam", "protocols=tcp",
             "!", "rtph264depay", "!", "h264parse", "!", "mp4mux", "!", "filesink", f"location={self.rec_path}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.rec_start = time.monotonic()
        self.say("Recording")

    def stop_rec(self):
        p, self.rec = self.rec, None
        if not p:
            return
        p.send_signal(signal.SIGINT)
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()  # file may be unplayable, but don't hang the UI
        self.say(f"Saved {self.rec_path.name}")

    # ---- touch ----
    def tap(self, x, y):
        now = time.monotonic()
        if now > self.bar_until:  # bar hidden: first tap only shows it
            self.bar_until = now + BAR_TIMEOUT
            return
        self.bar_until = now + BAR_TIMEOUT
        if y < BAR_Y:
            self.bar_until = 0  # tap on the picture hides the bar
            return
        for name, (x0, x1) in ZONES.items():
            if x0 <= x < x1:
                # actions can block (stop_rec waits for the MP4); keep the touch thread free
                threading.Thread(target={"night": self.toggle_night, "snap": self.snapshot,
                                         "rec": self.toggle_rec}[name], daemon=True).start()

    def touch_loop(self):
        # the panel shows up twice under the same name; only one reports X/Y
        dev = next(d for d in map(evdev.InputDevice, evdev.list_devices())
                   if TOUCH_NAME in d.name and evdev.ecodes.ABS_X in dict(d.capabilities().get(evdev.ecodes.EV_ABS, [])))
        ax, ay = dev.absinfo(evdev.ecodes.ABS_X), dev.absinfo(evdev.ecodes.ABS_Y)
        x = y = 0
        for ev in dev.read_loop():
            if ev.type == evdev.ecodes.EV_ABS and ev.code == evdev.ecodes.ABS_X:
                x = (ev.value - ax.min) * W // (ax.max - ax.min)
            elif ev.type == evdev.ecodes.EV_ABS and ev.code == evdev.ecodes.ABS_Y:
                y = (ev.value - ay.min) * H // (ay.max - ay.min)
            elif ev.type == evdev.ecodes.EV_KEY and ev.code == evdev.ecodes.BTN_TOUCH and ev.value == 0:
                self.tap(x, y)  # act on release

    # ---- display: refresh overlay texts 4x per second (not per frame) ----
    def show(self, name, markup):
        e = self.el[name]
        if markup:
            if e.get_property("text") != markup:
                e.set_property("text", markup)
            e.set_property("silent", False)
        else:
            e.set_property("silent", True)

    def refresh(self):
        now = time.monotonic()
        bar = now < self.bar_until
        if self.rec:
            s = int(now - self.rec_start)
            self.show("recdot", f"<span foreground='#ff3030'>●</span> REC {s // 60:02d}:{s % 60:02d}")
        else:
            self.show("recdot", None)
        self.show("toast", self.toast if now < self.toast_until else None)
        if bar:
            try:
                temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) // 1000
            except OSError:
                temp = 0
            self.show("status", time.strftime("%H:%M:%S") + f"   CPU {temp}°C")
        else:
            self.show("status", None)
        self.show("b_night", button("Day" if self.night else "Night", self.night) if bar else None)
        self.show("b_snap", button("Snapshot", False) if bar else None)
        self.show("b_rec", button("Stop" if self.rec else "Record", bool(self.rec)) if bar else None)
        return True  # keep the GLib timeout running


def main():
    Gst.init(None)
    pipe = Gst.parse_launch(PIPELINE)
    ui = UI(pipe)
    loop = GLib.MainLoop()

    def on_msg(_bus, msg):
        if msg.type in (Gst.MessageType.ERROR, Gst.MessageType.EOS):
            print("pipeline:", msg.parse_error()[0].message if msg.type == Gst.MessageType.ERROR else "EOS")
            loop.quit()  # systemd restarts us

    bus = pipe.get_bus()
    bus.add_signal_watch()
    bus.connect("message", on_msg)
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(loop.quit))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(loop.quit))
    threading.Thread(target=ui.touch_loop, daemon=True).start()
    GLib.timeout_add(250, ui.refresh)
    pipe.set_state(Gst.State.PLAYING)
    try:
        loop.run()
    finally:
        ui.stop_rec()  # finalize an open recording so the MP4 stays playable
        pipe.set_state(Gst.State.NULL)


if __name__ == "__main__":
    main()
