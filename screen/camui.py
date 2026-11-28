#!/usr/bin/env python3
"""Touch UI on the HDMI screen: live camera with a control bar, plus a gallery.

Live:    ISP selfpath (/dev/video1, 800x480 NV12) -> textoverlay elements -> kmssink.
         textoverlay blends text straight onto NV12, so there is no per-frame colour
         conversion. (Selfpath RGB output crashes the ISP driver; RGA rejects the buffers.)
         Bar: Night (live, via aiqd), Snapshot, Record (1080p MP4 copied from the stream), Files.
Gallery: 3x2 thumbnail grid (gdkpixbufoverlay). Opening it stops the camera stream to
         save power; leaving it (or 2 min without a touch) starts the stream again.
         Photos show full screen; videos play via playbin (the only path that negotiates
         with kmssink here). Tap to go back.
Files go to ~/captures, thumbnails (with their label drawn in) to ~/captures/.thumbs.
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
BAR_Y = H - 90  # taps below this line hit the bottom buttons
NBUTTONS = 4  # bottom bar: 4 equal zones, 200 px each
BAR_TIMEOUT = 5.0
GALLERY_TIMEOUT = 120.0  # back to live camera after this long without a touch
CAPTURES = Path.home() / "captures"
THUMBS = CAPTURES / ".thumbs"
MIN_FREE = 200 * 1024 * 1024  # refuse snapshot/record below this
TOUCH_NAME = "USB2IIC_CTP_CONTROL"
CONF = Path("/etc/aiqd.conf")
LED = Path("/sys/class/leds/board-led/trigger")
TW, TH = 240, 135  # thumbnail size
GRID = [(20 + c * 260, 50 + r * 165) for r in range(2) for c in range(3)]  # thumbnail positions
# The screen's EDID claims 410x260 mm (non-square pixels), so kmssink would shrink the picture
# to 800x450 and crop the overlay text. Matching pixel aspect (410*480 : 260*800) fills 800x480.
PAR = "123/130"
OVERLAYS = ("status", "recdot", "toast", "prev", "next") + tuple(f"b{i}" for i in range(NBUTTONS))


def ovl(name, size, v, h, xpad=16, shaded=False):
    return (f"textoverlay name={name} font-desc=\"Sans {size}\" valignment={v} halignment={h}"
            f" xpad={xpad} ypad=14 silent=true" + (" shaded-background=true" if shaded else ""))


# overlays every screen has: status line, REC dot, toast, bottom buttons (left-aligned per zone)
COMMON = " ! ".join(
    [ovl("status", 14, "top", "left", shaded=True), ovl("recdot", 16, "top", "right"),
     ovl("toast", 20, "center", "center", shaded=True),
     ovl("prev", 40, "center", "left"), ovl("next", 40, "center", "right")]
    + [ovl(f"b{i}", 22, "bottom", "left", xpad=12 + i * W // NBUTTONS) for i in range(NBUTTONS)])
LIVE = (f"v4l2src device=/dev/video1 pixel-aspect-ratio={PAR}"
        " ! video/x-raw,format=NV12,width=800,height=480,framerate=30/1"
        f" ! queue leaky=downstream max-size-buffers=2 ! {COMMON} ! kmssink sync=false")
GALLERY = (f"videotestsrc pattern=black is-live=true ! video/x-raw,format=NV12,width=800,height=480,"
           f"framerate=10/1,pixel-aspect-ratio={PAR} ! "
           + " ! ".join(f"gdkpixbufoverlay name=t{i} offset-x={x} offset-y={y} alpha=0"
                        for i, (x, y) in enumerate(GRID))
           + f" ! {COMMON} ! kmssink sync=false")
PHOTO = ("filesrc location=\"{path}\" ! jpegdec ! videoconvert ! videoscale add-borders=true"
         f" ! video/x-raw,format=NV12,width=800,height=480,pixel-aspect-ratio={PAR}"  # kmssink rejects I420
         f" ! imagefreeze ! video/x-raw,framerate=5/1 ! {COMMON} ! kmssink sync=false")


def button(label, active=False):
    bg = "#c01818" if active else "#000000"
    return f"<span background='{bg}' bgalpha='75%' foreground='white'> {label} </span>"


def run_quiet(args):
    return subprocess.run(args, capture_output=True).returncode == 0


def make_thumb(src, name, text):
    """Thumbnail ~/captures/.thumbs/<name>.jpg with `text` drawn in. src: a JPEG, or None (blank tile)."""
    THUMBS.mkdir(parents=True, exist_ok=True)
    out = THUMBS / (name + ".jpg")
    head = (["filesrc", f"location={src}", "!", "jpegdec", "!", "videoconvert", "!", "videoscale"]
            if src else ["videotestsrc", "num-buffers=1", "pattern=black"])
    run_quiet(["gst-launch-1.0", "-q", *head, "!", f"video/x-raw,format=I420,width={TW},height={TH}",
               "!", "textoverlay", f"text={text}", "valignment=bottom", "halignment=left",
               "font-desc=Sans 12", "shaded-background=true",
               "!", "jpegenc", "!", "filesink", f"location={out}"])
    return out


def thumb_text(path):
    kind = "Video" if path.suffix == ".mp4" else "Photo"
    return f"{kind}  {time.strftime('%d %b %H:%M:%S', time.localtime(path.stat().st_mtime))}"


class UI:
    def __init__(self, loop):
        self.loop = loop
        self.pipe, self.el, self.mode = None, {}, None
        self.bar_until = 0.0
        self.toast, self.toast_until = "", 0.0
        self.night = any(line.split() == ["night", "1"] for line in self.read_conf())
        self.rec = None  # recording subprocess
        self.rec_start, self.rec_path = 0.0, None
        self.files, self.page, self.last_touch = [], 0, time.monotonic()
        self.cur = 0  # index in self.files of the photo/video being shown

    @staticmethod
    def read_conf():
        try:
            return CONF.read_text().splitlines()
        except OSError:
            return []

    def say(self, text, secs=3.0):
        self.toast, self.toast_until = text, time.monotonic() + secs

    # ---- pipelines (main loop thread only) ----
    def set_pipeline(self, mode, desc=None, element=None, overlay_bin=None):
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
        self.mode = mode
        self.pipe = element or Gst.parse_launch(desc)
        src = overlay_bin or self.pipe
        self.el = {n: src.get_by_name(n) for n in OVERLAYS}
        self.el.update({f"t{i}": self.pipe.get_by_name(f"t{i}") for i in range(6)})
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_msg, self.pipe)
        self.pipe.set_state(Gst.State.PLAYING)
        self.refresh()

    def on_msg(self, _bus, msg, pipe):
        if pipe is not self.pipe:
            return  # late message from a pipeline we already replaced
        if msg.type == Gst.MessageType.ERROR:
            print(f"{self.mode} pipeline:", msg.parse_error()[0].message)
            if self.mode == "live":
                self.loop.quit()  # systemd restarts us
            else:
                self.say("Can't open file")
                self.open_gallery()
        elif msg.type == Gst.MessageType.EOS and self.mode == "video":
            self.open_gallery()  # video finished

    def go_live(self):
        if not run_quiet(["sudo", "-n", "systemctl", "start", "mediamtx"]):
            self.say("Stream start failed")
        self.set_pipeline("live", LIVE)

    def open_gallery(self):
        if self.mode == "live":
            if self.rec:
                self.say("Stop recording first")
                return
            run_quiet(["sudo", "-n", "systemctl", "stop", "mediamtx"])  # save power while browsing
            # the stream is off on purpose: keep the status LED steady instead of "stream failed" blinking
            try:
                LED.write_text("none")
            except OSError:
                pass
        CAPTURES.mkdir(exist_ok=True)
        self.files = sorted((p for p in CAPTURES.iterdir() if p.suffix in (".jpg", ".mp4")),
                            key=lambda p: p.stat().st_mtime, reverse=True)
        self.page = min(self.page, max(0, (len(self.files) - 1) // 6))
        self.set_pipeline("gallery", GALLERY)
        self.show_page()

    def show_page(self):
        page = self.files[self.page * 6:self.page * 6 + 6]
        for i in range(6):
            el = self.el[f"t{i}"]
            if i < len(page):
                f = page[i]
                thumb = THUMBS / (f.name + ".jpg")
                if not thumb.exists():  # e.g. files from before thumbnails existed
                    thumb = make_thumb(f if f.suffix == ".jpg" else None, f.name, thumb_text(f))
                el.set_property("location", str(thumb))
                el.set_property("overlay-width", TW)
                el.set_property("overlay-height", TH)
                el.set_property("alpha", 1.0)
            else:
                el.set_property("alpha", 0.0)

    def open_file(self, f):
        self.cur = self.files.index(f)
        if f.suffix == ".jpg":
            self.set_pipeline("photo", PHOTO.format(path=f))
            return
        play = Gst.ElementFactory.make("playbin")
        play.set_property("uri", f.as_uri())
        play.set_property("audio-sink", Gst.ElementFactory.make("fakesink"))
        # ghost only the first overlay's video input: ghosting every unlinked pad would also
        # expose each textoverlay's text input, and playbin then fails ("missing a plug-in")
        sink = Gst.parse_bin_from_description(f"{COMMON} ! kmssink", False)
        sink.add_pad(Gst.GhostPad.new("sink", sink.get_by_name("status").get_static_pad("video_sink")))
        play.set_property("video-sink", sink)
        self.set_pipeline("video", element=play, overlay_bin=sink)

    # ---- camera actions (run in worker threads; may block) ----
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
        ok = run_quiet(["/usr/local/bin/iq-snap", str(path)])
        self.say(f"Saved {path.name}" if ok else "Snapshot failed")
        if ok:
            make_thumb(path, path.name, thumb_text(path))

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
        # video thumbnail: a frame from the stream at the start of the recording
        THUMBS.mkdir(parents=True, exist_ok=True)
        tmp = THUMBS / (self.rec_path.name + ".src.jpg")
        got = run_quiet(["/usr/local/bin/iq-snap", str(tmp)])
        make_thumb(tmp if got else None, self.rec_path.name, f"Video  {time.strftime('%d %b %H:%M:%S')}")
        tmp.unlink(missing_ok=True)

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

    # ---- touch (evdev thread); pipeline changes go through GLib.idle_add ----
    def tap(self, x, y):
        now = time.monotonic()
        self.last_touch = now
        zone = min(x * NBUTTONS // W, NBUTTONS - 1)
        if self.mode in ("photo", "video"):
            # bottom-left "Back" (same spot as in the grid) or the middle: back to the grid;
            # left quarter: previous file, right quarter: next (wraps)
            if y >= BAR_Y and zone == 0:
                GLib.idle_add(self.open_gallery)
            elif x < W // 4 or x >= W - W // 4:
                step = -1 if x < W // 4 else 1
                GLib.idle_add(self.open_file, self.files[(self.cur + step) % len(self.files)])
            else:
                GLib.idle_add(self.open_gallery)
        elif self.mode == "gallery":
            if y >= BAR_Y:
                pages = max(1, (len(self.files) + 5) // 6)
                if zone == 0:
                    GLib.idle_add(self.go_live)
                elif zone in (2, 3) and pages > 1:
                    self.page = (self.page + (1 if zone == 3 else -1)) % pages
                    GLib.idle_add(self.show_page)
                return
            for i, (gx, gy) in enumerate(GRID):
                n = self.page * 6 + i
                if gx <= x < gx + TW and gy <= y < gy + TH and n < len(self.files):
                    GLib.idle_add(self.open_file, self.files[n])
        elif now > self.bar_until:  # live, bar hidden: first tap only shows it
            self.bar_until = now + BAR_TIMEOUT
        elif y < BAR_Y:
            self.bar_until = 0  # tap on the picture hides the bar
        else:
            self.bar_until = now + BAR_TIMEOUT
            if zone == 3:
                GLib.idle_add(self.open_gallery)
            else:  # may block (iq-snap, stop_rec): keep the touch thread free
                threading.Thread(target=[self.toggle_night, self.snapshot, self.toggle_rec][zone],
                                 daemon=True).start()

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
        e = self.el.get(name)
        if e is None:
            return
        if markup:
            if e.get_property("text") != markup:
                e.set_property("text", markup)
            e.set_property("silent", False)
        else:
            e.set_property("silent", True)

    def buttons(self, labels):
        for i in range(NBUTTONS):
            self.show(f"b{i}", labels[i] if i < len(labels) else None)

    def refresh(self):
        now = time.monotonic()
        if self.mode != "live" and now - self.last_touch > GALLERY_TIMEOUT:
            self.go_live()  # never leave the camera off by accident
            return True
        if self.rec:
            s = int(now - self.rec_start)
            self.show("recdot", f"<span foreground='#ff3030'>●</span> REC {s // 60:02d}:{s % 60:02d}")
        else:
            self.show("recdot", None)
        self.show("toast", self.toast if now < self.toast_until else None)
        if self.mode == "live":
            bar = now < self.bar_until
            try:
                temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) // 1000
            except OSError:
                temp = 0
            self.show("status", time.strftime("%H:%M:%S") + f"   CPU {temp}°C" if bar else None)
            self.buttons([button("Day" if self.night else "Night", self.night), button("Snapshot"),
                          button("Stop" if self.rec else "Record", bool(self.rec)), button("Files")]
                         if bar else [])
        elif self.mode == "gallery":
            pages = max(1, (len(self.files) + 5) // 6)
            self.show("status", f"Gallery  {self.page + 1}/{pages}  ({len(self.files)} files)"
                      if self.files else "Gallery  (no files yet)")
            more = pages > 1
            self.buttons([button("◀ Back"), None, button("◀ Prev") if more else None,
                          button("Next ▶") if more else None])
        else:
            self.show("status", f"{self.cur + 1} / {len(self.files)}")
            self.buttons([button("◀ Back")])
            arrow = "<span background='#000000' bgalpha='55%' foreground='white'> {} </span>"
            many = len(self.files) > 1
            self.show("prev", arrow.format("◀") if many else None)
            self.show("next", arrow.format("▶") if many else None)
        return True  # keep the GLib timeout running


def main():
    Gst.init(None)
    loop = GLib.MainLoop()
    ui = UI(loop)
    # GLib-level handlers: a Python signal.signal handler would never run while the
    # main loop sits in C, so systemd would wait 90 s and SIGKILL (losing an open recording)
    for sig in (signal.SIGTERM, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *_: loop.quit() or False)
    threading.Thread(target=ui.touch_loop, daemon=True).start()
    GLib.timeout_add(250, ui.refresh)
    ui.go_live()
    try:
        loop.run()
    finally:
        ui.stop_rec()  # finalize an open recording so the MP4 stays playable
        if ui.pipe:
            ui.pipe.set_state(Gst.State.NULL)
        if ui.mode != "live":
            run_quiet(["sudo", "-n", "systemctl", "start", "mediamtx"])  # don't leave the stream off


if __name__ == "__main__":
    main()
