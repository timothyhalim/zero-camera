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
# Photo: the JPEG is decoded once to raw NV12 in RAM (RAW_PHOTO). Each zoom/pan change sets the crop
# and flush-seeks, so only read + crop + scale run again (~100 ms). Crop/scale sit before imagefreeze:
# changing the crop after it fails to renegotiate. kmssink rejects I420, hence NV12.
RAW_PHOTO = Path("/dev/shm/camui-photo.nv12")
PHOTO = (f"filesrc location={RAW_PHOTO} ! rawvideoparse format=nv12 width={{w}} height={{h}} framerate=1/1"
         " ! videocrop name=crop ! videoscale add-borders=true"
         f" ! video/x-raw,format=NV12,width=800,height=480,pixel-aspect-ratio={PAR}"
         f" ! imagefreeze ! video/x-raw,framerate=12/1 ! {COMMON} ! kmssink sync=false")
MAX_ZOOM = 4.0


def jpeg_size(path):
    """(width, height) from a JPEG's SOF marker."""
    d = Path(path).read_bytes()
    i = 2
    while i + 9 < len(d):
        if d[i] != 0xFF:
            i += 1
            continue
        marker, seglen = d[i + 1], int.from_bytes(d[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(d[i + 7:i + 9], "big"), int.from_bytes(d[i + 5:i + 7], "big")
        i += 2 + seglen
    return 1920, 1080


def crop_box(sw, sh, zoom, cx, cy):
    """videocrop (left, right, top, bottom) for a zoom window centred at (cx, cy) in 0..1.
    Window is sw/zoom x sh/zoom, kept inside the image; all values even (NV12 chroma)."""
    cw, ch = int(sw / zoom) & ~1, int(sh / zoom) & ~1
    left = min(max(int(cx * sw - cw / 2), 0), sw - cw) & ~1
    top = min(max(int(cy * sh - ch / 2), 0), sh - ch) & ~1
    return left, sw - cw - left, top, sh - ch - top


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
        # photo zoom: factor, window centre (0..1), image size; crop applied on the main thread
        self.zoom, self.cx, self.cy, self.img = 1.0, 0.5, 0.5, (1920, 1080)
        self.crop_pending = False
        self.g = {"down": False, "pinch": None}  # gesture state (touch thread)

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
        self.el["crop"] = self.pipe.get_by_name("crop") if desc else None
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
            self.zoom, self.cx, self.cy, self.img = 1.0, 0.5, 0.5, jpeg_size(f)
            if not run_quiet(["gst-launch-1.0", "-q", "filesrc", f"location={f}", "!", "jpegdec", "!",
                              "videoconvert", "!", "video/x-raw,format=NV12", "!", "filesink", f"location={RAW_PHOTO}"]):
                self.say("Can't open file")
                return
            self.set_pipeline("photo", PHOTO.format(w=self.img[0], h=self.img[1]))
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

    # ---- photo zoom ----
    def set_view(self, zoom, cx, cy):
        """Update zoom/centre (any thread); the crop is applied once on the main thread."""
        self.zoom = min(max(zoom, 1.0), MAX_ZOOM)
        half_w, half_h = 0.5 / self.zoom, 0.5 / self.zoom  # keep the window inside the image
        self.cx, self.cy = min(max(cx, half_w), 1 - half_w), min(max(cy, half_h), 1 - half_h)
        if not self.crop_pending:  # at most one update per 80 ms; each takes ~100 ms
            self.crop_pending = True
            GLib.timeout_add(80, self.apply_crop)

    def apply_crop(self):
        self.crop_pending = False
        crop = self.el.get("crop")
        if crop is not None and self.mode == "photo":
            for prop, v in zip(("left", "right", "top", "bottom"), crop_box(*self.img, self.zoom, self.cx, self.cy)):
                crop.set_property(prop, v)
            self.pipe.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH, 0)  # re-read the frame with the new crop
        return False

    # ---- touch (evdev thread); pipeline changes go through GLib.idle_add ----
    def tap(self, x, y):
        now = time.monotonic()
        self.last_touch = now
        zone = min(x * NBUTTONS // W, NBUTTONS - 1)
        if self.mode == "photo" and self.zoom > 1.0:
            self.set_view(1.0, 0.5, 0.5)  # while zoomed, a tap resets the zoom instead of navigating
            return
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
        e = evdev.ecodes
        ax, ay = dev.absinfo(e.ABS_MT_POSITION_X), dev.absinfo(e.ABS_MT_POSITION_Y)
        fingers, slot = {}, 0  # multitouch slot -> [x, y] in screen pixels
        for ev in dev.read_loop():
            if ev.type == e.EV_ABS:
                if ev.code == e.ABS_MT_SLOT:
                    slot = ev.value
                elif ev.code == e.ABS_MT_TRACKING_ID:
                    if ev.value < 0:
                        fingers.pop(slot, None)
                    else:
                        fingers[slot] = [None, None]
                elif ev.code == e.ABS_MT_POSITION_X:
                    fingers.setdefault(slot, [None, None])[0] = (ev.value - ax.min) * W / (ax.max - ax.min)
                elif ev.code == e.ABS_MT_POSITION_Y:
                    fingers.setdefault(slot, [None, None])[1] = (ev.value - ay.min) * H / (ay.max - ay.min)
            elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                self.gesture([p for p in fingers.values() if None not in p])

    def gesture(self, pts):
        """Called once per touch report with the current finger positions."""
        now = time.monotonic()
        g = self.g
        if pts and not g["down"]:  # first finger down
            g.update(down=True, t0=now, start=pts[0][:], last=pts[0][:], moved=False, pinch=None)
        if not pts:
            if g["down"] and not g["moved"] and now - g["t0"] < 0.6:
                self.tap(int(g["start"][0]), int(g["start"][1]))  # short touch without movement = tap
            g.update(down=False, pinch=None)
            return
        if len(pts) >= 2:
            g["moved"] = True  # a pinch is never a tap
            if self.mode != "photo":
                return
            (x1, y1), (x2, y2) = pts[0], pts[1]
            dist = max(((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5, 1.0)
            if g["pinch"] is None:
                g["pinch"] = (dist, self.zoom)
            else:
                self.set_view(g["pinch"][1] * dist / g["pinch"][0], self.cx, self.cy)
            return
        p = pts[0]
        if g["pinch"] is not None:  # second finger lifted: restart panning from here, no jump
            g.update(pinch=None, last=p[:])
            return
        if abs(p[0] - g["start"][0]) + abs(p[1] - g["start"][1]) > 15:
            g["moved"] = True
        if self.mode == "photo" and self.zoom > 1.0 and g["moved"]:
            # drag right shows more of the left side: move the window against the finger
            dx, dy = p[0] - g["last"][0], p[1] - g["last"][1]
            self.set_view(self.zoom, self.cx - dx / W / self.zoom, self.cy - dy / H / self.zoom)
        g["last"] = p[:]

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
            zoom = f"   {self.zoom:.1f}x  (tap: reset)" if self.mode == "photo" and self.zoom > 1.0 else ""
            self.show("status", f"{self.cur + 1} / {len(self.files)}{zoom}")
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


def selftest():
    assert crop_box(1920, 1080, 1.0, 0.5, 0.5) == (0, 0, 0, 0)
    l, r, t, b = crop_box(1920, 1080, 2.0, 0.5, 0.5)
    assert (l, r, t, b) == (480, 480, 270, 270) and 1920 - l - r == 960
    l, r, t, b = crop_box(1920, 1080, 4.0, 0.0, 1.0)  # centre outside: window clamped to the corner
    assert l == 0 and b == 0 and r == 1920 - 480 and t == 1080 - 270
    l, r, t, b = crop_box(1920, 1080, 3.0, 0.37, 0.61)
    assert all(v % 2 == 0 and v >= 0 for v in (l, r, t, b)), (l, r, t, b)
    print("selftest ok")


if __name__ == "__main__":
    import sys
    selftest() if sys.argv[1:] == ["--selftest"] else main()
