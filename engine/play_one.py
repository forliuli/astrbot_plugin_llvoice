import sys, io, time, wave, struct
try:
    import winsound
except ImportError:
    sys.exit(0)
p = sys.argv[1]
vol = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
import os
_BASE = os.environ.get("LLVOICE_BASE") or os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "plugin_data",
    "astrbot_plugin_llvoice", "voice_work"))
try:
    os.makedirs(_BASE, exist_ok=True)
except Exception:
    pass
LOG = os.path.join(_BASE, "play.log")
def log(s):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%.3f %s\n" % (time.time(), s))
log("CALL %s" % p)
w = wave.open(p, "rb"); params = w.getparams(); data = w.readframes(w.getnframes()); w.close()
if params.sampwidth == 2 and vol != 1.0:
    a = struct.unpack("<%dh" % (len(data) // 2), data)
    data = struct.pack("<%dh" % len(a), *[int(v * vol) for v in a])
buf = io.BytesIO(); o = wave.open(buf, "wb"); o.setparams(params); o.writeframes(data); o.close()
log("START")
winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY)
log("END")