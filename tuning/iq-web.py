#!/usr/bin/env python3
"""Web page for tuning the camera (cproc + white balance). Stdlib only.

Serves http://<board>:8080. Slider moves go live through the aiqd control socket.
Save = back up IQ file and write the values so they survive restarts (no restart).
Reset = restore the baseline IQ file and restart aiqd + stream (~3 s).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IQ = Path("/etc/iqfiles/imx415_CMK-OT2022-PX1_IR0147-50IRC-8M-F20.json")
BASELINE = IQ.with_suffix(".json.baseline")  # known-good file that Reset restores
BACKUPS = Path("/var/lib/iq-web")
CONF = Path("/etc/aiqd.conf")  # aiqd startup commands; holds orientation (not in the IQ file)
PORT = 8080
CPROC_KEYS = ("brightness", "contrast", "saturation", "hue")


def scene(doc):
    return doc["main_scene"][0]["sub_scene"][0]["scene_isp21"]


def read_params(doc):
    s = scene(doc)
    gain = s["wb_v21"]["manualPara"]["cfg"]["mwbGain"]
    p = {k: s["cproc"]["param"][k] for k in CPROC_KEYS}
    p["wb_auto"] = s["wb_v21"]["control"]["mode"] == "CALIB_WB_MODE_AUTO"
    p["wb_r"], p["wb_b"] = gain[0], gain[3]
    return p


def write_params(doc, p):
    """Validate p (untrusted, from the browser) and write it into doc. Raises ValueError."""
    s = scene(doc)
    for k in CPROC_KEYS:
        v = p[k]
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 255:
            raise ValueError(f"{k} must be an integer 0-255")
        s["cproc"]["param"][k] = v
    if not isinstance(p["wb_auto"], bool):
        raise ValueError("wb_auto must be true/false")
    r, b = p["wb_r"], p["wb_b"]
    for name, v in (("wb_r", r), ("wb_b", b)):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0.5 <= v <= 4.0:
            raise ValueError(f"{name} must be a number 0.5-4.0")
    wb = s["wb_v21"]
    wb["control"]["mode"] = "CALIB_WB_MODE_AUTO" if p["wb_auto"] else "CALIB_WB_MODE_MANUAL"
    wb["manualPara"]["mode"] = "CALIB_MWB_MODE_WBGAIN"
    wb["manualPara"]["cfg"]["mwbGain"] = [round(r, 4), 1, 1, round(b, 4)]


def read_orient():
    """Mirror/flip and night mode from /etc/aiqd.conf (aiqd's startup commands)."""
    p = {"mirror": False, "flip": False, "night": False}
    try:
        for line in CONF.read_text().splitlines():
            w = line.split()
            if len(w) == 3 and w[0] == "mirrorflip":
                p["mirror"], p["flip"] = w[1] == "1", w[2] == "1"
            elif len(w) == 2 and w[0] == "night":
                p["night"] = w[1] == "1"
    except FileNotFoundError:
        pass
    return p


def check_orient(p):
    for k in ("mirror", "flip", "night"):
        if not isinstance(p.get(k), bool):
            raise ValueError(f"{k} must be true/false")


def mf_cmd(p):
    return f"mirrorflip {int(p['mirror'])} {int(p['flip'])}"


def conf_text(p):
    return f"{mf_cmd(p)}\nnight {int(p['night'])}\n"


def all_params():
    return {**read_params(json.loads(IQ.read_text())), **read_orient()}


def save(text, restart):
    BACKUPS.mkdir(parents=True, exist_ok=True)
    shutil.copy(IQ, BACKUPS / time.strftime("iq-%Y%m%d-%H%M%S.json"))
    IQ.write_text(text)  # backup above covers a failed write
    if restart:
        r = subprocess.run(["/usr/local/bin/iq-apply"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(r.stderr.strip() or "iq-apply failed")


def aiqd(cmd):
    """Send one command to aiqd, return its reply. Raises RuntimeError on 'err' or no daemon."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.bind("")  # autobind an abstract address so aiqd can reply
    s.settimeout(2)
    try:
        s.sendto(cmd.encode(), "/run/aiqd/aiqd.sock")
        reply = s.recv(128).decode()
    except OSError as e:
        raise RuntimeError(f"aiqd not reachable: {e}")
    finally:
        s.close()
    if reply != "ok":
        raise RuntimeError(f"{cmd}: {reply}")


def apply_live(p):
    for k in CPROC_KEYS:
        aiqd(f"{k} {p[k]}")
    aiqd("wb auto" if p["wb_auto"] else f"wb manual {p['wb_r']} {p['wb_b']}")
    aiqd(mf_cmd(p))
    aiqd(f"night {int(p['night'])}")


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>IMX415 tuning</title>
<style>body{font:15px system-ui,sans-serif;margin:16px;max-width:900px;background:#111;color:#eee}
iframe{width:100%;aspect-ratio:16/9;border:0;background:#000}
label{display:grid;grid-template-columns:110px 1fr 56px;gap:8px;align-items:center;margin:8px 0}
button{font-size:15px;padding:8px 16px;margin-right:8px}#msg{margin-top:12px;font-size:18px;font-weight:600;color:#9cf}</style></head>
<body><h2>IMX415 tuning</h2>
<iframe id=v allow=autoplay></iframe>
<div id=f></div>
<label><span>WB auto</span><input type=checkbox id=wb_auto></label>
<label><span>Mirror</span><input type=checkbox id=mirror onchange=live()></label>
<label><span>Flip</span><input type=checkbox id=flip onchange=live()></label>
<div style="color:#888">Mirror + Flip = 180&deg; rotation</div>
<label><span>Night mode</span><input type=checkbox id=night onchange=live()></label>
<div style="color:#888">IR-cut filter out + black and white (for IR lighting)</div>
<button onclick=saveIt()>Save</button><button onclick=reset()>Reset to baseline</button>
<div id=msg></div>
<script>
const S=[["brightness",0,255,1],["contrast",0,255,1],["saturation",0,255,1],["hue",0,255,1],
["wb_r",0.5,4,0.01],["wb_b",0.5,4,0.01]];
v.src="http://"+location.hostname+":8889/cam";
f.innerHTML=S.map(([k,a,b,s])=>`<label><span>${k}</span><input type=range id=${k} min=${a} max=${b} step=${s}
 oninput="o_${k}.value=this.value;live()"><output id=o_${k}></output></label>`).join("");
const say=t=>msg.textContent=t;
function show(p){for(const[k]of S){document.getElementById(k).value=p[k];document.getElementById("o_"+k).value=p[k]}
 wb_auto.checked=p.wb_auto;mirror.checked=p.mirror;flip.checked=p.flip;night.checked=p.night;wbState()}
function wbState(){for(const k of["wb_r","wb_b"])document.getElementById(k).disabled=wb_auto.checked}
wb_auto.onchange=()=>{wbState();live()};
function params(){const p={wb_auto:wb_auto.checked,mirror:mirror.checked,flip:flip.checked,night:night.checked};
 for(const[k,,,s]of S){const x=+document.getElementById(k).value;p[k]=s<1?x:Math.round(x)}return p}
async function post(path,body){const r=await fetch(path,{method:"POST",body:JSON.stringify(body)});
 const j=await r.json();if(!r.ok)throw new Error(j.error);return j}
// live: at most one request in flight; the latest slider state is sent when it finishes
let busy=false,again=false,dirty=false;
async function live(){dirty=true;if(busy){again=true;return}busy=true;
 try{await post("/api/live",params());say("live (not saved)")}catch(e){say("error: "+e.message)}
 busy=false;if(again){again=false;live()}}
async function saveIt(){say("saving...");try{show(await post("/api/params",params()));dirty=false;
 say("✓ Saved at "+new Date().toLocaleTimeString()+" - kept after restart")}catch(e){say("error: "+e.message)}}
async function reset(){if(!confirm("Restore baseline tuning? (stream restarts ~3 s)"))return;say("resetting...");
 try{show(await post("/api/reset",{}));dirty=false;say("reset to baseline");v.src=v.src}catch(e){say("error: "+e.message)}}
window.onbeforeunload=()=>dirty?"unsaved":undefined;
fetch("/api/params").then(r=>r.json()).then(show);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        if self.path == "/api/params":
            return self.reply(200, all_params())
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > 4096:
            return self.reply(413, {"error": "body too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path in ("/api/live", "/api/params"):
                doc = json.loads(IQ.read_text())
                write_params(doc, body)  # validates before anything reaches aiqd
                check_orient(body)
                apply_live(body)
                if self.path == "/api/live":
                    return self.reply(200, body)
                save(json.dumps(doc, indent="\t", ensure_ascii=False), restart=False)
                CONF.write_text(conf_text(body))
            elif self.path == "/api/reset":
                save(BASELINE.read_text(), restart=True)  # colour only; orientation is kept
            else:
                return self.reply(404, {"error": "not found"})
            self.reply(200, all_params())
        except (ValueError, KeyError, TypeError) as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:  # report apply failures to the page instead of hanging it
            self.reply(500, {"error": str(e)})


def selftest():
    doc = {"main_scene": [{"sub_scene": [{"scene_isp21": {
        "cproc": {"param": {k: 128 for k in CPROC_KEYS}},
        "wb_v21": {"control": {"mode": "CALIB_WB_MODE_AUTO"},
                   "manualPara": {"mode": "CALIB_MWB_MODE_SCENE", "cfg": {"mwbGain": [1.2, 1, 1, 2.7]}}}}}]}]}
    p = read_params(doc)
    assert p == {"brightness": 128, "contrast": 128, "saturation": 128, "hue": 128,
                 "wb_auto": True, "wb_r": 1.2, "wb_b": 2.7}, p
    write_params(doc, dict(p, saturation=200, wb_auto=False, wb_r=1.5))
    assert read_params(doc)["saturation"] == 200 and read_params(doc)["wb_auto"] is False
    assert scene(doc)["wb_v21"]["manualPara"]["cfg"]["mwbGain"] == [1.5, 1, 1, 2.7]
    for bad in (dict(p, saturation=256), dict(p, hue="1"), dict(p, wb_r=9), dict(p, wb_auto=1)):
        try:
            write_params(doc, bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    else:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
