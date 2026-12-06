"""Read raw Y16 frames from the FLIR Boson through Windows Media Foundation (read-only)."""
import ctypes as C, sys, uuid, time
import numpy as np

def G(s): return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)
SRC_TYPE = G("c60ac5fe-252a-478f-a0ef-bc8fa5f7cad3"); VIDCAP = G("8ac3587a-4ae7-42d8-99e0-0a6013eef90f")
SYMLINK = G("58f0aad8-22bf-4f8a-bb3d-d2c4978c6e2f"); SUBTYPE = G("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
FRAME_SIZE = G("1652c33d-d6b2-4012-b834-72030849a37d")
P = C.c_void_p; U32 = C.c_uint32; STREAM = U32(0xFFFFFFFC)

def call(obj, slot, *args):
    vt = C.cast(obj, C.POINTER(C.POINTER(P))).contents
    types = [type(a) if isinstance(a, C._SimpleCData) else P for a in args]
    fn = C.WINFUNCTYPE(C.c_long, P, *types)(vt[slot])
    return fn(obj, *args)
def ok(hr, what):
    if hr < 0: sys.exit(f"{what} failed: 0x{hr & 0xFFFFFFFF:08X}")

C.windll.ole32.CoInitializeEx(None, 0)
mfplat, mf, rw = C.windll.mfplat, C.windll.mf, C.windll.mfreadwrite
ok(C.c_long(mfplat.MFStartup(0x00020070, 0)).value, "MFStartup")
attrs, src, reader = P(), P(), P()
ok(C.c_long(mfplat.MFCreateAttributes(C.byref(attrs), 2)).value, "attrs")
ok(call(attrs, 24, C.addressof(SRC_TYPE), C.addressof(VIDCAP)), "SetGUID")
NAME = G("60d0e559-52f8-4fa2-bbce-acdb34a8ec01"); IID_SRC = G("279a808d-aec7-40c8-9c6b-a6b492c78a66")
acts, cnt = C.POINTER(P)(), U32()
ok(C.c_long(mf.MFEnumDeviceSources(attrs, C.byref(acts), C.byref(cnt))).value, "enumerate")
for k in range(cnt.value):
    nm, ln = C.c_wchar_p(), U32()
    act = P(acts[k])
    call(act, 13, C.addressof(NAME), C.addressof(nm), C.addressof(ln))
    if nm.value and "FLIR" in nm.value:
        ok(call(act, 33, C.addressof(IID_SRC), C.addressof(src)), "open camera"); print("camera:", nm.value); break
else:
    sys.exit("FLIR camera not found")
ok(C.c_long(rw.MFCreateSourceReaderFromMediaSource(src, None, C.byref(reader))).value, "reader")

want_h = int(sys.argv[1]) if len(sys.argv) > 1 else 512
i = 0; chosen = False
while True:
    mt = P()
    if call(reader, 5, STREAM, U32(i), C.addressof(mt)) < 0: break
    sub = (C.c_ubyte * 16)(); size = C.c_uint64()
    call(mt, 10, C.addressof(SUBTYPE), C.addressof(sub)); call(mt, 8, C.addressof(FRAME_SIZE), C.addressof(size))
    if bytes(sub[:4]) == b"Y16 " and (size.value & 0xFFFFFFFF) == want_h:
        ok(call(reader, 7, STREAM, P(None), mt), "select Y16"); chosen = True; break
    i += 1
if not chosen: sys.exit("Y16 format not found")

frames = []; t0 = time.time()
while len(frames) < 20 and time.time() - t0 < 15:
    a, f, ts, s = U32(), U32(), C.c_int64(), P()
    ok(call(reader, 9, STREAM, U32(0), C.addressof(a), C.addressof(f), C.addressof(ts), C.addressof(s)), "ReadSample")
    if not s.value: continue
    b, d, mx, n = P(), P(), U32(), U32()
    ok(call(s, 41, C.addressof(b)), "buffer"); ok(call(b, 3, C.addressof(d), C.addressof(mx), C.addressof(n)), "lock")
    frames.append(np.frombuffer(C.string_at(d, n.value), "<u2").copy()); call(b, 4); call(b, 2); call(s, 2)
call(reader, 2); call(src, 12); call(src, 2)
mfplat.MFShutdown()
if not frames: sys.exit("no frames")

from PIL import Image, ImageDraw, ImageFont
# Y16 values are treated as centikelvin (K x 100)
t = np.mean([f[:640 * 512].reshape(512, 640) for f in frames[-10:]], axis=0) / 100 - 273.15
k = 5  # 5x5 average, so a single bad pixel does not become the min/max
c = np.pad(t, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
m = (c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]) / k**2
def at(i): y, x = np.unravel_index(i, m.shape); return x + k // 2, y + k // 2, m[y, x]
pts = [("Max", (255, 70, 60), at(m.argmax())), ("Min", (70, 170, 255), at(m.argmin())), ("Centro", (90, 230, 110), (320, 256, m[254, 318]))]
lo, hi = np.percentile(t, [0.5, 99.5])
g = (np.clip((t - lo) / (hi - lo), 0, 1) * 255).astype("uint8")
S = 2; im = Image.fromarray(g).resize((640 * S, 512 * S), Image.BICUBIC).convert("RGB"); d = ImageDraw.Draw(im)
font = ImageFont.truetype("arial.ttf", 26)
for name, col, (x, y, v) in pts:
    X, Y = x * S, y * S; d.ellipse((X - 9, Y - 9, X + 9, Y + 9), outline=col, width=3)
    txt = f"{name} {v:.1f} °C".replace(".", ","); w = d.textlength(txt, font=font)
    tx = X + 16 if X + 24 + w < 640 * S else X - 24 - w; ty = min(max(Y - 16, 4), 512 * S - 38)
    d.rectangle((tx - 5, ty - 2, tx + w + 5, ty + 32), fill=(0, 0, 0)); d.text((tx, ty), txt, fill=col, font=font)
    print(txt, "at", (int(x), int(y)))
print(f"median {np.median(t):.1f} C")
im.save("temperatura.png")
