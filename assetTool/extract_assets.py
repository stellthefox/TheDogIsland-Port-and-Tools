import argparse
import hashlib
import io
import struct
import subprocess
import sys
import tempfile
import wave
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
SECTOR = 2048
# False: identical sounds/textures are saved once (index.tsv and the GLBs point to that copy).
# True: a copy under every name/path the game uses it with (asked before extracting, or --duplicates).
KEEP_DUPLICATES = False
SLUS_SHA256 = "9f869ae6d1de656a5632cb91f7b60ca16ad6494bff8325d95f47bf3eb1e3d98b"


class Iso:
    def __init__(self, path):
        self.f = open(path, "rb")
        self.f.seek(16 * SECTOR)
        pvd = self.f.read(SECTOR)
        if pvd[1:6] != b"CD001":
            raise ValueError("not an ISO9660 disc image")
        root = pvd[156:190]
        lba, size = struct.unpack_from("<I", root, 2)[0], struct.unpack_from("<I", root, 10)[0]
        self.f.seek(lba * SECTOR)
        d = self.f.read(size)
        self.files = {}
        o = 0
        while o < len(d):
            n = d[o]
            if n == 0:
                o = (o // SECTOR + 1) * SECTOR
                continue
            name = d[o + 33:o + 33 + d[o + 32]].split(b";")[0].decode("ascii", "replace").upper()
            self.files[name] = (struct.unpack_from("<I", d, o + 2)[0], struct.unpack_from("<I", d, o + 10)[0])
            o += n

    def read(self, name):
        lba, size = self.files[name]
        self.f.seek(lba * SECTOR)
        return self.f.read(size)


class Vfs:
    def __init__(self, data):
        self.data = data
        self.nodes = struct.unpack_from("<I", data, 0x0C)[0]
        self.names = struct.unpack_from("<I", data, 0x10)[0]
        self.base = struct.unpack_from("<I", data, 0x14)[0]

    def _node(self, i):
        o = self.nodes + i * 12
        name_i = struct.unpack_from("<H", self.data, o + 2)[0]
        n = self.names + name_i * 0x20
        name = self.data[n:n + 0x20].split(b"\0", 1)[0].decode("ascii", "replace")
        return self.data[o], name, struct.unpack_from("<I", self.data, o + 4)[0], struct.unpack_from("<I", self.data, o + 8)[0]

    def walk(self, i=0, prefix=""):
        kind, name, a, b = self._node(i)
        path = prefix + name
        if kind == 0:
            for k in range(a):
                yield from self.walk(b + k, path + "/")
        else:
            yield path, b + self.base, a * 32

    def files(self):
        out = {}
        for path, off, size in self.walk():
            rel = path.split("/", 1)[1] if "/" in path else path
            out[rel] = (off, size)
        return out

    def get(self, off, size):
        return self.data[off:off + size]


_FFMPEG = []


def ffmpeg():
    if _FFMPEG:
        return _FFMPEG[0]
    import shutil
    candidates = [str(HERE / "ffmpeg.exe"), shutil.which("ffmpeg")]
    try:
        import imageio_ffmpeg
        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except ImportError:
        pass
    candidates = [c for c in candidates if c and Path(c).exists()]
    if not candidates:
        raise RuntimeError("Install imageio-ffmpeg or put ffmpeg in PATH or next to this script")
    for c in candidates:
        r = subprocess.run([c, "-hide_banner", "-decoders"], capture_output=True, text=True)
        if " ahx " in r.stdout:
            _FFMPEG.append(c)
            return c
    print("  note: this ffmpeg can't decode CRI AHX, so 13 cutscene sound clips will be skipped.")
    print("        Put a recent ffmpeg (8.0 or newer) in the PATH or next to this script to get them.")
    _FFMPEG.append(candidates[-1])
    return candidates[-1]


def run_ffmpeg(args):
    return subprocess.run([ffmpeg(), "-y", "-loglevel", "error", *args], capture_output=True).returncode == 0


def pac_entries(d):
    if len(d) < 0x10:
        return []
    n = struct.unpack_from("<I", d, 0)[0]
    if not 0 < n < 4096:
        return []
    out = []
    for i in range(n):
        p = 0x10 + i * 0x20
        if p + 0x20 > len(d):
            break
        name = d[p:p + 0x10].split(b"\0")[0].decode("ascii", "replace")
        ext = d[p + 0x10:p + 0x14].split(b"\0")[0].decode("ascii", "replace")
        size, off = struct.unpack_from("<2I", d, p + 0x14)
        if name and size and off + size <= len(d):
            out.append((name, ext, off, size))
    return out


def swap_palette(p):
    if len(p) < 128:
        return p
    out = bytearray()
    for i in range(len(p) // 128):
        g = [p[i * 128 + k * 32:i * 128 + (k + 1) * 32] for k in range(4)]
        out += g[0] + g[2] + g[1] + g[3]
    return bytes(out) + p[len(p) // 128 * 128:]


def compose(data, pal, bits, w, h):
    pal = np.frombuffer(pal[:len(pal) // 4 * 4], dtype=np.uint8).reshape(-1, 4).astype(np.int32)
    need = 16 if bits == 4 else 256
    if len(pal) < need:
        pal = np.pad(pal, ((0, need - len(pal)), (0, 0)))
    pal[:, 3] = np.minimum(pal[:, 3] * 255 // 128, 255)
    b = np.frombuffer(data, dtype=np.uint8)
    if bits == 4:
        idx = np.empty(len(b) * 2, dtype=np.uint8)
        idx[0::2] = b & 0x0F
        idx[1::2] = b >> 4
    else:
        idx = b
    if len(idx) < w * h:
        return None
    return pal[idx[:w * h]].astype(np.uint8).reshape(h, w, 4)


def decode_flat(ext, d):
    if ext == "txc" and d[:4] == b"RTX3":
        w, h = struct.unpack_from("<2H", d, 0x20)
        colors = struct.unpack_from("<H", d, 0x3A)[0]
        bits = max(1, int(np.log2(colors))) if colors else 8
        po = struct.unpack_from("<I", d, 0x3C)[0] + 8
        if not (0 < w <= 4096 and 0 < h <= 4096 and 0 < po < len(d)):
            return None
        return compose(d[0x40:po], swap_palette(d[po:]), bits, w, h)
    if ext == "mt4" and d[:4] == b"MTP4":
        w = struct.unpack_from("<H", d, 4)[0]
        po = struct.unpack_from("<I", d, 0x14)[0] + 0x10
        if not (0 < w <= 4096 and 0 < po < len(d)):
            return None
        return compose(d[0x50:0x50 + w * w], swap_palette(d[po:po + 1024]), 8, w, w)
    return None


def save_png(img, path):
    if img is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(img).save(path)
    return True


def tim2_blocks(data):
    start = 0
    while True:
        i = data.find(b"TIM2", start)
        if i == -1:
            return
        version, fmt, count = struct.unpack_from("<BBH", data, i + 4)
        if version in (3, 4) and 0 < count < 64:
            yield i, count
            start = i + 16
        else:
            start = i + 4


def tim2_picture(buf):
    (total, clut_size, image_size, header_size, clut_colors, _, _, _, _, w, h) = struct.unpack_from("<IIIHHBBBBHH", buf, 0)
    image = buf[header_size:header_size + image_size]
    clut = buf[header_size + image_size:header_size + image_size + clut_size]
    bpp = (image_size * 8) // (w * h) if w and h else 0
    if bpp in (4, 8):
        colors = [(e[0], e[1], e[2], min(e[3] * 2, 255)) for e in (clut[i * 4:i * 4 + 4] for i in range(clut_colors)) if len(e) == 4]
        if clut_colors == 256 and len(colors) == 256:
            for b in range(0, 256, 32):
                for j in range(8):
                    colors[b + 8 + j], colors[b + 16 + j] = colors[b + 16 + j], colors[b + 8 + j]
        pal = np.array(colors + [(0, 0, 0, 0)] * (256 - len(colors)), dtype=np.uint8)
        b = np.frombuffer(image, dtype=np.uint8)
        if bpp == 4:
            idx = np.empty(len(b) * 2, dtype=np.uint8)
            idx[0::2] = b & 0xF
            idx[1::2] = b >> 4
        else:
            idx = b
        if len(idx) < w * h:
            return None, total
        return pal[idx[:w * h]].reshape(h, w, 4), total
    if bpp == 32:
        a = np.frombuffer(image[:w * h * 4], dtype=np.uint8).reshape(h, w, 4).copy()
        a[:, :, 3] = np.minimum(a[:, :, 3].astype(np.int32) * 2, 255)
        return a, total
    if bpp == 24:
        a = np.frombuffer(image[:w * h * 3], dtype=np.uint8).reshape(h, w, 3)
        return np.dstack([a, np.full((h, w), 255, np.uint8)]), total
    if bpp == 16:
        v = np.frombuffer(image[:w * h * 2], dtype="<u2").reshape(h, w).astype(np.int32)
        return np.dstack([(v & 0x1F) << 3, ((v >> 5) & 0x1F) << 3, ((v >> 10) & 0x1F) << 3, np.where(v & 0x8000, 255, 0)]).astype(np.uint8), total
    return None, total


def mt4_icon(d):
    if d[:4] != b"MTP4":
        return None
    w = struct.unpack_from("<H", d, 4)[0]
    po = struct.unpack_from("<I", d, 0x14)[0] + 0x10
    pal = np.frombuffer(d[po:po + 1024], dtype=np.uint8)
    if len(pal) < 1024:
        pal = np.pad(pal, (0, 1024 - len(pal)))
    pal = pal.reshape(256, 4).copy()
    out = pal.copy()
    for c in range(8):
        b = c * 32
        g = [pal[b + i * 8:b + (i + 1) * 8] for i in range(4)]
        out[b:b + 8], out[b + 8:b + 16], out[b + 16:b + 24], out[b + 24:b + 32] = g[0], g[2], g[1], g[3]
    out = out.astype(np.uint16)
    out[:, 3] = np.minimum(out[:, 3] * 255 // 128, 255)
    idx = np.frombuffer(d[0x50:0x50 + w * w], dtype=np.uint8)
    if len(idx) < w * w:
        return None
    return out.astype(np.uint8)[idx.reshape(w, w)]


def extract_images(ctx, out):
    vfs, files = ctx.vfs(), ctx.vfs_files()
    stats = Counter()
    for rel, (off, size) in sorted(files.items()):
        if rel.startswith("icon_dt/") and rel.endswith(".mt4"):
            stats["icons"] += save_png(mt4_icon(vfs.get(off, size)), out / "Icons" / (Path(rel).stem + ".png"))
    skip = ("stage", "chara", "object", "acce", "icon_dt")
    for rel, (off, size) in sorted(files.items()):
        p = Path(rel)
        top = p.parts[1] if p.parts[0] in ("L2", "L4") and len(p.parts) > 1 else p.parts[0]
        if top in skip or p.suffix not in (".tex", ".pac"):
            continue
        dest = out / "Interface" / (("_language_" + p.parts[0]) / Path(*p.parts[1:]) if p.parts[0] in ("L2", "L4") else p).with_suffix("")
        d = vfs.get(off, size)
        for name, ext, o, t in pac_entries(d):
            if p.suffix == ".tex" or ext in ("txc", "mt4"):
                stats["interface"] += save_png(decode_flat(ext, d[o:o + t]), dest / (name + ".png"))
    data = ctx.dip()
    for off, count in tim2_blocks(data):
        po = off + 16
        for k in range(count):
            img, total = tim2_picture(data[po:po + 4096 * 4096])
            stats["particles"] += save_png(img, out / "Particles" / ("tex_%08X_%d.png" % (off, k)))
            po += total
    return stats


SPU_COEF = ((0, 0), (60, 0), (115, -52), (98, -55), (122, -60))


def spu_adpcm(d, start, end):
    p1 = p2 = 0
    out = bytearray()
    for o in range(start, end - 15, 16):
        ps, fl = d[o], d[o + 1]
        pred, sh = min(ps >> 4, 4), min(ps & 0x0F, 12)
        c0, c1 = SPU_COEF[pred]
        for byte in d[o + 2:o + 16]:
            for nib in (byte & 0x0F, byte >> 4):
                s = (nib - 16 if nib >= 8 else nib) << 12
                s = (s >> sh) + ((p1 * c0 + p2 * c1 + 32) >> 6)
                s = max(-32768, min(32767, s))
                out += s.to_bytes(2, "little", signed=True)
                p2, p1 = p1, s
        if fl & 1 and o > start:
            break
    return bytes(out)


class SoundWriter:
    def __init__(self):
        self.seen = {}
        self.index = []

    def pcm(self, path, pcm, rate, origin):
        h = hashlib.md5(pcm + rate.to_bytes(4, "little")).hexdigest()
        if h in self.seen and not KEEP_DUPLICATES:
            self.index.append((self.seen[h], origin))
            return 0
        self.seen.setdefault(h, path.name)
        self.index.append((path.name, origin))
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm)
        return 1

    def adx(self, path, adx, origin):
        h = hashlib.md5(adx).hexdigest()
        if h in self.seen and not KEEP_DUPLICATES:
            self.index.append((self.seen[h], origin))
            return 0
        self.seen.setdefault(h, path.name)
        self.index.append((path.name, origin))
        return adx_to_wav(adx, path)


def adx_to_wav(adx, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".adx", delete=False) as t:
        t.write(adx)
    ok = run_ffmpeg(["-i", t.name, str(path)])
    Path(t.name).unlink(missing_ok=True)
    return int(ok and path.exists())


def sce_chunks(d, start, end):
    out, o = {}, start
    while o + 12 <= end:
        if d[o:o + 4] != b"IECS":
            o += 4
            continue
        tag = d[o + 4:o + 8][::-1].decode("ascii", "replace")
        size = struct.unpack_from("<I", d, o + 8)[0]
        out[tag] = (o, size)
        o += max(16, size)
    return out


def hd_bank(d, bo, bs, name, out, sw):
    ck = sce_chunks(d, 0x18, bo)
    if "Vagi" not in ck:
        return 0
    o, _ = ck["Vagi"]
    n = struct.unpack_from("<I", d, o + 12)[0] + 1
    ents = []
    for k in range(n):
        p = struct.unpack_from("<I", d, o + 16 + k * 4)[0]
        off, rate = struct.unpack_from("<IH", d, o + p)
        ents.append((off, rate, d[o + p + 6]))
    done = 0
    for k, (off, rate, loop) in enumerate(ents):
        nxt = min([e[0] for e in ents if e[0] > off] + [bs])
        pcm = spu_adpcm(d, bo + off, bo + nxt)
        if len(pcm) < 64:
            continue
        done += sw.pcm(out / ("%s_%02d_%dhz%s.wav" % (name, k, rate, "_loop" if loop else "")), pcm, rate or 22050, "%s #%d" % (name, k))
    return done


def acx_container(d, bo, name, out, sw):
    n = struct.unpack_from(">I", d, bo + 4)[0]
    done = 0
    for k in range(n):
        off, size = struct.unpack_from(">II", d, bo + 8 + k * 8)
        adx = d[bo + off:bo + off + size]
        if adx[:2] == b"\x80\x00":
            done += sw.adx(out / ("%s_%02d.wav" % (name, k)), adx, "%s #%d" % (name, k))
    return done


def afs_entries(data):
    n = struct.unpack_from("<I", data, 4)[0]
    ents = [struct.unpack_from("<II", data, 8 + i * 8) for i in range(n)]
    mo, ms = struct.unpack_from("<II", data, 8 + n * 8)
    names = [data[mo + i * 48:mo + i * 48 + 32].split(b"\0", 1)[0].decode("ascii", "replace") if ms == n * 48 else "" for i in range(n)]
    return [(names[i] or "%03d.bin" % i, data[o:o + s]) for i, (o, s) in enumerate(ents)]


def extract_sounds(ctx, out):
    vfs, files = ctx.vfs(), ctx.vfs_files()
    sw = SoundWriter()
    stats = Counter()
    for rel, (off, size) in sorted(files.items()):
        if not (rel.startswith("sound/se/") and rel.endswith(".snd")):
            continue
        d = vfs.get(off, size)
        n, t, hd, x, bs, bo = struct.unpack_from("<6I", d, 0)
        stem = Path(rel).stem
        if b"IECSsreV" in d[:bo]:
            stats["sound effects"] += hd_bank(d, bo, bs, stem, out / "Sounds" / "Effects", sw)
        else:
            stats["ambience"] += acx_container(d, bo, stem, out / "Sounds" / "Ambience", sw)
    for rel, (off, size) in files.items():
        if rel.lower() == "sound/adx/system.acx":
            stats["system sounds"] += acx_container(vfs.get(off, size), 0, "System", out / "Sounds" / "System", sw)
    for name, d in afs_entries(ctx.iso.read("BGM.AFS")):
        stem = Path(name).stem
        if "_SE_" in stem:
            stats["sound effects"] += adx_to_wav(d, out / "Sounds" / "From_BGM" / (stem + ".wav"))
        else:
            stats["music"] += adx_to_wav(d, out / "Music" / (stem + ".wav"))
    (out / "Sounds").mkdir(parents=True, exist_ok=True)
    (out / "Sounds" / "index.tsv").write_text("file\tsource (bank #sample)\n" + "".join("%s\t%s\n" % x for x in sw.index), encoding="utf-8")
    return stats


def extract_videos(ctx, out):
    stats = Counter()
    (out / "Videos").mkdir(parents=True, exist_ok=True)
    for name, d in afs_entries(ctx.iso.read("MOVIE.AFS")):
        with tempfile.NamedTemporaryFile(suffix=".sfd", delete=False) as t:
            t.write(d)
        stats["videos"] += run_ffmpeg(["-i", t.name, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(out / "Videos" / (Path(name).stem + ".mp4"))])
        Path(t.name).unlink(missing_ok=True)
    return stats


class Context:
    def __init__(self, iso_path):
        self.iso = Iso(iso_path)
        self._dip = self._vfs = self._files = None

    def dip(self):
        if self._dip is None:
            self._dip = self.iso.read("_DATA.DIP")
        return self._dip

    def vfs(self):
        if self._vfs is None:
            self._vfs = Vfs(self.dip())
        return self._vfs

    def vfs_files(self):
        if self._files is None:
            self._files = self.vfs().files()
        return self._files


CATEGORIES = [
    ("images (icons, interface, particles)", "~60 MB, under a minute", extract_images),
    ("sounds and music", "~700 MB, a few minutes", extract_sounds),
    ("videos", "~15 MB, about a minute", extract_videos),
]


def ask(question):
    while True:
        a = input(question + " (y/n) ").strip().lower()
        if a in ("y", "yes", "n", "no"):
            return a.startswith("y")


def find_iso(path=None):
    if path:
        return Path(path)
    return Path(input("Path to your The Dog Island (USA) disc image (.iso): ").strip().strip('"'))


def check_iso(ctx):
    if "SLUS_215.51" not in ctx.iso.files:
        return False
    return hashlib.sha256(ctx.iso.read("SLUS_215.51")).hexdigest() == SLUS_SHA256



import math
import struct
from pathlib import Path
import sys
import numpy as np
import io
import json
from PIL import Image
import bisect
from collections import defaultdict
import hashlib
from collections import Counter
from functools import lru_cache
import base64
import zlib

_catalog_data = json.loads(zlib.decompress(base64.b85decode(
    'c-rl~X|E=^aW42*jQ(60Ft}6SEXfOIY+u9jz!(@tA=mDLs;e5+)zbJH{_hi!8zYk$Stm}n=1RC_D}g@m!+L^iFh~Z2|Mks3{*T}O'
    '%|HC^n_vC=e|<A_pQmp>e)`XEe)UZ^4AYMvKfRlN{N~L!AG+_S({FFV7<l{r_#VL@KmPP-*kKNQoaY~>&)@vY`3y1t_Zua@mH6$2'
    'Ka^~&SMxiG-(C2#57}8YznA#^g&z#K^oj}!l7Mg(02z|e*HDxM#H#>rY|i=;BuPNJ3W&kP64e5-Bp_b}<Pv>Q3jiYsIDkVy$vJ{v'
    'fHcbBI?AjG9)h}?f;7y)HUbL%sxN^w&fq%EtabSR>RtrWKm*?hhy{wiill)C*MVl8^XU~OkOmsWMnEjVt4A_O0}ZYN&3b1_)(a?-'
    'fYJykF<7G&V5Na(uLI2n=bXL-RvKuw8E7Hlbfa!$D-AT;476wxfV!JnX`tC=phbt;NZ$t1K(oz2izz4lK(o?7v&}$D5TagPTWO%#'
    'W}u~DU(-#cfo7Y5mI`>iRbi!pW}AVQZG1&Hb<#j{%|Of1y`q~sX`s1gpylFTVR$)d9Jpp26jayxZtA3Q;F@tz61<|DI%yoZ>o{;|'
    '$-JVQI%yoZ*a-0H72VWH<G`gxK=xK|**VFwb63mG0S@F>w1G6x+;yNim%=N?ftLoFH_iIVl%lsPyfn~!yFl~t73085Gn%*U3ede`'
    '9C&FY`|C({0Ww-%Y5~$n_P!C2p+xmS^U_H6%}B<@K}z~6l18#`Msf@;dVL9`k?fn19E%D1Ri>9lvTsImvdQV!$zB@Cz8T553Rf>c'
    'th5tiZ+1em3F-xim9|1`yA^_lFRlZlT7Z)TGy|<TtKQ79(q@QlH$z;(Zshb;6eI!Hf#&h2T=Z2GB>}M!;BC^X3M*}f*mg6-n^dB9'
    '!^=vWA-3HN@em7+G_`;t3Ahe4j|*k1FM+VzV%yyoYym8mx|@PDlAGNYTqfJBA7~(r<Yu?UJ6Dob_acx+a<kjwQQL*AZv$y0H@ht!'
    '%@!BbBN?QT-0Ze^G+Qj_+dvx0&2EbiC=~Q1kVbN|+u{Q$3w;|%BN>{J98z)Gk?f=y&9yTcwt!Ka?@pT0Tsx!r?7?gIDx5T<xpqeL'
    'x#X;E11HUBuAR{Wq~MHRK#&An$3d{PTdS|4C<(ZZgRr!+z641Ua2*FBnWA3lJ84F9?Ti)@>I&^<h?8bC*Uo4mWf!8l4TKrZwKH1C'
    'I3p)@6@fI8n;9(>T#09O6@fI8p*^O<IZZzfKpM%-j224DuNVg)jpSxViw3Zg^a7-j+{|dv1ef*N6r_>d%xDpfq6GS0B#q=|MvGuW'
    'Ncs{;Be|K;aK?vF^d*o+a&tftZO|`copeCq+5?Jcv6t$#sg*`@b3hRtMB~-n)Jh|{IiQFx_|jN*!*|`MZumTXVgioe-Wp@*<Ma#2'
    'fJ%>+b$S*3TUo%{lZcRWYk0j(1jr(Qi%2oIQ_hz}!1~>ZsL(DV8MIE-6}9q!EP|IJIeW8n_c9Sy7Gb#v?5x&lOJUdVPDF(c5xL-y'
    '&aV;yvIt&L8M4a|UnRoIBJ9ZzCE0ex_9YQ+{q96m=n#<-PNJ_90kQ~QQ3c3RA-+n4l|}H1LPG=e&F$CkPDF(c5h=#f*cvYr0kQ}<'
    'xdoXL^%^9s-<^yKRT<v6{7M-h%Q%+<YbvT+Jg(oJj0#m5r9f0G^pyx?8K-i9&9sNEl#$l&PDX{Q47AXUTBWZ<Aj>$H1II`4+Pcc?'
    'cPFDlhYa%NX${Sn$pBf#sT^pi;TSQml3`^T_9P===gr#jQP%HHMuiR;4jbGRWnJL{artg!FsRCK@n$pbWimjPacU12y;Dyf8<CY|'
    'oZ7<`$X2UMaIL$1cQPteof)l7K5ENh*Y8e7g{q7Y^i$ME1hR}%d-#mS&>B{_s$RZ385KHY1c=US$KXZ;vW!zX0(C2OIsE$F$*543'
    'kzCH&alR3OEaOxTv~#0T%LwatC!<1Dh6}-I=ctVcWEtmj#Bk#P_azx|{qAH`sLCj=81*<`i9nWdDo3(Vf?DscL{^q@(pM?qawlr*'
    'Dy`q0j0#m5soeN%zDx$lGEQ}s4c3&_E`hv$cQPteWjI_IsLQbufh^-(j)?k7txL-K-N~pBb0tqVUcg_FVGVsZ5)Pnxl0!_^o7eEa'
    'l_i|ZP<-<Kl`=q<acYZ_aFDC(3D)mUMun=+x=Fs>&HIuJyMA{vDpX}SAJucmMg+19ILU|(+Vh1k$#Cm;C!<2lzu(`SX@5zEU%xvU'
    '6*^?l!azO#HX@K^oazdV60e@0Y*@cL85OEB@|}<N%VdBo<5Ui7l2hC4Hm={Dj0&+U7rv-%E1TBuPDX{;tqW(px?inCAj>${RY7Z7'
    't*`R>-N~p>y?bF_u~)JYfh+^g7f1@$msVeu^}CZ%A$Er(CrI&CGC-DbE=NJDL~C0)L*I>r1E{x1AX*2n;(sekIM<UWb*LSG4%Y8Z'
    'Mun;jYze2`N8E@&mT_tevev^ZWms8;Jzu)PwT*U+JG*{&GAdMM#Du1Few7T6Wt{7(l%TeAHzF&`u;<%1kk#|7bL)2}qe4|i#HFUX'
    '9De=oWK^iiDESrRV<iGv#;HA$!-a=hkA(HRlTo26Bihiq7=1}bT)#UR6=Ju2d@)+R?$Y|*$*2&!@Kb_XuWv*k%YgHpAFH<!U0%OC'
    '85QE!exlXxDQ!d`%Q%&z;7kizd)k%tyOU9&DkGSr-e1^=K$dYXN6Hbjy4{=gyOF`5dP4_HQl9~DL?Fw6^ED%!&9(NMhxNOYQK2d$'
    ';V{>p5p6^u%Q%$-Oh(PCEr(sdI~f(KGCX9b9p@Vn$TH65NaXu!Um+vP<%pMZl#tA;>MF|RIPdW}Tnq+%-*xMEC!<1DhPV1TY9j(!'
    '#<?5`^yg{buiu@F3e|gTIQy#C%^MNOGEU{d1+CtO^I`q&WK^iiKs!-A4{k&t%Q%;#;B>B?&o?3~%dn?Qa}HiH2BSO%V><?Ygd6AN'
    'FUd&jcPFDlRYtL|(205d?qpP`UeB}k##R4iGC-DbYIAaWQ=gj`L*I>r1E~Bld#ANY3eb1QzXSDto{f4vRV;mX{5w$jv(ukF6-VD4'
    '{|?mKc^<p3(oP5R%DZzrtU%?*=GE#ZAb&Xncl<k0@8*HKiSzR!{<lVya2^NQTdVa^0di$C_D;eMRQ_n4)=t}K?#oc2DkBFI)b+Fy'
    'fh^<H76pw#?OxtaB-hkge;4wyw^|vFzB>s!Q2BkZ`th*P+_y!A*lo;=CfcjYaNiacsxpcRRz2?g^4*rBLiNfd4n3{cA&?{6y)PYy'
    'sth_9FIpLK`EF%YsLIGV0@ZE45`ioOPPae7tDU2PoXqb1+&ENacu@NU0y!MPorD9Z{2?3d-qc3(R+exnLqa8@9p3=--AUMi%3pAK'
    'snz8x&3zdvRPV{s<ymc?B}XH;(}D-UF8Y>~l=kIDb6<uERT(&GYxlQ-oLV5<N!WqPpJPtmzlQ(53>B)EaUm4#`R+~xvW!!Iaz14B'
    'yt)xtS%y7dDh?^6_$nDrmf_C#ibK@;!S6&~mf=q_TnO5|yPZhxRc}xI%E#cf>mnd0rh7js4pkXBxun%0<fw7)E5f0A#~8J{RoV!a'
    'E`i+JwH#s>rL9_@TQbP*?M@C=8MGax+$*wl_2Ax~;t;!!?Tt~|&lZgtdvEJ-sLIGV`$2q_43K5OSw>RtpYKFgmT}T00S#!a?+*5o'
    '<-4t`3NabE<f5&sxO}%VDpaq?qp{<?c6_AeyOmKPb`75#QnceEFW;?<3RM|izprM=f&1R3;!u?l@8Yn2Nd_$6t&9p)8CiecXVK`e'
    '_cjTK4jIYl*8&#Y^4-d)P?h1xLR9uE@XL2Aqe4{%TA)_l9xD;ZGETZA1(&scpOy@dd;5w*RYojH>uYGqnfHFK<xrJT^uAOU((>KP'
    's89`7K~V-@DFb8~aF&ssc29UGva*bmZqMWeq1GiUk&|Vd?8J;Ur5_)8`EJ{zLM%E-$x%Jd%ktgIs8E#=jrtA}uIrZXP6mUjjO2{='
    '9C;@KS;o0vWmLUdU1DMRZp%@jLk3+M(E0)HL?Fw6vy9-hYucU2$};R(Mp5s9T4$E;uC5qVWxV441NM^TyOF`6D#OL39fJ-Hb9ZmI'
    'bEwKd!(Ds!<Ipg7_jWsns*H@<>P2gupFYrkjO0$3N^zMBxWSI#B_`V!Ms=$!*nVLYBpg_cLsZHO!}u_kY3w>l!j9EIMDA{6d_lq-'
    'WC=UQB;@E{<k!YoMsT8p4XYA7Y7k{D**;mR3<q{dz=`k1ZhMyCjG1OZ!hux@o&w?MdaJ{KAxhY>Dj@`TS#USTf*sOI5_YUg$TpW3'
    'X<5dC%Ll2Y4~$7DH~Y6=C_^{HBuUt@8aE4yZ@mP*AfcbLSW7!rCD;hr7?lKXvXff+z^a50UKk9Lv4F|acsMX7p{TV6E~-bd3_DgO'
    '6nkS8d`UtXK$NgyOhPE2>`Q(yMe0ijc1S?A;fqz4VaPd%5;lxUplfT&GK^*v%dlfiLVjT|zseF|?0Z4NfmI1;j62ZjrC>vEBndlK'
    'B_zFG3U(4_paWwPqI+4ya>kNu8YBrjc1VcEJFnDBA$1QDx<*2Z*6G@T0%J+N^}woxl-0d8+PN>Hgbk|_a3TD%a|Xszyf}*<SPdFz'
    '?F&zR7|S$^bKHSd3E0%$=xQl-RvZrpR^t*nifSEIWk_A0XHmk2F$u}PEItNfnMbi54vfWCH2GzbWGhSdAxgIQfwAC<=7q5s7)uCZ'
    'Egcw>kW5l)zFg)((%uJFC15+e%zv7(bXhLLj<E=lV4`w<Knfov2|LC@M7s2{2<(-m^mdkN>A+YBM*~GEp)<Xa#`J-)7>@CUZ__Xq'
    '7@VYA53EWk&K9M0-^JcZy7j<#n8+9Ugff=YnIuWru_^(VSugWct1MX4qSiRDDj}z=ZHL|ugD7FgSggxzqSCtWgP)|9KCmjmf=k*m'
    '^hU0w9b@4%DdK2WO2`F72^&@=U_F(j)82!zgEZm}tV$?YimdBP!%#%ccVIQ-W%34;BW?sYODn|#J0y5C1hi|QG4|qW_rR(IEW*p8'
    '*D{vTTWL%mSe1~S1!Zp?Cug!GVaJ$+;*8QVp2`H0C2(Lh@@Nb%jKo!0W++*zr2{)8M8IMwEwXt8QMVpgl~6#t3+GJ$sSFjX!Bgq-'
    'wQdK?TU_-^5)Q1!P6Z1=XI1)OCQ-tH9TKbuP_E;!-Fzo#zKR_ZaCPF9;{jQQ5=03b#w1XnOJy16QnDmr$7=M~fE`$8d($aT7Dimf'
    'n1o=xvM&`}aL$s19jg+Gr>#U?8M=8el7t;QBqX}Kp_@g0nWt1F2|HFL;0*V&TZNUSGqYp~RIExs-KX4}@m+APmn7_1m4KQxc&{r%'
    'v~n4uy_TVr7y4f_mfp(}`pcd`!u7OOS^~bCdnf6o1FI6Eb;`3W-y3noUNI)2ywF>Zu{?~pz8P@^m(xYJXYBhffR`lfSe4+QyzI3x'
    '&N4no7#j(}zRbV7vXJE{jfVp}qB-Ndnw)O0(vKFz-g;nFLMC@#U0)hgmL=?1jjL_dHlH8+5=99+RwejSly<A1K-PQ*Rwbalq#e_!'
    'pMx}}5A2XYQ5lNYjfW{)kZg?us}h!n-*n?)8gmkBX~(LBh<!;pre~L<aMDz<Ljs!i`DJfjF_x0VF@0cFg2y?|>c+!dW>NDU7?V&y'
    'xkB;t<YvhtJFqGtrJH93z9eBtVms_um5@zTj_H6lymUHHu^K8LLQJ}y^+31KW=TT0%s_O}(p%jrK6!*n?NG5Q0n6oe>$qULWW+M;'
    '7?Y5U)7H{l<XW1`wU&y>R=1;z>jB>hc5B5B325-SptD<%MLZp-7?VJ+B1ByoCS1}=5_YUgAon}n=>W2bXNnc85-3EhZj}}2kw#&K'
    'Qn5oqgkqy|JXr6%mn7_1l|WmGQP-Djv0aoT>{yi$vMZo#2irO6Jg#C@LJT+er@v5!DNkZM>{yjR&J;RpCb-^8rvnvZZ-hipu6B{7'
    'gCt7WF#ZaOH_BS_W|DlcDt1W7I6jo;qV#G>H%Jn8j7dn^Q~coLFiO4kz^a5m&Ocr!0T&^XZauIn0sB(ao%kV(c;Z(vCL!M3%YH5c'
    'T5w4k4+nNgKmp*Dx;5lMEW?3S35gb?$})_d?Ij62c04v?jI~O;70u9I+V`$lmEhrp4}~(8X%c7A1FO&e-~uS>JVHX8qby;^n1md>'
    '?zAkVGS8CcJFqH&^oDMQ5^@+t-Fje$1RH~PXFcR7TQdh%B_s>lTFTulS^@`FC6J%7Zht8hC}J57?2zCn;+ArrF8yGn5qDtq1u26<'
    'lw-QXx{!41fmI2~1*1Cw4}FfJUOKQtLcrB&P};5i2t7y=cI=Q4Z7NQ=jvJhK;#aXMA?6pxiC`>6^!Kh<eaH*II%O>llM(0X1FI5T'
    'F3P?8F#1mNimzCekgd~>>B$8voS{_gkdPBv#!B0Jn!M!iU9m$#2}WIpc^ajYri!um)NuWvR2$LsqH?WR6#?|Dx^9;YyLXiIM#ZWK'
    '3(hJJYNEAX+BU8j6H%}vPAMYJMijAQRm5`0kyVofJ%J#pzlt#tXqh=>DI!i>f_ADHf7vd)@EJfx69-wuj#UxKm7=YvG|kd!e#NSY'
    'T(VU<SfafvSJZ*kC+CbWXp4BAh*|Xas#q0)dfY2r%3_yA$BK$E5ed{ouaARRiUVVB3`YOLi<pe&p`!Y>qMWri>-T37gZH9{17jkB'
    ')w-Zy&(C6892gUkaXqP9*Tqrxqp4UG;c@6GU3KEv%j4p}s)%49y(|tLqnWKNV#k;W)E=O7V~-Qot|a2Xm<YNQp=|DHNV13>WA9?3'
    'epfo<<D?^(;=q^)+RwL25kYS517jj^@s+ft7<*a7j#Uu}CvVW5KqX_v9#t_WB4j8!Hw(;_SWy+L&u*d)EK%2^k{yc?MeG<8;cZkd'
    'Es{fvPZDupRRr2lFN|PQX}p<45eLRZp#7nANJ)MY9px&<o^p*4in2!qikT*eIIt=LEn44(9NhlN4S(N-F$Z(YU$Oeq7(Fc4y8S=#'
    'FZX5y{vG4|wzSWsJ@J?9g}vm8G5#2G>yZD*KR@u#Eq}h*=zZevg3P~Tj2{iB_DP3F{^5atX!-rkb0<&yy_5NOjPs+V?=|()mqF&='
    'FwS3M`%L5${{S-ojxqkcysDw$FLM3t80QZ+>iUU)G&28=asHfJw+fkmFcvlMJ%7dO%Xi?(zeUAAJ@8Kre}J2CP*40W$oxCT`Tb33'
    '=|}!9%lut#_+zxH{Ns2O`FD)-7uEP3$j?{iFHQYK8`^D|NB)QQ^=<n`uNuFD2~Mt`9pn7*Cd|+ye<$aE$2flp?MChse>5`xjxqiO'
    'H!gOM{ON%|wfz1jwCN-NL;J?IeN(!*O!mZ&6OzckV~juJ|3Fhesej<_TYid!rKz86W&R!G{GqhrARqaY-2Zos^JmbF-`qd&_bq?H'
    '<)B9YP;5$xf5#X<+Rv$|_#eh^X~!>FK+!AsJCONzjPvIRPSZcThxxZ_=3lf8Z`NXu{Da)SJI48)(~aN$VgBk(%kPWEenyUm`sr`#'
    'C*52Mc;p`*_=lFi#H6x+29WD##~4502nd??9Uk=m(CB{){$^k0k^iCp3~m3x3BJ9$^29%SnSaMPe@P~5`sY|4_)Ei2JH9IYJU+~i'
    'V>3Tm>u#QwdE%d}oc|r;{6V!pfE*9{bL!gs=Kx;CKR@u#4L{BZI{h#|^q;xyKaS#~XzG7{sGqs5A6#-oRsWnH>Sw;Gp9CuVfll`%'
    '{sZIu`6kriBY%0|Z^susXrZw`!N~P<V4UAYmHkgA3nD*+mOtLO{6F$P)DPU$Pb%%zjz|9SA^&5W|2v1#Cw?p2ZwJQs17wwb0yfI^'
    'vtyk9F5t!^fA_%Owfz3Zz3++NiSY(2#`$S_(e!^O&+iAu_-RS0%l||Fac%#J*ut9m9sEQ4`nG*z^hTrq!S@gReapYx7E$nrhyEYh'
    '{-1DmQRP2mIsYLy`A;q-RsWB&eSTn^AG?%he*=}dTt7R;_;LNNT3<k%AM!sp`OglDYJN-){WG=wGe^@p=RWew_ThnX{&Ev8^oc*q'
    '>!Sl>{Keh`LU`nt?f(Pg{J|uReTWNkIsc`de{sfC+2?diN#<|#o1+~d&H4_yhx~V;<qx3R--d_vJGAR}XR>a840?J0?Z6m6Me0z^'
    'FAwW$XxG;c{LM3~PyE9}{)e0VC*A%P45M8CJI46woLRHJhEd+%J21{4Qc;bs@xgu`8~YjievX>`F_<3o=hWy=N5KMA^)t!)w+F`g'
    'UDEac`C)xDyEgyH>h%BoVE@mh<u5l+L_P9P5ByWZ?;)x7hwa1q(YEVH=UrB<@2rv6*9XS=qgU+@Q(O|6e{S=ilj?lOF78$W|Bf+!'
    'w4PPxI~Mu}{=VgRH`ijG`0Ydc+O~bkjaOs8Sz8|X+x{PlQ;lEi<o(qHWBl~Cvqt||7a#ar{TAs(BNhKc`?|J$V@w+Viotq$|M0*#'
    'e~DIA|NfzUecQgt`mEAFK|X&uFwP%z>uVe01AlD!>2(VYf05^}1FQUGuq4g;+IA29ziawGc@(JjH|)dtlx@$aJQ$sSh3y{tPuKJx'
    'kLnXN_Mz<``cDsS{;_*n75{_&??apam{jLGwjUqzKeqWVHz63F_=gAmGc@|gqy6br?K?j7pRw&f&KRf4|HJu?ZO?Z+E--ZCYm)ch'
    '4vh1sn`giu`5)?kYU|(S>{avcG(GS)_91c`)%m8K<@N7@aekXr`x|y19{7irA9c27{5m7gj|ay2^G)!MM}Ggn?_2(2vZj64NKF!d'
    'yx}iKvwm@=f8cNXXMhqk<IBNA{X<*-!Qb4`c;rtH{Hf)Sy7jLEd4KP~IDfgh&G*D_<^7EVWBidkP&E0s!vlXizGBd=f9cUBk>8n?'
    'Khn!|8vgXa-|FXBbn9RDa6aPN^ATKoS*xml|DYdys~=LZs{JKg(8~Guxy^snt$&@L9`fJLFR3`y{uM4bW&Y6WHwuoY(m!E*;2&Fl'
    'dYea+{|En1*ZP0@9CiK=E<WhD*y^`jqEpp>e5jw;)=#mfsQOQm?ZX4({2?UG`o%q*zqt1N1y`(Dbv}rlL9U<NjNd>W?i%~bWqJL0'
    'V4UBB>U_|ZhyGbi%O9;(>HqT3z9qK&IcAOh?8?LZRhs!L09}aHwC{uer)&K`131vlzYpg}u021Z;Ja33e|8V{Ti4icfgHp&`-iR<'
    'qt#c8^Oxc^{!y+EgBSTXjPcvMXKkPOhll<@wEdsnx6tuF=!c=z4>l#0f027wzq@w*P96)o`FDJ<&qv$x)2o6S{X9O{Z)0P>1s86f'
    's($1z5B#O&k2?PZH$Lc}vDH70mcN?(PY?QMYV{9VSE~I7_pra=+Wif>AFA3vcMtxbuJ!*6KIr@(+$`_E9T?|Ny8SUXKiL0sWB&)5'
    'z%=JO-pKw%2gdoGQ|Sk9WdFAV<NVR7{FD8If2ME!GegK$<)4iGP0l|w{!wT=gKB@<!$bW*cf(&)<JUjz5BPR}AVlv}_Jg;wf7gL='
    'ejLF@#V_wa_;&vx#Hib!^mcs6f3v;_$>{bEy_4s!1LOQQWvAko?Kj`vKgGq1&i}-_?t#B+`BCNR>Sui5Z}nSBy8TJ-<@<35#`z1V'
    '_8<Ji{)TV&Hv+wms?yK?p?~_ee`Z`=sPx-|f2nW%OGA!E<^Sx%L;ZxC`pGvzU?2G(>Zjd53B@>-f2NNQ^%L9rSz>Ez^mFVV_}le0'
    '-Hy<l-}&^A|8$f8VpZoC{^5SBZ|}Fp<%WT#eINE8e7@nQ;{{Fq7umi&Fvbtyi)#MrN@peh9b^0!LQ?6U@nL=(oB1)ith-;}=R9VK'
    'f5#Yq@J8i-g$wdY;y*CPA5&1>4+?IGPU7D&#!ud3n*JZcB)#oeF~(m)R-G>g@~4&fcdYU!Q*J_-KJj;Gk4gMH#`x(1m1h4W46#V}'
    'Qx1&ryX;iwgJCKl^6wbqU!N;@Ie#>LC%mj#F~%RGZhnt;a-+n*V~jtOd%L22V=z+unTj#~g6d5X|7V~9A4L8}|D+OC@r95>K3_O6'
    '&Yz;nKRkxvfq!WEOH!Q=#whzo9a!bh6d^;^e;&?XVtf9QjkhZMKStR;KQPW8Z(@5s@h1woE%5Ic=U3`CROmq*UpvP5fy@&XKkbK0'
    '{2RvklP<nZ>|7DY?~XBki!xR9-_6n+4HaYjXgsL=PhuaW7t<@o`GanMKK9cDBL9YQ{-TR-69*Hd`Q^YEzo(!&n)(^6T>m@9`N6CF'
    'tK*PnasJvd&hL`y{vfJ=PHf*D<NV6|3vu*=%<qSWKkN3#;@B6les+xU2S_Ua-Z&1TeS2V>-&&P_avUdTMg9#t@$2qKAjfEA{_)yB'
    'gEOlA=Qz$$uKx`?@jG4roQx6m=Z>BDgX;VmIi&di6+7|YJhS%5PaeS%|AujXZ&c^k$T3Bke~JyiQ>`E4<eb=lcI?EjyT2bNpXB=Y'
    'si}W#09F5-Lf?!08+PK?`8Q$*FLM2F80Swq|JXP~5XaY!G5%<D@hjr&<ng;>oF8=YTjCs|IREY#=eJI^KOg7l#Q9~%PW-z4y@V!$'
    ')V>GC`3tDdmy?;q@pWK~9~bbd`_T#dAlbJE#`%*jzF&e-w0{na^Jm@t!~}C5ME(uq{3T>n{o7#0_T4eYpFtO24mm<6^M|hC*TpwO'
    'jy%cy`8s~{;-jqMA3^3Hq2ULW{gxbgnG5_o#`%-ZzcD#4*Uye|{;a!SnOumY$iHDH{-BB<m|XN?|KG6_zi$3YE{p5;1LOSU9<FI$'
    '?<P_I>=@%OUU$ESqA@0sf5SL`@H+h;=|+XXzhjl3g5Rt5uTo6X>wy*H{8?H5Y3#-Rxnqo<qCcqgL#A8k0{@P2{-WETM13B`{<C9@'
    '-)if>L=eZ<j&c61+dof5-rqa06Tj|$Un=;2BL9YQehRU!=|5#G;{3H^jNj2q2^#*c7wzW*<NUFx_Rmv4TCsk1jPZM~JHJlD)QkOR'
    '#~6PA=QZo2G@DMGe|L=WM+zUMsGq)*@9!Vj!4Kp<snXB=Lwwi1iSLU1S$DqQ_uT`3*YKn9pt@gx4Jh*ux#iEg`#b%Ee{A3Q$AU{%'
    'w|~+<#7FI$_^8P5K-E9{aeCmNTK;5J=coPjkpJl>|0SyYTlz`%?>#WapFwwjXE3sV?13@<;<Bp$3?TdG99ZS2>$xiXc7Wl5e`xtB'
    'D1_1Q%l<zH#`&F5`9}>fJ@8LA{9YBmZm{zC;DK>|ue+Zz*#3dPZ~5ufcn!ao?=Kt}<A(&Q`%}Zi`w>I)egybs3rkb~`Jw)ETmN)H'
    'UDbcOhyK~M{WFsLm8SlCS-%|^=l5APe_<z)>wmCK{U;n=8vQ?vvj5eAaeiD~Xzbfzdgz~1+ds2Ss`z-r!~8O|^NY_usP;F8hxuh_'
    '=NF%&&i)yuhyFRW{WIUaK>EZ#KlGou?LWA>Q~6&F5AnB$xvl>Kpo)()JjCA~n)us5(R+igeujtq4{iRvQ~8IFM%Hf!#`%@;^GA^V'
    'OAoB_2cwKXKR(3A9-H{s_yaD$H1^f_aKB@0?sqH#RrC7@!vp`&@+X~t>G*K}Vr=eT(BoF1ivKV^+`kx``xihFu~hr3qnGvnfiZqu'
    'ym*cMGd{#O7@PP8$nUc1d}MrxKQK1&2asPGUwwS=4<8%<a9mvA0M^`(7?T{o=)f31PG1WB12&XFIR9eU&hKz>q4JMH4m5HmiGRl`'
    'e>O2F;=_QA#?QULe_)K?8O{B7uxSVm1pWg%`02HG&HIlF$MnEIHT>Qv`VVpRf`1glIDfQ?_YD`0*~|R1Z}>Iuqanu_jF|r&WBe4t'
    '9TfR52`4;(|G+9g<f3`M5;^)YOa1e}D!-)=qh2w-I(np4;6Jd+?@&V&P5<w@)ORBPhH?IA74eaXqj;Hr!%qCg==eK3i2NJI`IA+='
    '&q5r%;9tkE6Mxq6_hyv(|A8@nYYbQwf68M0>=@^_n)lI&BTruB&y&CMJ6ocr|6>))`QNY;e^&Ts5=UR;{BIcN_fBztoH&L_&i{s;'
    '_%;5w#4&j}{~N~nQ9oo&`wk|F`QI_lAH7l4KSkje`8Vvuueo1O9FqSt!#ID|%`e>$2XXxF*onWW`p-DHEX`jBR{5j1)@tf!oO)v<'
    '{vBidbiSjRA14@$75EQ~@u%!H`qLTg<$`@%vC5wd-8qg5e%DL-r(%`A7*iDcs}wCrI$vPe!A}92v%>!n``b7O{?!bt{E%WQ3j5qS'
    ')F@K@99ZS2_YFbE?~KgvOv7)XXzItgoI8<!!#Ka!yst+bodJ=5!#IC1TK-PXf7dnn4-QoI<IU(K{vG4|DZ6Mi{88|qWEkT|`^V|>'
    'ABREaABKkCW>x)riYF=YZ`g@nwLWqbqtT1}8+PK?ynnH9baMS~80QD$RO8ndC)a;*P5oo<G^+OPyg0sg?8L8mpM^MvDTw?V#`$f^'
    'M$x_=4JK*)9$4k46{_NV3OT&#r1|l{7{9fe`2XNSKqFA#Kd{PA(QP#Q56Ce=5&1Wa^W*YemH!xp_y7!J{N8EelM_b)v3_=p^XvA1'
    'T(oFn3j7CF`GfT~Y4me+{VeJK17rNoXx<kie-$(-1^xr8{LxvReU)6AWd1ZY{7&<JH*!$KdWnC>IDdwaRQz79pB+2#Yu-mDj?l~b'
    '-!RT!Y|!Y><R$-DhMoAc;(ZO`$WhM!hB1C`H0OiFQF=N58+PI^it}sY=pOjHmLHb|y8QPK{QV7ovby>o9{7ir-)iEo62~a*zg6tS'
    'uesku9Mc2;bi=QC|A;u|GKl<h8Ls@Q`<2KMOp)x913U3+?(Yx><Voa*JYD%c==x`{!uz=lJMnAcyAp>FqJG#h&L6B-_5TpW_1A%&'
    '__NWqZ!*2ezhRs|x|me;pQGG=HtfV-RQ(61BP;PASmjR<7r=`BXIFezr2cbYl|SQ<(ClBKIcY`v@W42~(!N4-HS{9?hMo9}YJEr7'
    '>16&5<NPt`>ZiC#(w_&$_%j%z8NYq+dP#pC*un3X=cjc1egKhw!#KYORsHvUfl1`wFwP%}=KLKw=2Ard`Fwwb`00kOLO%>qiVwpu'
    '#-CzT?f>8kE=l|cR{3$w2b%L!?0^)dTHxO?#!uZ}Q$KSbJE?sStnvqPpV8>gxzA4K-!RS}jMwq^lNI?ljPvWx_mN|i&R;5a;@9ct'
    'xt~P+d0?EMo=;TO&)m!T-!RUfHSsx-V*qh}Kd=*j^qTXFd9YE;|Bi9~qIo}^IOP4?17rM-LcnS2e@Lzq`8SO710>D*VjjjRiu~g_'
    '{s!?o-TB2lx-8iz2gdoM>iiBlN*_f24deVdY0j6u8H=>Ou2|*A^@Z1*&w4ZYIY|6F#`&|=?9X`o|3Nrkt{CIT=}~k3f@$YY*q^Uh'
    '<xeGQ-k$;r@jOWU2Uhuu^P2e2#9@QXZ$rbc^Djb<*v}&WhH?I+dEbFJvb4Wiu@k?xeoB<{Ut*JgT%9WPGjeo;oc|3w@t2^`&&V-='
    'oc{ru{1?^w3pr-VzolY~--A)aA487bO8yTO<NT`l|HKjODDrO@=Xc~ptl^K+{8F(KziNGr9AgBLf5SL`)Wp{!j%kqVXBwLNNvi#A'
    '??wPo|Lhp!r|27s^_>snG)wc>fgSuFk};a~iw_gU`x5wf?8G0Fjz5%M<livPZ<A*K2RWj&zOESOcPje?IkMQk2X^9Dou48{iE{oo'
    'jPrZvjMwmYgPi|vX!7r~=KLBt29WbVK$HKVxgSIvW0Lc~VJCjo{t|M`QxW+$jPu8mHTGwijdcE4G0va7%03Kp65^*ZjPYaV)cB{N'
    'I`oo%RK+Skj;*B9&&l?Ze_h2YzcbM&?oZ+HEFkTFR;==STtI5p*Pg=R%lytY{7w@ej5x9%Mg9%r{6VLmb17o~IWW#2Rp(#G(G5}L'
    '->?&Z%vn`G1IYOwpviyI+&?9bG0FMguoJ%~z5#JegPi{j<NVoq&HR!(E6%?M#`!6{v8MhzC+)9RjPXaKIv@1Kx=!l<2Uht5Sk?Zy'
    'FJlj##J^*VKc}o(KlUKSXJc69PY|PO{oXq-onKUp@mtmV-Qb5{l9c}gtNa-UaM9>z3UV&l{|CnSL(t`aw4JoSTCvJs=zkjfYKl`Y'
    '*(V2f@Z;JvY2N1odLl*gkE&SZha5EVy@>-UME(uq{Ly3;e{rJyb6}i5>GaQBx_%V-yK{Uw<S*0$QNuq#5cxNZ^Mkb-`)V#@l=DBv'
    'CjV$5YUba$Ga&Ns80WW|_@cy7r1RN|asC*cj=$>$k$=NDf3lkMS>zauTt6Fj;@9ne&fOT3$iHEnKkMelxtj)Y{O;I^KkLRXn&6Us'
    'dtjWuXztfTpb*2t{9Ccg@5nt$VP6F^&tBx;F~(2cCz||QFW!%<SmpQ0IYoRV;+T@mKc$9W^?nv|1Un^(f5$j~(8LELj?#n3zhRso'
    'Cm2QlM2_ARk$=NDe^Kr4A;%Eq{136oe^L3bBF79e|AsOCY*hZG!NwV)#J^*lKRHEw35rMId$Im^jPsYMnO}k%-7JmY1FQUzJS-IF'
    'v%!yPkoXU*@+Vh{;(a~h$R&yV8^-u4z?@O>7a=|^!%qBBW1j?aQ3a8|yTq3ue%1L7a`e*vTg5m(E|7HfGZ#7k8^-yaPCxj`jMDfz'
    'uoJ(^{>0Ukw-Wz>RsLc@wf~76Q??@ihH?I=iSLSaIi?`k{}ns<qY2(=;#VLCoi|DR8^-yA(X3CAW035tigA9``+X3K3%#Tt4y^K{'
    '{i%sB1ffesI{&Iz<)?`ERx`f3)TK$}->?(ECO$lIOeu-{8^-yUD?AGRoW%L}z&JlPv0{Hd&=N@M{|CnSQNL;KXCX)IWd7JS{8n}T'
    'f*jb(Mg9#t@fVGM9de+`68Sfb^Q+>c5{DRnqhcriqVeBAjy}uz?{kxXx_+(VA0FCwXxrCk&Hg!ZjDuW1<IvO(_I|Ib|9LVZ|Auk?'
    'sPaz;J(?hremk(rkDbRAjs4jVMv5O*F~%Rg>i#Km3}X`cH;nTaO?*EH!x%fkf2LxUKcwt5=hw)QrTgO*<NU>Bg?|xp45EHMFvd?2'
    'r#0hi7$?d9uwtAa?N816cbJTHzE&~LZ=Gs=F-&fd`Q6a))2$&@{(~3mXU90d(taDJDEYTn?8IMG_7zrubt3<Uaem$T0&*1LeK&@2'
    '{;0Zt5$FkrQRMHh_FJGkNt*f@ry}`JR;=<z9KI_1a{@6wK*cJ5q8CCm`fZwfaeZ`Pl|SS1T4n!C^DOxvR*duesJUMpW>Y$8{d-`X'
    'KNpRE1#)!K{fLTj{^B+M1IRJhB=T?AiN6#b|LEoXZy4hTqj_J6IHoM;f5T4vs{2jk;`7kHbJM;+&%bE+!HD|vz)t){wLdwh03!d6'
    'G5%nSYX1;9r1(x1<NOXZ_iLg7koE^ER{0CWtkFNnkz+6NZy4t<S+oCx9G#Q-H;nOH-TFNmYh?Z%<NVI(@=r1MMSk$9;aB-@N1!WG'
    '0{?*>{0ZoVKn=f(gS39ESmnq0Misv(x;(`w@$VSp&sODM7k!$f_>dK={0<d_X8%0;JSHdc?-=J#R^$I1Lq~0P&wpT*KNuS{@zY}H'
    'qjZ0*Vw^v#;!DIhSt)*X#VUV9^`=?BAcxN~|AujX8?BB%&mi(|80YuiY4mfPI$uQo4Lk8`>!<JJ{P$gx{}7yJe8p*)<@^tGlmDn%'
    '|02f}<os{giC=Yp897Azq+*;u;iRT%-`Pv+ql$6<Vm0?`kRwU)!z;%4y)J$=aumoS|AujXFu|zmXLe5HpPjq%J5~I7Tu_-L^`8Ud'
    '{N8BJ*N_9G_`MZ7@vGtwBZn3H&w-uzi;~|<{@WGf{2?g$gE+npjPuhGkBUEu_U(b4_>+=fJio3O=TF-9?R&X@_I=YobJW~lK#oz0'
    'KTt8wU!3NADxw7<?ax$<@dty;YlZ$v&h}#dcZ~641FQ6BN=1s_UNOdBoUZ?r6r}U<idFtXYbK5UDJg*y`8SO7TUC6aNKfP%kw0JJ'
    'FA=|Le=L@4tkk{-#`&Ys_{T<CZWfV$!#IC2n)p=6F-h^mE5`U?c_UoGk2Nakp94GbtNcrm1Cp5k9pn5?^FBLq*ip{E9h>~S<W>E@'
    'cq`|B!#KZJ?XMz7$a4NeZu0N5#{UyJVif!5j&c5AHSx!gBah<v+A+=_t<m+*PPE?+?8L7+e~E=2(UACejPav-3mW~<4_-Q7uGqn!'
    '!8^_SWymplaewK+7(XuHRpWQGqZFT^VwK<Gkk-6^giG8a#XqT7<;TUZRqZd$a~LH1^S~<qa{Wt@|3uFr3iDUR7(Y$`iud1<W9}vU'
    'ykeC<7LzplduT%Sl7C3WI6p2r6#hBMMJvT0t61enjT$umji}7M6Z%iZ4t{#QQg#15`Dms1{}p5WXrF85ujI$sW{H2t7=OvC^NSR6'
    '7X<xWvC0oI2aWxV9HVr<xMG~YsP5mTP^{!%Q8C7!ps3n6&~b{$pDyw93&kJM#1BvOnx+%^%jJB$P^SWg{g9HKf-rwotn#CF3!3*k'
    'Qg%gpzpP@F-v?tf{?EuUi}inCoFCP{W_;x?O7ZzC#`ufRiuXw&b$OE3UlptTv3Qk#e(E|Wy`NaI%Abr=#m`AyFWz6M7~@yIZ<4xU'
    'km83_jPWbq??`>$iTd-vDu1T%)f)ZQ4@T^t2gdnJRPy5|@^2X9r}sy6{9cOxTrtiMs{K#oC{ld;igAAO@Kxo%ll)IAcH+-Ymw)m8'
    'W5qZ>8WkG*tsg;(A6qfbPa48&_{S*r{~crej%G+j{S4Mf@%<{s_;Gg8+#gIsoJOgC9vI`N=aDt_Kbc92zgMxH-y0JlYT~aVhj_kI'
    'G0ty|YJQn)UnKkCz!-nh`ERGm7boU_#~6POLE~S9936=DzhftUUH_k#S1RxM53KT|QB*YdkJ9XnSpNsc__J|Jek<M2t=NfQoBv+g'
    'AE+4T_epa<I?cFX6YFQkIDb;zk3)`5T>l;z<1b*6LjPwoivCd*tNavTS9AXtIVQ<Jr(&Exs{H?Pz6NRjs#xXs*;>u}fD}ztvVSUe'
    ';?J7+;m9Gzzp5DLcTV%Z57{%lod3`_`FE=KJCGw8IseHt`S)IPet{f0%K6W+$$u~!{}bfsrTe)R<NVR9`oD!q+MlTy=TBbQe`d+Q'
    'rD7-ktnpvP;bKOSf5$jK(X04D(r*<z@n?<y19CVizIVkqzb<|ea&$&)-yLK8#j4)VMUGyIzgn>qzskN{u7hNWf5$jK&R+`q1l83j'
    '-S4Yd<)`R-n)?OFF-h^MDt6+Js{Z5hB*h=A7~`kqm!|&RJay9icwme_dzJqNjz%x-KUA#pCko%L;}6pQf5lGxHtG126#u7UjGw}j'
    'DAq@q!%=#Fs$!Kt8=T-Z`XSh<Sdo9jPW(~xzG@C>>ZJNPFvjmeb-ypi&Pn&LD^~eS1l9dt<nYq{>x!NDvr0cCQ>6RR6+8HWcHcDd'
    '_i{=`oPQ6D@%!L3@2}-FBsu>(#`rU+-WSW+j-q{gV3i+e`ckalajb~(6)VR01Km*3@DKAS^6wbq&vboUF@8H-rVIOT6|4LXO$v>F'
    '3v%Q!i~JkL`Mqv^*IO^z4+mEHy~E|ZMnCj<mi#v=#`sfGy+4}=57PUa6|4Lqm;j3X8RW2%|5C+H{8<w}ArIpuz28)^${#5zv1Wc5'
    'CS%0>?-=I~PIJE_kFNKU{y8wlPeGY9?K@@hebS0m{*()7{PXivOec-617rNf22K35JjXst^ZS8Se$=U;IiE$2q3=Zg4Lk8CmHjry'
    '3FQ1w(B$7)jejh1%u&w&hMo9T=Z|?#W)SngW1QbR&HYN`ups7t$4>l3HUG}Zbuz!}8vYP8@ADP|leE84vC3Zpu8$P^=g2Wj_k${S'
    ';xC%}U&Txy#b2%1!EcR24ed1bGfmR{f{HPITH-0}6N&~X`HxkM@niqj_@@<!Q!my3fiZqGe>CTJ#rA#@&hIK#`O!Sgn)`Rf<t)X='
    's95E9K*y(9!{15%jTPhkILB-1-{n5a`R`+sf1fn(Un9rR%lRMrCjY@|{M(UZ0y+N^H2Du%<DY{Zv*iC-G0q=V@uevmtjK?0j6Y}9'
    '`C5q<B>T2vl|Rq{u%`b+J4@&L6=VE#yqq=ppJqQu{5w|p>CThJ|Fgu|NaxEHJMpXDH$)DY#r*FW=LgmO8su<6&c6#y{vm7PvmuA?'
    '<ox@t$v-(*7!7|ka{i-f@^6dAKO8wyk@-_;_?_x~<dWzWOo9KvDt|IgwZB)AH`4xg#ZLUH_}IiD>W2e6@vF|iN;W}?4_PtBpS{XI'
    'u#~Qs_75vo`Afh7tjT}ryD0MS7~_u)H0yWd7$pDOik<jX{?EiA?Y~uw^Ly3(+|p5p7Wfa0@fWLlKdba0?r&7=;HUSyRqrF0p59}X'
    '_;-x)yQuOHEQ9yb{zJtoKMJ&(_^V~4_e2E#1FQTLKT~slS|%8!`{Na>{9YOVq)Zm1{hx|)ejhaNJ0M3Vt}hOZ^Jmrm9&!xQ{$#~C'
    'KN>(f{!!XLso04>Y4(4RW0w3|D#rMo@u2CSlZ)c~a$ua_xvZ)mH%akTD#rPv>ioA%agy%GRgCe6=!2?%#@UMFYsXIfLG!*|nI<=g'
    '<7>w%Kk9y`c|W?$DU15yz!*R6&S><{oI26|Kd=+OD!xHyW>o3-{1vPG2};o1k3)_koex%w@#6&G750Az8I2Hu|G*eO`FAPS*T^wT'
    '@trEh`Mv6Vxr1W7nExF+@h8psT1Tr;EAmHculz}Me%INdbAtY_SmiI^ROhFi3$wKUSuw_+yz2a`^IbOx`zIAU_&tCD&Hd}n_t7|s'
    'f5$jKEiV-PCsMouf&aiNzoh^!n*JGGkoK=C#`sY|X!cLKG<8yZq>5F3AFu&5?VD4P-Uq2z<qxK);sYax7=Ni^j2}>?YV>FBvgChN'
    'F~)DvqEO6V9j+my_+1sN{3(NK|Do%xk>01P80Sw(^S%jk_&kaH8^-zRifGpGk4CJY9b^3T0ES}y-t|t5UsN&9?^W?#kt0jz*A?UZ'
    'N#$RG9HM`0#W;Uaz5m$tsIMgbaA1``8+&tqu>Uko<Byg8AG-ciH-7x|_FtyYpWaP>m_EJz+wPAaxRl|$?o;>Hn7n>W2w3Y-&Dl5K'
    'j32-K=2xFT{WR&t{rY`3{9cv^CwT!?o-sd9-lvaG<+CSwiI&az<?{aS<NI;?z@)7|+=v6eeq3C@HA?<j;)J%_gq`X#qD5si!v3F+'
    'pML-2ckez;Z~t}rgz_G$(yt#Ahn6_?_Mao|x80}Te@W!2gvOK@y{0;+Pv3VR-u~{p>4)#8PvhI)e*9LdQR~-_$+I*Z&|?32@}vT8'
    '0^uYu06mfMa)G~|x^Lf4q6~2Bcj}W6=^16U45=rsB2MiT$k^7@+i$z!yC1*%>BA^@2UtHQCK-D1_;pew6}3v?g-LD+EAtvDlHOf~'
    'aJ`gp>{?BQ{rcnoJAJzARB`=yr?M0`R73vHA3u)R;G(88ZvB`Lil&9@H?<70AyyH*Aqp7UzEg{kT49yITcIp_%!<+XyYJq8_x4}^'
    '=TCC4P3y-82kPl;G~KpJkt%DIavFkwg(+UqApiL8!@KVDPpF=MH+=V@`{{q)_AgV`kBf3<c~}1BqJDz~`l-YJiEU%okB^XCf~sw*'
    '5V6`;DZJV;U7XPLF(yUo0;?3>&*&a!Pz{!!#Ayq{`kf2`3gqjej$f*!O~BdGh|5hjg}VCb{d-I+s}yV3kLxYtd{h}vyA)}LUuB#o'
    'Tr{X5M59qE-%p=994a5=!Z=tzF32aK)yJy@{o8l%K2NfoQ-P>q!Yk!SU0{=APjawvjAmN=YZUWtKq<fZIQ$-szu*0ULZ|mqV>!Ei'
    'Cz&zP0{7?36brfvJy&QcL1kq~LgntVN<CFCcFUYK)%)v@KYsrBVK=SsdOxh+srQ@YQLAdEqUrPd4ow^UkLic;!McUKeq3#2hZA`I'
    'dEz83wTe4wsT`xudjH4n{pab&yO9R4ew^N0n|xH1=C>dFb$K9mzp{S3iE!4VSX!@<BDBmV<<!a1c8j3V8r53(=XW1|9KL&4_Cs1f'
    'UUw-i(b9gNJgMic^3GksU>#}(@!x%#y3e>k{UEQcyjwpW1I3aTTzRD&q5d{GaFUZiw@vfAci1aP$N&9LKmPtdMOiki-)T*X)++oQ'
    'S<?D<m38We)+FbGW*ziy_zu<H-+p>`J8oTEKQ4o|8I5M#{<`}S|K;1i|43`P$2|+1*6&oLxOg?cQrs6Lohy%C@AQg6{5K!IegE#q'
    '?{J3t^zOsAe14R=Jggt@im0A^w*HrpDh+^D>S+Lg$@CWX%ccI?^zM6P`>=02{oSYTKksDa^*cTMY-wM{zDm}!7&yNVUxI4I_M7ex'
    '-Fw<c`@gUr-~I-f-%me&u?@kl-)SlfLAUVzf@o<bSVf;SGu@MpPF1--;^27q?RSe|u$aaVR*!S*ce1Up=VX;d_tTG`KVf<K&Yn1j'
    '`}I2sEOa&I=L(dj^HtzU6C`JJ)6hS6KfHVY{-bO(n6Q4Q-B@p2*7TYxMOu-sQqFt6u~1YBMc@4R9=oPoUwQp_edXfl<uJVrsS~U+'
    '&L)<14m2yx-+g}j>*>>n?$dau|MU8B3Ant}wa4Fnnm!EQz1^41;;@bDciI6ct{6?LTx2~?qnp4}H%JzW$_~B=l(tV+QKvJa6b$~R'
    '*#;awe*R2TnyiO>T0gGvJ$7u>9QK>;-KS%TCoY`R`kneWE+Zht*GhV9tWDmjuV?bT(bzoyH2rZVduP$<q8(t@?_>wyg3_f|OOouI'
    'Rnpnwz-|F5(-a3Ut|s69<Hrx5yLTVxEa<NK!up-mceH3zY4&iY-;*iz<HKSltRF9tiwRV{qKc7rq&6|9igN|cZH>LnN+b1zRg682'
    'CbS7v?eo{afA_h&YZ0@4r`<d99ac5|$4?`UoG;81)~p}bK82j5G*<jsl)S^b$~r04l2DCX<qqqi7NkyK%le(>rkIneubm``^|wko'
    '=^j^7QrSMg`|e#YZ{LGizte$-!|5-mMMzW7D&f>HE-vnn>Ox2}_$uNw%eg{9*rI;j_QJhXZ`SX$Rs@q&XQ`4*Nz1J=PwK}|%pc8o'
    '`fd0A`|dN^-gh0&t>0-AwRqiR_qXr6&sZW%FuuTR#{2a<sZ`^1ZUTZxsTx<2XD#l6Ztwm7#NxdDm!E$8aeDt?7eQIS(`H>s6lmn-'
    'qW%TVuRl)j-rrkZas5tn1%(>X?0f&)^nU4upT2!3FOlN<ofa>J9@TlRAZeAf3OXP6qRkbaj{FANX#DBZ#AGdW!)NRW#+c=UJ82c#'
    'rNtEU;)e67`{Uc;{ktE2{N`8x{_o#>|M3qKd0c_PI)H*I(o@-SG3x*0%?`s*{0e)QNf*$Sp9<UL?FLggZ}W!yeJYIIej^W#wk)pj'
    ';5PCQGvFkU(2T0EFJ@X{dg#d6H?i=nQE>GQP82*IVHYbLVJ{f@0pt20ro`bcZn9HIWRg;>v<fFT#|<tqAWXaZ3{H8IO+m7-U?~?y'
    'p8CDqncny{Z^#;9@N72O8SP=LREqOj;bOZ@cCi#<_9DA?fvN>1m=MW1j$Wy+@ZjbRMm>rP%r_we%i1t^W`h$hK<yi>8}_d!uyKXy'
    '9~&e$tYF}M=T|reaF*a$YYj)~yuk@50OlKV0IqPi*15%bC1&J3R||9#re5J3=&&+j;R*iX`#+fFV4i%;Xd=W!5E4-M;5YQf{gEiq'
    'nK3z{nWd1Zn=C!U^#<rE)l({RC+YLx*Hk$toO5u^u-3(qiUh{ErYdOoJ4akT#8WC7;GqwT#6tTlxEM&j)I^!iqbTn)`JmFaxnJ}Q'
    'pgD9-McG;-X;G?#9RO32oAxOcWy=oMFR3zibrg8c7Nw$W+0vUem8aKePT2yIw$wwI2TJ6zKUl0S3cGPiwA6bKTO#aGSXuPG#Foew'
    '(mGVY)B%aZ@r2_Qtrb9>;!mkaUhIlrQl&&eu-=qf?Q0_1SAsqcOClU;3Co9i=$wd(*QI$&lmcLfqB{}sl!|<90#1)hs)Ch;S{JZ$'
    'WuA(5I!&1Sg)5VvTCA$<NVK#~UYZ#bVV<xv&<&VVBFcI+!^%YW3q5K*cS%H9cguTRlqh<ts)mVjZs%@eqF_U)W-c{F=cpzQTb@u`'
    '_=Tz1QzCK#3d33lsE`7V{5MNC<*Dq_LC3JlquauTQstv7IJ39%fWI!OurDOc6@;3tHPtc(vD(*Eo_r~&ZJgz)V6o1kT~ie@p{W}O'
    '7f-3E^UY(oR2Ggw>RWH<apaoFF4;mVSg43;9jGU&O*PC*oMB8A?Bd~ZqJm2a3%yWEJ?2zGI8))UNfc{=Q{f`otyIR0M1{*KdJTLT'
    '^G6rORDMlm`(&0>ncm!>YCt9WAOE4U3W}lc#wIv`dUz43KbfmZfLWqP72XCiB4AqTAf!N{=gk{byjGhdpzkh6J8<ME+PLn4|A}*C'
    '>ATC(4%8fFx4LEhiF4%WyUWoI)F%@?UBdfQw;GT~?dH3C$rFdzLxMPIwDq)^muB7!C1(RJ6W;h3xp{fmQ5264Z5h9*%FVp=akBt@'
    'GUVt-H&&VbXoqgIA1NAxeG`BiO0Kxw`V4_iTIsn2W?s^6?rJ}pLRJ{HHZw16+{m$GlA&>dr?lITG`E_I>}>n(U+0j>mhm}p*v-QR'
    'N1B|`NaOZn4u^S3F|g2fMWw*tbeNYZkZ&q!DF)|pH!qO}|Mf+72Yc4=cU0dOc$_!#g4RPKi{G+ZqeuoD9OGhjpDMK*=FNUIZZ*n*'
    'TfY6g6pXA-oF%D2W8lW=81e?AKEUpfPZs~!+3jDW`L~q&WIsCF4J#bbvapw0qq%r9j3dscWbud0ZCCIcIX(QfGznX)K$!fNHJpQK'
    'H|bR8^wQ1#uOlt?-|U9ZX4={^ZKf@1y2Z3blTJA-?eg6Y%L>(Dx!BOss?XZ36`dnv`HerVogjDnu*7_#T}6RD*{}>l+=pePITTxs'
    '^#Run!@jJu<k1z*%evI>%Q`d<Y1{!H^T7>ygQKUpJ{aD)>7MPrtfM*nlJh+8qn4hB#&+<VskimsY2Jngny)cY*7&%?6-c-D-bg+K'
    '6u^^pPqTM!ij0g|^OpbXu^+e94;o_Bx#J0*)}=JTxN4%6Hn0ULIC}4I?Y%hUY2+BTAO(s?vh`jcXh{?DY2{@Hv-e(lxEl2=U$=Fr'
    'Kezrz7w6G#B|G_5{SV~+2j}-SQ^@{n|NGkie%bzK<^E^S?{ga3X8YRzzV^RgsQ<a;yPbb4#NH>xPGP?Gzpwr8m+gNb_rLS}TTEE4'
    'PJiuxU;E!L(*OMO-Ri#zvG@0u=e^&2bMAZp$M-)B-@I{q*495EpZ_lYf}86<s0+L82Md=UYOmOS@K=st&OhLg&{j!UzS}CP5PNbd'
    '20He*AClzfx(-R7=;Q@^KkN6<L*5VK=v{%!LELQig|#!-ug#mB*s%`gq}zHf+C{i3Mjk#UA$4wB8|P$l#_r?UMhkSg@AiWmw5iM+'
    'diY9PS8@4n>#9QRd7(@@3ttZ{zaCot+(S!T8f^PQbcRBwQs&gVf8L=c_N`s>+Dw%mdA<DnGtcGTJ1mDJ5MrUIeb_7D6$his0bO?6'
    'kta69dME?&fAR6@;zd3Tc}=z68Kua0e+g%-ly@8au%@!qK5xjw_3J_Gs}5q9cm;79S1!_#qyw!xpJ&2y5bM_CQ#4lTzCki2em&Ct'
    'dZhbjaHP8p=CGa!B<i22WVl-R(z!2BMO3g(f7A<re6ts-SD9ZRn_qB#-3|*zo^W5yudn9USM%$u`SsQO`f7fCHNU=^Uti6y*O^~w'
    '`EGZ=D#RYQh4mKoSM%$u`SsQO`f7fCHNU=^Uti6yujbcR^XpaS7hTxiu7zLCF9xx<+n1+B@6WC;=gQZEXIsvH`^!o7_0&0B&c5S?'
    'KVANPx}?t+zI;iaFK6lHdM<9l^=$om`fjf$=gwSz$k)U6tCVp4Azh_hGj5~PwlXZ=Z7WxZy)cc#Lp+Y}-F_S&6Gdn}yZ^)N_nQg6'
    'P&_riO;($c-R-vnd<h<B^x#icbl5%g1HIF2E*>&&?l;*1wHs+}%l&Koa9mtKJ-qnWaPp9MM*^Jv;zG_1-RSp!joKoiD!{3ak;k#$'
    '{0ve8@?XR0g*(v1-8+XuQPAqaaYMJGH+@z^*I2SY&YnSi+C5|_lIc<~Zbc6%Y^Ex#9{S;ACXar%WYJKfg-r(DBvXX_c0eTWyEoZ#'
    'D|#lkh}8vRd72W*x%&-Fem9egCkq}(128i=?^%y=x$i-*DZJbc{-U9~s>69Rbp1M|Ia@8DL*LuMnKe~fRw7*g{*p#Br674Qq*Wfy'
    '9kiq?mRW(jj!tQr8|fZI_JNj#{>((;%(z$xn8+Hs3xsxp){BJV(ZQVy@CsZ8I2LCKu6(D)FB<Er<J?89`-{2?7i|?UDluO8uj;N`'
    'HKs{dHGI{W_Nu7e)d|X9^>Vs$TxSCtgSG_%eRnOe0OuBP*lU(}-FGc;nJDcgYuD2GOYy^{#p0#K;)Oq5{(ULe7PvMET${vQCqjSq'
    'I*ZLTcjd_8+5+)aEpU63#~}VtWxlxxM5Y#vNuYVmt@n}^1DVey_-nWOiP9aqH}14EVJ5S~iI$~r$V6tdAncByH0Pk|xVVvyarYB7'
    'i2_udeKjdU)CQMj)8y<3>gTX;HTg)3=99}Bu9lBkkp4Zv{H9q<Zu{31zKI;(P8(IpOk37c_H>KDJH8WDI@n+|x=AOVWp^d+(;Tim'
    '7bn!yCAfZ{YD~^#{GX@Tp)30|7l3RBiXFpd!F;%plCvHz#tgSSrhUi7*t}ZH5xAFW823AJ#Zbtiz}p-Au**hOPqjvOa@j1`4ckUl'
    '!X+Nqi<fC{cP~?V8IN`zX%=`@=eBa^w&zzOL!#;SYv=yjx&LB1x05@!J3S$1=!s$fwR3;%+<!Tp+smEXpE@^o%g_dV_}aO@cJ4pl'
    '&i%0N38&5-gI{6=f9>2~JNI8o=l=BWTlgi`_082R^#V68-|aqbh1g5G$<apUZD!!IC30QDm+K1NT=!7Sb)VpRTMg`Wjqk51Vsq6j'
    'DeHt{0o(f%3<e!_62K&iD|25b*CUI|mV~?R#9WGV-P{kC^znLRaVdSXE9I|Md}V-mt>V~J@s%Srn_<^~lAGPJD@VC<T)T_C=EGt>'
    'R4q%9o9unKB@We=_0}x0t?z<BZAY=mF6ZB9U<FTa=Rn=pT@uk-wy3Sm()J-i1ner-9VdcoqJ?R3_rXLNXBJ#%UzzB&BQyBr$U4xg'
    's1~)OjmK&9nrQKa$Yx8F-0Ck8v$m$}^4-={g=$TOWR^GYgqkwTG39dNi50pyKD}}E#B;3#+Lw<hu9Xm%QFTlXN22AlJ>@NtE6e<o'
    '%{dVre|KZps?!&8)d_VkeXXgb&X)j8h|tTBG+lT&CnBc7tr@5AQH$EIeh_OSI!N#0)-W_lc+6AG=R{@kCQB=mGlh<9u2ryv73+fA'
    '648}t%y@DvPq3a8n5~{7P7YK$TTgS>M2nXPPLN9?G$9gZ+~sm+B8P(+`jshVyUy0epAsz&F=kkqGKB}mw)6QcZmIF?R;C<1#Sjku'
    'B97{5nzni>E|7mia50|}Q9TWN>FDk_V8%^6<!R|pU0E*5V$Z{A8ks26^eGW6BX4n;!9>_+(EfAzTu;jz&Hb>}6TLl(#?+g5>QAr?'
    'bm(AOnSwzTNoPU8yTNuApCGNNa)3nVF4ZRp%|P>(o|rRk>epj^K=X>uJH0jlA<47%5i&Sb$0w=*I*9w<QIq-QyRE4T)tbT{o&|SM'
    'ocPLqciUJpFSF-2yA$jvjY;xrWY!}Ysw-N64s@~o`JreD!)Dl)?8wgu$fxI3MFqL2a4u?E-`)AkEvl7^dfK}V#hK+f&%eZ?hUL5M'
    'z!hRe&G`S~R7~%8m}&J93>0mV9_n<F>(?#OT*^As3(CN;=Pt9XTb@oRbKVjyk?CE&%(66D_0zP8ONHKYr)RO7M8n`WaoOU6_l>L0'
    'cs0@3`AuAo6z1P;r>u(;6FIak=E1m}?I(*mgWSR_&9cfmkIQ#k=M_5YJc0)=1z;l|gKe9@kXseyhb?$fkM1xmF2|=Hgzz4O1w|~='
    'T;faCSoQ^PCQq`scw+L-8_nK%3*f@d8W!mSd+)e8YLIU#&FkURdm{{c@1@t1v7Z>V`c2DsTay*4HEHQhO?y93GwhL9=!Grv(zCUb'
    'nC0F2#WtE2zf}k+8S=;2_W+JWG_!yUtJ4N~u;UP5X3v^v@kpKXnh3k3Bezvx4!4wOneD)=;^+nd#rs&CVU)F$m+!WgDpYI9Z|@V`'
    '?g?BYxL9Z$Ftj>|o=CZO>f=z&AI{}INRw!{`|o5lGqBUa$)OAT?6fOf8XDxVnb{srPDdxObo1d2y@SU)Z8Fo|X)`H8pbn)iFD&0}'
    'c`H=Qo404F?%U()2m)7k3>UQdv&(mzzX~1sqj9jf-`(f$>Ly{Y?txC*pV6$Q?>2uGs`+zJmRC0K^LKRvwbv~km#+RT+MNOL%XgdM'
    '3e^mIa8~T#6YL$_8Va-x=Kw%u%zOVXG>O3}er@jJ78t8g_$ZvdPQj^4>35he$QT;k{&j@~xv(cYF@?p4T-e|$*WPp82DJ9tejc<L'
    '4$F7jIu)uJj$~*^J94G*D!y(s*`_<G^+#O3+YDEzX1Mr5`|Lu7ui3dq<g)gv;JwpkI4$38hAVVrIMYQPCrr}`_5jV<IodF}^#5ZM'
    'K4-cEKwGw4zmLP-!BJ<C!NYw^p^R>K?_7*7+DVMBD=f%`g>zx49R4r6uvRYYX{AJ#4y5>(U05d<_T=@E9c@(QztqB(<+~lT6{>}e'
    'Xfb7RlD%qexa#$*o38cR3|q5&cNu0-&2XaYGOyd8K%-%AyJZIvJj9o->C@Qn4ZkjXz(wA&bJ`6|Ts$ljG+$GdX|P+%qUA@^d%f_t'
    'ZUNFZs2`Wbb)x8&v`=W0dS76xGLUQYti>{#sUd!?O`$en`EL7Wg^t>!1!(p{-%NHl;j+uLnaB^{Ax+@-3W?;Cz%OQ_9c=bBcQkbC'
    '8v=h>q0BDs^<imJg1Wd}>SI}wmOSO<d@Ry6W304dPl@bu9nqy_o5aw)7`l5~FK)6#-BJ=tw7e1lF1Lxoy6H`ca4APS$LbB2t&Tyi'
    'emGZua7mn!zgGV%tKZ7iZ_m|V#0M|FR=>Xbomsv+<-?#_{rijWx66g*;>7iO;PssSx?Oa=oMErmMXXaUuW=q<zMBGas20%0blDFW'
    'K7RlG#}B)E!D5P>f3odQuKmfkKZW+E*#4B-pK|+CX?|Kw#`8~Y?sJ>_+~z*FxzBCxbDR6z=03N%&u#8YoBPt{zO=b7ZSITLb{e~U'
    'x1FX!wbO)<0^E9Qggp*{k7kWN9Xu3zj|uA8df4L-AY_(AF$6j^^7TITnrOLQKjlTqP^^wM2soS*kzL}#xFvF)92H!>s<$Ls&avHO'
    '*E}t^`SZ!;A?#5IhOS?ka-z}k#??FJG4BWPZXVZrW~h=3<*5ddh=r<a&68ifqO1v21w2n>dEJ8&t??Q#QAtalymsT?VST&%6KW3C'
    ')}vdfq8HVR_FsPbK>sn)rCunRJT0o^8|-+q7hBFRmhr7<ua!N55oPaKl}#sbNl@ii&3$#5@{MY5?sbDI^WKiLRB;vCGoNsE2BFxm'
    'M~&*E##*bvOk#~6*iqxw1K6*Nxcj<{F%D8)R;<22o?MYPMBsXB*j^1QYnxlOy8QNC$$q%cZ^e%M(&h3@&v4vt-~^`?K0gSbTj4n^'
    '@3r3x*Ot5svhW>a!V{2#n<V_Ybrpg#H+>nz-0T?7O(B<dDL0MBZ&c=H068~1#&VNwE|N>OZDxd!l(`v=+)_KnbCa`cp8{Kh%#<zm'
    '0xW@oPzj+5r&Sd>(rGd^!~vIE_nE5Lo+*lig;Qm^o2SeYwP#tyP0Lab$QmF!q{fS)H)ghs&ue%FRHdHgJszvfZowevGRm69)9WB_'
    'G7IyN<I3ab#g)*4&DLhR;&9k<X^((3bW1R-xLigsp2=F%kgU!wGa{x5i=Xl}&9WGVC0azZ0D&s|nuauQUZb!@3V61J>pRxVOPa+i'
    'HLY`I#Qq%;#Z9a8>XK%0woL27o1UMg(;=r+h}d>%p2T+DFy5|?9{2p(u7CFJI!EWEcHJ@7u8~}%^4E6#b8pw=au<YlJuud;8Et9*'
    'wO#-G+m$@bq;}mg)~<za!riy4+v3la)h8TMrqF-1UsBu5ZQ+mTp5vM((vxc}4VDewx}|JOFfdE+Lc_8-b4jzT%3|l&G<5l~O+)^F'
    'rK~#~F4D=Xe-n6JW11ya=o)@6QZQF{%JZ6LY1cWg0o3S5VQ$mVzD()XHpAI!x$|IMV2!qQ*cAIUQ4TJxmkUp6C_{O4YvCzmFWo4O'
    '%7*PbGP&*>_P~yY1sB|%H|7`a*6wh0JM7}(hj+ePvkVJomSzZaMqcQqX||{BfhBOJ#mZe0dAc%6w{+Fz?u}gT9pmMu>!IehL#Hid'
    'YnWjTU7K)KW={h;9~YHiQB<_O<Zz&}G!(pe9T?H9%U+wY4vT$7n@+`uW!o`UHoC%-?~JA;-%CGp-4ZeryFE4s`Iyl)SyiS6tQaX%'
    '2UatMnw2iy{IVTwhnINK3%opX$<B<{fTL*%h&!zjRdIY$k7u!G*F<^Iz2llFnZ>`%*`u?r;XgSOu6M{akIuL9|Eg|3bfeq~JH}ce'
    'lCR;N9*;{MkSeDTbF|eFD1NKiZsfeVB%&(b648vmI=3{5x_L`PA#)8~Jhe4ZTB;l<LzF0EuO(k@Ywi+taZf~d*e>GIx`Xaaza}bl'
    'H=NG$>OHrbD2;ofw8WjgOXSmXK7fhH3ENPtva>iE*%lUc?kQ$9T|9#veVb^#O@)aHvc^kgZi(C)gpd;XwlcRwK2Ce0bgj&F7?7Q^'
    'Zt<a2;Fimkmg%gTXbrwdi5&UZTXy<!B<j~EFe%Xz=-j%}iW^+NCn^*}-um;d?wV*0TOv=>;(emAH+!PsXae=N&G;0LM47HNU9YAs'
    '+LjdJk|-M>Q|&g<(3w5a5<H=)CrUJ~Q4T0kvQA){jN1~CQZj92E{XbnPekD|@0sRwFhx2Vy<?*AlzSrDhG`Nl@sMM1>n52`$%G~J'
    'rD+olaZi+&V9x%04|hqFJZy<jchf-d=R2=!K<n+^WC#>g_&lU)qP&R<6!jstd0G-p!=A`e5OFlyvr-=pR-7sijOjx<(+4r)*@JzP'
    '_e+&|UQIu`fD6=YH8A*^XgQL@$z(}{1BJp)xD(TM-4%z>dbk%?Hv=1tKP6h?W=FRrDiopmjjhX`H4$BRwQ;%6979UvB!O0mdR`ep'
    'uE!nY^@tg|y&e8_eembCJ{XN`wjCI2SgaWb|N9*P)?3WkkLyi!W0!mQu8!|t?vxPF>K*2I+b#?{-lI44I6`a}<P<6zM+q#q>&XNS'
    'l#@3USbMRTSJ*F6sR@o)^vy>?lUr<@-q`!xR_w^Fcen-$t)K5Nm7QSb*?0HZso0Sn3O>HZbNLfx$Bk~5vU6ZHJCQ<D**{%&iVJ-b'
    'vU6ZZb|Mt)T;Bi5vNKK;#r-}z2UfEai}_P#C*ma9-=9b@?8r`{NE@-e7xPPHCsDkr`;Byl9oZ?6Jl$)R^z-sRoP{>C84`uW!j+3{'
    '&Ci(jr9;96t)W0naJKmE68Ir+_9wl~g7Z(Y=Kv?mOh!%sOR7R~3CY+q=A3E?nC>=3j)r<6S5JG1sIuPBozj*H7Y5{)VBu_DE^Bg%'
    'pthu<y;q7Sf~&-{eYuoz?AAp&N}@+xmZofsUT5ab=*2mmOx5dR#4bK$VGDtQDxV%Ua<2Gx+S^ubn5pE+VFPWTOQa0Dy!NtjAq8z<'
    '*laJcWmea=EoKTiz%DgW&NbnAzM?5%*{WuH7&VxUgJFw!<0&pkTdPYn8w*>!7n^-qYT}Y=*|7FuU2&lvb99Ce+;Fw~mi4gJ1X@yo'
    'ZVsb~cL^S|Msw-b6Lm6yupRyWxYsG{jol?;A?Z;DYK1eGuP$zwDj64=+;7owe7{BPN!~0@Gfk?czSapI=iIVzIdd{7wx~A7!<wq#'
    'EJ#nV6q{@l)&}CrmB=P8Hxgkz-pFez3W7%?EmSAxHPv#-efC>mo0RCW9qXW+B`&*td0JCp3(+ow^Eo&1Z?Iaoa67I9(g4Z$bCjI2'
    'JQdWZl`8~i7Y)E$Xn!IH&6AZ2ZNfx1^fU8RwEIy|PHSJqRd}F%mP;zTbFCU6)5}8?OotX5dn&){FCW%uGZd;Z&`zvN)td9W{>sy8'
    '%@qnyL=x%Q9i9r-9=+@&g+iCAY5l~wR-+HrM@?3vkAefyJ9MUw+G-kNb8n_0U3K5}mugPv`WXb<uwr#iptquKo}2c|dr8Ckwg#qh'
    '>#>=4R+pQ}cOcB)6+65>m$($PDrj?K-@=?{>T~!98uPS&PH`qRxyiWDOM-Dzv6`ELi#^-MPWk`IZY~f~Ki}uJV)e-lx?kan{Y7*8'
    'A8)?-?f>|@x4-@$|MWL+|M9Q?`I}$;*EfLq`1QLVP_$kD>#zQKdjE%aR02m?{Nb<uwR`s-|MK-Ox~voGpLBU7)<5YEW~zVw(@#DA'
    'knxA_yWhXt*$V%g_|QyYzYrw=|Akn=ZCU(>zxvnj-hKNW{p63Ie$&05>6dW)^7kJ<{W$%@yAQvopX2fK-+uh~nSM!??IX=k-$34e'
    '`IpLHj-NJuYmQ$yzlG!Hjo;eJw(?ubfB$j(PebLie*cTgX2bp$)rQ@3`@0|BeVFKn#D7?l?3w+iX;?C_=k)KVZlu<ue0JY{r2mBV'
    'Ki_`%={;4xqn!Qt-Mi1-Tha&LI9LBBYUk_Ulv5Y#-;`GukH2?D%HI38??3+W?fa!Oxy*k!l2IN%v1H!xANFJ(mS4Yr_x-!Yh^3$G'
    '=_ksicc-5yqu%qMcDAr&<-`_GKP_zO^wYwY`A<9BT7=IZe|S6nC$&s4{D(bRfaTw^WS0MMBy-EJTN1zjalm2W-r%_Zaln-4@462i'
    '{deB}`vA+r_R|k*`Jy@gT*fQxe{RX+TERzhcl@~|_xqoF@^BPqZOIt<4@a_eRL+(x^B<06YhFKhpQg7T|C5T7%<;?KXbDa~Q7)6^'
    'KW$`b%{nLZ$1ew2IQ_JcMgG%HR+YqW-gkd^H@v5&Ncs5n|Nh~J>C<0-`ksC*OvT_#u>6=!RY%<i8kiYsvUeZ8ojy^1a#a>gPIkwy'
    'OiuPp)f{p{RZE+kSd&#bRG#tUA3yAhIA{I?)k7})7i#@t_%EaZ3h-Y@#sBwz|9|bCO@#'
)))
catalog_MODELS = _catalog_data["MODELS"]
# chara 090-093: human models left behind in the files (the game never shows them): listed once, in characters, with
# no animations and no textures (none exist for them on the disc)
catalog_LEFTOVER = {'chara_090_090', 'chara_091_091', 'chara_092_092', 'chara_093_093'}
catalog_MODELS = [r for r in catalog_MODELS if not (r['source'] in catalog_LEFTOVER and r['category'] != 'characters')]
# (the catalog data was written with "accesories": the folder and the names are spelled right as it is read)
for _r in catalog_MODELS:
    _r['category'] = _r['category'].replace('accesories', 'accessories')
    _r['name'] = _r['name'].replace('accesories', 'accessories')
catalog_DOG_BONE_MAP = _catalog_data["DOG_BONE_MAP"]
del _catalog_data


def yobj_parse_relocation_delta(stream, cursor):
    byte = stream[cursor]
    mode = byte & 192
    if mode == 192:
        raw = int.from_bytes(stream[cursor:cursor + 4], 'big')
        return ((raw & 1073741823) * 4, cursor + 4, True)
    if mode == 128:
        raw = int.from_bytes(stream[cursor:cursor + 2], 'big')
        return ((raw & 16383) * 4, cursor + 2, True)
    if mode == 64:
        return ((byte & 63) * 4, cursor + 1, True)
    return (0, cursor + 1, False)


def yobj_apply_pof0(data, payload_start, payload_size, pof_stream):
    patched = bytearray(data)
    pointer_offset = payload_start
    cursor = 0
    n = 0
    while cursor < len(pof_stream):
        delta, cursor, should_patch = yobj_parse_relocation_delta(pof_stream, cursor)
        pointer_offset += delta
        if not should_patch:
            continue
        if pointer_offset < payload_start or pointer_offset + 4 > payload_start + payload_size:
            continue
        old = struct.unpack_from('<I', patched, pointer_offset)[0]
        struct.pack_into('<I', patched, pointer_offset, old + payload_start & 4294967295)
        n += 1
    return (bytes(patched), n)


def yobj_load_relocated_chunk(dip_data, yobj_off):
    assert dip_data[yobj_off:yobj_off + 4] == b'YOBJ'
    yobj_size = struct.unpack_from('<I', dip_data, yobj_off + 4)[0]
    payload_start = yobj_off + 8
    pof_off = payload_start + yobj_size
    if dip_data[pof_off:pof_off + 4] not in (b'POF0', b'POFF'):
        return (bytes(dip_data), payload_start, 0, yobj_size)
    pof_size = struct.unpack_from('<I', dip_data, pof_off + 4)[0]
    pof_stream = dip_data[pof_off + 8:pof_off + 8 + pof_size]
    patched, n = yobj_apply_pof0(dip_data, payload_start, yobj_size, pof_stream)
    return (patched, payload_start, n, yobj_size)


def yobj_read_cstr(data, off, maxlen):
    return data[off:off + maxlen].split(b'\x00', 1)[0].decode('shift_jis', 'replace')


def yobj_parse_bones(patched, yobj_off):
    hdr = yobj_off + 24
    bone_count = struct.unpack_from('<I', patched, hdr + 4)[0]
    bone_offset = struct.unpack_from('<I', patched, hdr + 16)[0]
    bones = []
    for i in range(bone_count):
        off = bone_offset + i * 80
        name = yobj_read_cstr(patched, off, 16)
        t = struct.unpack_from('<3f', patched, off + 16)
        r = struct.unpack_from('<3f', patched, off + 32)
        parent = struct.unpack_from('<i', patched, off + 48)[0]
        length = struct.unpack_from('<f', patched, off + 52)[0]
        bones.append({'name': name, 't': t, 'r': r, 'parent': parent, 'length': length})
    return bones


def yobj_vif_command(value):
    return (value >> 24 & 127, value >> 16 & 255, value & 65535)


def yobj_normalize_pairs(bone_indices, values):
    combined = {}
    for bi, v in zip(bone_indices, values):
        if bi is None or v <= 0:
            continue
        combined[bi] = combined.get(bi, 0.0) + float(v)
    total = sum(combined.values())
    if total <= 1e-08:
        fallback = next((bi for bi in bone_indices if bi is not None), 0)
        return [(fallback, 1.0)]
    return [(bi, w / total) for bi, w in combined.items()]


def yobj_vu_unpacks(data, start, size):
    """(VU address, count, data offset) of each UNPACK V4-32 in a VIF stream, as the game sends it (the port's
    Native.Unpacks): None when something else shows up."""
    out, p, end = [], start, min(len(data), start + size)
    while p + 4 <= end:
        v = struct.unpack_from('<I', data, p)[0]
        p += 4
        cmd, num = v >> 24 & 127, v >> 16 & 255 or 256
        if cmd >= 0x60:
            if cmd & 0x1F != 0x0C:
                return None
            out.append((v & 0x3FF, num, p))
            p += num * 16
        elif cmd == 0x20:
            p += 4
        elif cmd in (0x30, 0x31):
            p += 16
        elif cmd in (0x50, 0x51):
            return None
    return out


def yobj_parse_skin_groups_and_weights(patched, yobj_off, mesh_index, vertex_count, vertex_buffer_offset_unreloc, bone_count):
    """Skin of one part, as the game draws it (the port's Native.CharacterNative/BuildMesh): the groups cover the
    vertices in order (n each); a group's 1..4 bones are the same for all its vertices, bone 0 being the object's own
    root (no model's skin uses it) and k the YOBJ bone k-1; the weights of a vertex with more than one bone are the
    4 floats the part's extra VIF stream unpacks at VU address 0x280 + vertex (one bone: weight 1)."""
    hdr = yobj_off + 24
    mesh_offset = struct.unpack_from('<I', patched, hdr + 12)[0]
    off = mesh_offset + mesh_index * 64
    skin_group_count, _, skin_group_offset, face_data_offset = struct.unpack_from('<4I', patched, off)
    vertex_buffer_offset, weight_buffer_offset, _pos_qwc, ext_qwc = struct.unpack_from('<4I', patched, off + 24)
    skin_groups = []
    start = 0
    if 0 < skin_group_count <= 4096:
        for gi in range(skin_group_count):
            goff = skin_group_offset + gi * 32
            v_count, influence, pos_off, norm_off = struct.unpack_from('<4I', patched, goff)
            raw_bone_ids = list(struct.unpack_from('<4I', patched, goff + 16))
            if influence in (1, 2, 3, 4):
                bone_idx = [bid - 1 if 1 <= bid <= bone_count else None for bid in raw_bone_ids[:influence]]
                skin_groups.append({'vstart': start, 'vcount': v_count, 'influence': influence, 'norm_off': norm_off, 'bone_idx': bone_idx})
            start += v_count
    normals = [(0.0, 0.0, 1.0, 0.0)] * vertex_count
    for g in skin_groups:
        for li in range(g['vcount']):
            vi = g['vstart'] + li
            if 0 <= vi < vertex_count:
                normals[vi] = struct.unpack_from('<4f', patched, g['norm_off'] + li * 16)
    vu = {}
    if weight_buffer_offset and 0 < ext_qwc <= 4096:
        for addr, num, o in yobj_vu_unpacks(patched, weight_buffer_offset, ext_qwc * 16) or []:
            for i in range(num):
                a = (addr + i) & 1023
                if a >= 0x280:
                    vu[a - 0x280] = struct.unpack_from('<4f', patched, o + i * 16)
    weights = [None] * vertex_count
    for g in skin_groups:
        for li in range(g['vcount']):
            vi = g['vstart'] + li
            if not 0 <= vi < vertex_count:
                continue
            if g['influence'] == 1:
                weights[vi] = yobj_normalize_pairs(g['bone_idx'], [1.0])
            else:
                w = vu.get(vi)
                weights[vi] = yobj_normalize_pairs(g['bone_idx'], list(w[:g['influence']]) if w else [1.0] * g['influence'])
    for i in range(vertex_count):
        if not weights[i]:
            weights[i] = [(0, 1.0)]
    return (skin_groups, normals, weights)


def yobj_parse_mesh_and_strips(data, yobj_off):
    if data[yobj_off:yobj_off + 4] != b'YOBJ':
        return []
    yobj_size = struct.unpack_from('<I', data, yobj_off + 4)[0]
    chunk_end = min(yobj_off + 8 + yobj_size, len(data))
    subobject_count = struct.unpack_from('<I', data, yobj_off + 24)[0]
    table_offset = struct.unpack_from('<I', data, yobj_off + 36)[0] + yobj_off
    material_count = struct.unpack_from('<I', data, yobj_off + 32)[0]
    material_offset = struct.unpack_from('<I', data, yobj_off + 44)[0] + yobj_off
    materials = []
    if material_offset + material_count * 16 <= len(data):
        for i in range(material_count):
            off = material_offset + i * 16
            materials.append(yobj_read_cstr(data, off + 8, 8))
    headers = []
    for i in range(subobject_count):
        off = table_offset + 8 + i * 64
        headers.append({'material_count': struct.unpack_from('<I', data, off + 4)[0], 'data_offset': struct.unpack_from('<I', data, off + 8)[0] + yobj_off, 'strip_offset': struct.unpack_from('<I', data, off + 12)[0] + yobj_off, 'position_header_offset': struct.unpack_from('<I', data, off + 24)[0] + yobj_off, 'vertex_count': struct.unpack_from('<I', data, off + 40)[0]})
    subobjects = []
    for index, header in enumerate(headers):
        vertex_count = header['vertex_count']
        pos_cmd_off = header['position_header_offset'] + 36
        if vertex_count == 0 or pos_cmd_off + 4 + vertex_count * 16 > len(data):
            continue
        cmd, count, imm = yobj_vif_command(struct.unpack_from('<I', data, pos_cmd_off)[0])
        if cmd != 108 or count != vertex_count or imm != 0:
            continue
        positions = [struct.unpack_from('<4f', data, pos_cmd_off + 4 + i * 16) for i in range(vertex_count)]
        region_start = header['strip_offset']
        region_end = headers[index + 1]['data_offset'] if index + 1 < len(headers) else chunk_end
        if not 0 <= region_start < region_end <= len(data) or region_end - region_start > 4194304:
            continue
        strips = []
        for off in range(region_start, region_end - 3, 4):
            value = struct.unpack_from('<I', data, off)[0]
            cmd, count, imm = yobj_vif_command(value)
            if cmd != 108 or imm != 32768 or count < 7 or (count % 2 == 0):
                continue
            if off + 4 + count * 16 > len(data):
                continue
            hdr4 = struct.unpack_from('<4I', data, off + 4)
            strip_vcount = (count - 1) // 2
            if hdr4[0] & 32767 != strip_vcount or hdr4[1] & 4278255615 != 805322752 or hdr4[2] != 1042:
                continue
            vertices, ok = ([], True)
            for i in range(strip_vcount):
                uv_off = off + 4 + (1 + i * 2) * 16
                u, v, z, position_index = struct.unpack_from('<3fI', data, uv_off)
                if not (math.isfinite(u) and math.isfinite(v) and (abs(z - 1.0) < 1e-05) and (position_index < vertex_count)):
                    ok = False
                    break
                color = struct.unpack_from('<4f', data, off + 4 + (2 + i * 2) * 16)
                vertices.append({'position_index': position_index, 'u': u, 'v': v, 'color': color})
            if ok:
                strips.append({'command_offset': off, 'vertices': vertices})
        material_groups, strip_cursor = ([], 0)
        for slot in range(header['material_count']):
            doff = region_start + slot * 208
            if doff + 208 > len(data):
                break
            # the slot: +8 its passes, 0x30 each (+0x20 kind, +0x24 flags, +0x28 material), +0xc8 how many, +0xcc strips.
            # Two passes draw the same strips twice, each with its own material (a map's water: a mask, then a picture)
            material_index = struct.unpack_from('<I', data, doff + 48)[0]
            passes = struct.unpack_from('<H', data, doff + 200)[0]
            second = struct.unpack_from('<I', data, doff + 96)[0] if passes >= 2 else None
            strip_count = struct.unpack_from('<I', data, doff + 204)[0]
            name = materials[material_index] if material_index < len(materials) else ''
            for strip in strips[strip_cursor:strip_cursor + strip_count]:
                strip['material_index'] = material_index
                strip['material_name'] = name
                strip['second_material'] = second
            material_groups.append({'material_index': material_index, 'material_name': name, 'strip_count': strip_count})
            strip_cursor += strip_count
        if strip_cursor != len(strips):
            continue
        subobjects.append({'index': index, 'vertex_count': vertex_count, 'positions': positions, 'strips': strips, 'material_groups': material_groups})
    return (subobjects, materials)


def yobj_triangles_for_strip(strip):
    verts = strip['vertices']
    tris = []
    for i in range(2, len(verts)):
        tri = (i - 2, i - 1, i) if i % 2 == 0 else (i - 1, i - 2, i)
        idxs = {verts[tri[0]]['position_index'], verts[tri[1]]['position_index'], verts[tri[2]]['position_index']}
        if len(idxs) == 3:
            tris.append(tri)
    return tris


def yobj_parse_yobj_full(dip_data, yobj_off):
    patched, payload_start, n_reloc, yobj_size = yobj_load_relocated_chunk(dip_data, yobj_off)
    bones = yobj_parse_bones(patched, yobj_off)
    subobjects, materials = yobj_parse_mesh_and_strips(dip_data, yobj_off)
    meshes = []
    for so in subobjects:
        skin_groups, normals, weights = yobj_parse_skin_groups_and_weights(patched, yobj_off, so['index'], so['vertex_count'], None, len(bones))
        meshes.append({**so, 'normals': normals, 'weights': weights, 'skin_groups': skin_groups})
    return {'bones': bones, 'meshes': meshes, 'materials': materials, 'n_relocations': n_reloc}


mt3_GS_BLOCK_32 = ((0, 1, 4, 5, 16, 17, 20, 21), (2, 3, 6, 7, 18, 19, 22, 23), (8, 9, 12, 13, 24, 25, 28, 29), (10, 11, 14, 15, 26, 27, 30, 31))


mt3_GS_COLUMN_32 = ((0, 1, 4, 5, 8, 9, 12, 13), (2, 3, 6, 7, 10, 11, 14, 15), (16, 17, 20, 21, 24, 25, 28, 29), (18, 19, 22, 23, 26, 27, 30, 31), (32, 33, 36, 37, 40, 41, 44, 45), (34, 35, 38, 39, 42, 43, 46, 47), (48, 49, 52, 53, 56, 57, 60, 61), (50, 51, 54, 55, 58, 59, 62, 63))


mt3_GS_BLOCK_8 = ((0, 1, 4, 5, 16, 17, 20, 21), (2, 3, 6, 7, 18, 19, 22, 23), (8, 9, 12, 13, 24, 25, 28, 29), (10, 11, 14, 15, 26, 27, 30, 31))


mt3_GS_BLOCK_4 = ((0, 2, 8, 10), (1, 3, 9, 11), (4, 6, 12, 14), (5, 7, 13, 15), (16, 18, 24, 26), (17, 19, 25, 27), (20, 22, 28, 30), (21, 23, 29, 31))


mt3_GS_COLUMN_8 = ((0, 4, 16, 20, 32, 36, 48, 52, 2, 6, 18, 22, 34, 38, 50, 54), (8, 12, 24, 28, 40, 44, 56, 60, 10, 14, 26, 30, 42, 46, 58, 62), (33, 37, 49, 53, 1, 5, 17, 21, 35, 39, 51, 55, 3, 7, 19, 23), (41, 45, 57, 61, 9, 13, 25, 29, 43, 47, 59, 63, 11, 15, 27, 31), (96, 100, 112, 116, 64, 68, 80, 84, 98, 102, 114, 118, 66, 70, 82, 86), (104, 108, 120, 124, 72, 76, 88, 92, 106, 110, 122, 126, 74, 78, 90, 94), (65, 69, 81, 85, 97, 101, 113, 117, 67, 71, 83, 87, 99, 103, 115, 119), (73, 77, 89, 93, 105, 109, 121, 125, 75, 79, 91, 95, 107, 111, 123, 127), (128, 132, 144, 148, 160, 164, 176, 180, 130, 134, 146, 150, 162, 166, 178, 182), (136, 140, 152, 156, 168, 172, 184, 188, 138, 142, 154, 158, 170, 174, 186, 190), (161, 165, 177, 181, 129, 133, 145, 149, 163, 167, 179, 183, 131, 135, 147, 151), (169, 173, 185, 189, 137, 141, 153, 157, 171, 175, 187, 191, 139, 143, 155, 159), (224, 228, 240, 244, 192, 196, 208, 212, 226, 230, 242, 246, 194, 198, 210, 214), (232, 236, 248, 252, 200, 204, 216, 220, 234, 238, 250, 254, 202, 206, 218, 222), (193, 197, 209, 213, 225, 229, 241, 245, 195, 199, 211, 215, 227, 231, 243, 247), (201, 205, 217, 221, 233, 237, 249, 253, 203, 207, 219, 223, 235, 239, 251, 255))


mt3_GS_COLUMN_4 = tuple((tuple((((r[x & 7] & ~1) << 1 | r[x & 7] & 1) + x // 8 * 2 for x in range(32))) for r in mt3_GS_COLUMN_8))


mt3_REORDER16 = (0, 1, 4, 5, 8, 9, 12, 13, 2, 3, 6, 7, 10, 11, 14, 15)


mt3_REORDER256 = tuple((i & 129 | (i & 6) << 1 | (i & 8) >> 2 | (i & 16) << 2 | (i & 96) >> 1 for i in range(256)))


def mt3_ler_mtp3(d):
    if len(d) < 32 or d[:4] != b'MTP3':
        return None
    fim_tabela = struct.unpack_from('<I', d, 4)[0]
    blob_tam = struct.unpack_from('<I', d, 8)[0]
    n = struct.unpack_from('<I', d, 12)[0] >> 16
    blob_off = struct.unpack_from('<I', d, 16)[0] + 16
    if not 1 <= n <= 512 or blob_off >= len(d):
        return None
    regs = []
    for i in range(n):
        o = 32 + i * 68
        if o + 68 > min(fim_tabela, len(d)):
            break
        base, tbw, fmt, cbp = struct.unpack_from('<4I', d, o)
        h, w = struct.unpack_from('<2H', d, o + 28)
        if not (1 <= w <= 2048 and 1 <= h <= 2048):
            continue
        nome = d[o + 52:o + 68].split(b'\x00', 1)[0].decode('shift_jis', 'replace')
        regs.append(dict(i=i, base=base, tbw=tbw, psm=fmt & 255, cbp=cbp, w=w, h=h, nome=nome))
    forma = struct.unpack_from('<I', d, 20)[0]
    partes = max(1, forma & 65535)
    tam_parte = (forma >> 16) * 32 * 64 * 4
    return dict(blob_off=blob_off, blob_tam=min(blob_tam, len(d) - blob_off), regs=regs, partes=partes, tam_parte=tam_parte)


def mt3_subir_vram(d, blob_off, blob_tam, partes=1, tam_parte=None):
    if tam_parte is None or partes <= 1:
        pedacos = [d[blob_off:blob_off + blob_tam]]
    else:
        pedacos = []
        o = blob_off
        for _ in range(partes):
            pedacos.append(d[o:o + tam_parte])
            o += tam_parte + 48
    src = np.frombuffer(b''.join(pedacos), dtype=np.uint8)
    linha = 64 * 4
    altura = len(src) // linha
    src = src[:altura * linha].reshape(altura, 64, 4)
    vram = np.zeros(4 * 1024 * 1024, dtype=np.uint8)
    y, x = np.meshgrid(np.arange(altura), np.arange(64), indexing='ij')
    b = np.array(mt3_GS_BLOCK_32)[(y & 31) // 8, (x & 63) // 8]
    c = np.array(mt3_GS_COLUMN_32)[y & 7, x & 7]
    end = (y // 32 * 2048 + b * 64 + c) * 4
    ok = end.ravel() + 3 < len(vram)
    end = end.ravel()[ok]
    for k in range(4):
        vram[end + k] = src[:, :, k].ravel()[ok]
    return vram


def mt3_pag8(x, y):
    return x // 128 * 8192 + mt3_GS_BLOCK_8[y // 16][(x & 127) // 16] * 256 + mt3_GS_COLUMN_8[y & 15][x & 15]


def mt3_pag4(x, y):
    return x // 128 * 16384 + mt3_GS_BLOCK_4[y // 16][(x & 127) // 32] * 512 + mt3_GS_COLUMN_4[y & 15][x & 31]


def mt3_indices(vram, r):
    w, h, ppr = (r['w'], r['h'], max(1, r['tbw'] >> 1))
    quatro = r['psm'] == 20
    pag = mt3_pag4 if quatro else mt3_pag8
    base = r['base'] * (512 if quatro else 256)
    alto = 128 if quatro else 64
    passo = ppr * (16384 if quatro else 8192)
    out = np.zeros((h, w), dtype=np.uint8)
    xs = np.arange(w)
    cache = {}
    for y in range(h):
        ref = 0 if y & 7 in (0, 1, 6, 7) else 2
        if ref not in cache:
            cache[ref] = np.array([pag(int(x), ref) for x in xs]) - pag(0, ref)
        end = base + y // alto * passo + pag(0, y % alto) + cache[ref]
        if quatro:
            v = vram[end >> 1]
            out[y] = v >> ((end & 1) * 4).astype(np.uint8) & 15
        else:
            out[y] = vram[end]
    return out


def mt3_paleta(vram, r):
    n = 16 if r['psm'] == 20 else 256
    reord = mt3_REORDER16 if n == 16 else mt3_REORDER256
    off = r['cbp'] * 256
    p = np.zeros((n, 4), dtype=np.uint8)
    for i in range(n):
        s = off + reord[i] * 4
        if s + 4 <= len(vram):
            p[i] = vram[s:s + 4]
    p[:, 3] = np.minimum(p[:, 3].astype(np.int32) * 255 // 128, 255)
    return p


def mt3_decodificar(d):
    pk = mt3_ler_mtp3(d)
    if pk is None:
        return []
    vram = mt3_subir_vram(d, pk['blob_off'], pk['blob_tam'], pk['partes'], pk['tam_parte'])
    saida = []
    for r in pk['regs']:
        if r['psm'] not in (19, 20):
            continue
        saida.append((r, mt3_paleta(vram, r)[mt3_indices(vram, r)]))
    return saida


def flat_entradas(d):
    return [(n, e, d[o:o + t]) for n, e, o, t in pac_entries(d)]


def flat_decodificar(name, ext, d):
    return decode_flat(ext, d)


def alpha_added(img, mask=None):
    """A picture the game ADDS to the screen (a map's _a, _h and _y layers: water, the snow's sparkle, lights), as the
    nearest glTF has: its brightness becomes its alpha and its color rises by as much, so color x alpha - what the
    game adds - stays the same and black adds nothing. mask: the picture the game draws first with the same strips,
    keeping only its alpha, which then scales what is added (the water: water_02 masks water_01)."""
    im = Image.fromarray(np.asarray(img))
    if mask is not None:
        mk = Image.fromarray(np.asarray(mask))
        size = (max(im.width, mk.width), max(im.height, mk.height))
        im, mk = im.resize(size, Image.BILINEAR), mk.resize(size, Image.BILINEAR)
    a = np.asarray(im).astype(np.float32)
    alpha = np.asarray(mk).astype(np.float32)[..., 3] if mask is not None else a[..., 3]
    top = a[..., :3].max(axis=2)
    out = np.empty(a.shape, np.uint8)
    out[..., :3] = np.where(top[..., None] > 0, a[..., :3] * 255 / np.maximum(top, 1)[..., None], 255).round()
    out[..., 3] = (alpha * top / 255).round()
    return out


def alpha_alpha_sem_transparencia(im):
    if im.mode != 'RGBA':
        return False
    return im.getchannel('A').getextrema()[1] < 250 and (not alpha_recorte_de_nivel_baixo(im)) and (not alpha_so_alfa(im))


def alpha_so_alfa(im):
    if im.mode != 'RGBA':
        return False
    import numpy as np
    a = np.asarray(im)
    vis = a[..., 3] > 0
    if not vis.any() or a[..., 3].min() == a[..., 3].max():
        return False
    rgb = a[..., :3][vis]
    return bool((rgb == rgb[0]).all())


def alpha_recorte_de_nivel_baixo(im):
    if im.mode != 'RGBA':
        return False
    a = im.getchannel('A')
    mx = a.getextrema()[1]
    if mx >= 250 or mx < 16:
        return False
    h = a.histogram()
    tot = sum(h) or 1
    zero = sum(h[:8]) / tot
    cheio = sum(h[int(mx * 0.9):mx + 1]) / tot
    return zero >= 0.01 and zero + cheio >= 0.9


def alpha_alfa_normalizado(im):
    if not alpha_recorte_de_nivel_baixo(im):
        return im
    r, g, b, a = im.split()
    mx = a.getextrema()[1]
    a = a.point(lambda v: min(255, v * 255 // mx))
    return Image.merge('RGBA', (r, g, b, a))


def alpha_alpha_mode(im):
    if im.mode != 'RGBA':
        return ('OPAQUE', None)
    a = im.getchannel('A')
    lo, hi = a.getextrema()
    if alpha_so_alfa(im):
        return ('BLEND', None)
    if lo >= 250 or hi < 250:
        return ('OPAQUE', None)
    hist = a.histogram()
    total = sum(hist) or 1
    if sum(hist[:16]) / total >= 0.01:
        return ('MASK', 0.5)
    return ('BLEND', None)


def mpc_parse_chunk(data, off):
    tag = data[off:off + 4]
    size = struct.unpack_from('<I', data, off + 4)[0]
    return (tag, size, off + 8, off + 8 + size)


def mpc_read_physical_resources(data):
    resources = []
    off = 0
    while True:
        i = data.find(b'YANM', off)
        if i == -1:
            break
        try:
            tag1, size1, p1s, p1e = mpc_parse_chunk(data, i)
            assert tag1 == b'YANM'
            tag2, size2, p2s, p2e = mpc_parse_chunk(data, p1e)
            assert tag2 == b'POF0'
            tag3, size3, p3s, p3e = mpc_parse_chunk(data, p2e)
            assert tag3 == b'YATR'
            tag4, size4, p4s, p4e = mpc_parse_chunk(data, p3e)
            assert tag4 == b'POF0'
        except (AssertionError, struct.error):
            off = i + 1
            continue
        resources.append({'yanm_off': i, 'yanm_payload': (p1s, p1e), 'yanm_pof0': (p2s, p2e), 'yatr_payload': (p3s, p3e), 'yatr_pof0': (p4s, p4e)})
        off = p4e
    return resources


def bone_bone_hash(name: str) -> int:
    h = 0
    for c in name.encode('ascii', 'ignore'):
        h = (h << 7 | h >> 25) & 4294967295
        h ^= c
    return h


def bone_entry_hashes(payload: bytes):
    out, o = ([], 8)
    while o + 8 <= len(payload):
        flags, size = struct.unpack_from('<HH', payload, o)
        if size < 16 or size > 256 or o + size > len(payload):
            break
        out.append((o, flags, size, struct.unpack_from('<I', payload, o + 4)[0]))
        o += size
    return out


def bone_entry_to_bonename(payload: bytes, rev=None):
    rev = {} if rev is None else rev
    return {i: rev[h] for i, (_, _, _, h) in enumerate(bone_entry_hashes(payload)) if h in rev}


def anim_clip_duration(data, r):
    p3s, p3e = r['yatr_payload']
    n = struct.unpack_from('<I', data, p3s + 4)[0]
    times = [struct.unpack_from('<I', data, p3s + 16 + k * 16)[0] >> 16 for k in range(n)]
    return max(times) if times else 0


anim_BITS = (128, 64, 32, 16, 8, 4, 2, 1)


def anim_slots_por_flag(F):
    out, o = ({}, 8)
    for bit in anim_BITS:
        if F & bit:
            out[bit] = o
            o += 24 if bit == 128 else 8
    return out


def anim_read_translation(pl, off, slot):
    ptr, cnt = struct.unpack_from('<II', pl, off + slot)
    passo, bx, by, bz = struct.unpack_from('<4f', pl, off + slot + 8)
    if passo < 1e-07 or not 0 < ptr < len(pl) or cnt < 1:
        return [((bx, by, bz), 0)]
    out, t, ax, ay, az = ([], 0, 0.0, 0.0, 0.0)
    for k in range(cnt):
        o = ptr + k * 4
        if o + 4 > len(pl):
            break
        dx, dy, dz = struct.unpack_from('<3b', pl, o)
        t += pl[o + 3]
        ax, ay, az = (ax + dx, ay + dy, az + dz)
        out.append(((bx + passo * ax, by + passo * ay, bz + passo * az), t))
    return out


def anim_read_scale(pl, ptr, cnt):
    out = []
    for k in range(cnt):
        o = ptr + k * 8
        if o + 8 > len(pl):
            break
        v = struct.unpack_from('<3h', pl, o)
        out.append((v, struct.unpack_from('<H', pl, o + 6)[0]))
    return out


def anim_quat_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx, aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz)


def anim_read_channel(pl, ptr, cnt, kf_size):
    out = []
    t = 0
    for k in range(cnt):
        o = ptr + k * kf_size
        if o + kf_size > len(pl):
            break
        if kf_size == 4:
            v = struct.unpack_from('<3b', pl, o)
            dt = pl[o + 3]
        else:
            v = struct.unpack_from('<3h', pl, o)
            dt = struct.unpack_from('<H', pl, o + 6)[0]
        t += dt
        out.append((v, t))
    return out


def anim_sample(curve, t, scale, wrap=0):
    if not curve:
        return (0.0, 0.0, 0.0)
    if t <= curve[0][1]:
        return tuple((x * scale for x in curve[0][0]))
    for i in range(len(curve) - 1):
        (v0, t0), (v1, t1) = (curve[i], curve[i + 1])
        if t0 <= t <= t1:
            f = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            out = []
            for a, b in zip(v0, v1):
                d = b - a
                if wrap:
                    d = (d + wrap // 2) % wrap - wrap // 2
                out.append((a + d * f) * scale)
            return tuple(out)
    return tuple((x * scale for x in curve[-1][0]))


def anim_quat_slerp(qa, qb, f):
    d = sum((a * b for a, b in zip(qa, qb)))
    if d < 0:
        qb = tuple((-b for b in qb))
        d = -d
    if d > 0.9995:
        out = [a + (b - a) * f for a, b in zip(qa, qb)]
    else:
        th = math.acos(max(-1.0, min(1.0, d)))
        s0 = math.sin((1 - f) * th) / math.sin(th)
        s1 = math.sin(f * th) / math.sin(th)
        out = [a * s0 + b * s1 for a, b in zip(qa, qb)]
    n = math.sqrt(sum((x * x for x in out))) or 1.0
    return tuple((x / n for x in out))


anim_RAD_ROT1 = math.pi / 128.0


anim_RAD_ROT2 = math.pi / 4608.0


def anim_sample_rot(curve, t, rad=anim_RAD_ROT1):
    if not curve:
        return (0.0, 0.0, 0.0, 1.0)
    k = rad
    if t <= curve[0][1]:
        return anim_euler_to_quat(*[x * k for x in curve[0][0]])
    for i in range(len(curve) - 1):
        (v0, t0), (v1, t1) = (curve[i], curve[i + 1])
        if t0 <= t <= t1:
            f = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            qa = anim_euler_to_quat(*[x * k for x in v0])
            qb = anim_euler_to_quat(*[x * k for x in v1])
            return anim_quat_slerp(qa, qb, f)
    return anim_euler_to_quat(*[x * k for x in curve[-1][0]])


def anim_euler_to_quat(rx, ry, rz):
    cx, sx = (math.cos(rx / 2), math.sin(rx / 2))
    cy, sy = (math.cos(ry / 2), math.sin(ry / 2))
    cz, sz = (math.cos(rz / 2), math.sin(rz / 2))
    w = cx * cy * cz + sx * sy * sz
    x = sx * cy * cz - cx * sy * sz
    y = cx * sy * cz + sx * cy * sz
    z = cx * cy * sz - sx * sy * cz
    return (x, y, z, w)


def anim_duracao_pelos_canais(pl):
    fim, o = (0, 8)
    while o + 8 <= len(pl):
        flags, size = struct.unpack_from('<HH', pl, o)
        if size < 16 or size > 256 or o + size > len(pl):
            break
        sl = anim_slots_por_flag(flags >> 8)
        for bit, pos in sl.items():
            if pos + 8 > size:
                continue
            ptr, cnt = struct.unpack_from('<II', pl, o + pos)
            if not 0 < ptr < len(pl) or not 0 < cnt < 100000:
                continue
            if bit == 2:
                u = ptr + (cnt - 1) * 8 + 6
                if u + 2 <= len(pl):
                    fim = max(fim, struct.unpack_from('<H', pl, u)[0])
            elif bit in (128, 64, 16):
                t = sum((pl[ptr + k * 4 + 3] for k in range(cnt) if ptr + k * 4 + 4 <= len(pl)))
                fim = max(fim, t)
        o += size
    return fim


def anim_decode(pl, dur, skeleton_path, bone_map_path, out_path, fps, res_index):
    skel = skeleton_path if isinstance(skeleton_path, dict) else json.loads(Path(skeleton_path).read_text(encoding='utf-8'))
    bones = skel['bones']
    N = len(bones)
    if bone_map_path == 'hash':
        rev = {bone_bone_hash(b['name']): b['name'] for b in bones}
        raw_map = {str(k): v for k, v in bone_entry_to_bonename(pl, rev).items()}
    else:
        raw_map = bone_map_path if isinstance(bone_map_path, dict) else json.loads(Path(bone_map_path).read_text(encoding='utf-8'))
    first_key = next(iter(raw_map), '0')
    if first_key in raw_map and first_key.isdigit() and isinstance(raw_map[first_key], int):
        bmap = {int(k): v for k, v in raw_map.items()}
    else:
        offs, o = ([], 8)
        while o + 4 <= len(pl):
            _, sz = struct.unpack_from('<HH', pl, o)
            if sz < 16 or sz > 256 or o + sz > len(pl):
                break
            offs.append(o)
            o += sz
        by_name = {b['name']: b['index'] for b in bones}
        bmap = {}
        for ent_idx, bone_name in raw_map.items():
            i = int(ent_idx)
            if i < len(offs) and bone_name in by_name:
                bmap[by_name[bone_name]] = offs[i]
    rot, rot2, trn, scl = ({}, {}, {}, {})
    for bone, off in bmap.items():
        if off + 8 > len(pl):
            continue
        flags, size = struct.unpack_from('<HH', pl, off)
        sl = anim_slots_por_flag(flags >> 8)

        def canal(bit):
            if bit not in sl or sl[bit] + 8 > size:
                return None
            ptr, cnt = struct.unpack_from('<II', pl, off + sl[bit])
            return (ptr, cnt) if 0 < ptr < len(pl) and cnt >= 1 else None
        if 128 in sl:
            trn[bone] = anim_read_translation(pl, off, sl[128])
        c = canal(64)
        if c:
            rot[bone] = anim_read_channel(pl, c[0], c[1], 4)
        c = canal(16)
        if c:
            rot2[bone] = anim_read_channel(pl, c[0], c[1], 4)
        c = canal(2)
        if c:
            scl[bone] = anim_read_scale(pl, c[0], c[1])
    n_frames = max(2, int(dur))
    samples = []
    for f in range(n_frames):
        t = f * dur / (n_frames - 1) if n_frames > 1 else 0
        rec = bytearray(N * 64)
        for i, b in enumerate(bones):
            if i in rot:
                q = anim_sample_rot(rot[i], t)
            else:
                q = anim_euler_to_quat(*b['local_rotation_euler_xyz_radians'])
            if i in rot2:
                q = anim_quat_mul(q, anim_sample_rot(rot2[i], t, anim_RAD_ROT2))
                n = math.sqrt(sum((x * x for x in q))) or 1.0
                q = tuple((x / n for x in q))
            struct.pack_into('<4f', rec, i * 64, *q)
            tr = b['local_translation']
            if i in trn:
                d = anim_sample(trn[i], t, 1.0)
                tr = (tr[0] + d[0], tr[1] + d[1], tr[2] + d[2])
            struct.pack_into('<3f', rec, i * 64 + 16, *tr)
            s = anim_sample(scl[i], t, 1 / 256.0) if i in scl else (1.0, 1.0, 1.0)
            struct.pack_into('<3f', rec, i * 64 + 32, *s)
        samples.append((f / fps, bytes(rec)))
    if out_path is None:
        return samples
    with open(out_path, 'wb') as fh:
        fh.write(struct.pack('<I', len(samples)))
        for ts, raw in samples:
            fh.write(struct.pack('<f', ts))
            fh.write(raw)
    print(f'DECODE_OK recurso={res_index} duracao={dur} frames={n_frames} ossos_com_rotacao={len(rot)} rot2={len(rot2)} translacao={len(trn)} escala={len(scl)} -> {out_path}')


def ydp_entradas_pac(d):
    n = struct.unpack_from('<I', d, 0)[0]
    out = []
    for i in range(n):
        p = 16 + i * 32
        if p + 32 > len(d):
            break
        nome = d[p:p + 16].split(b'\x00')[0].decode('ascii', 'replace')
        ext = d[p + 16:p + 20].split(b'\x00')[0].decode('ascii', 'replace')
        sz, off = struct.unpack_from('<2I', d, p + 20)
        out.append((nome, ext, sz, off))
    return out


def ydp_tabela_ist(d, entradas):
    mapa = {}
    for nome, ext, sz, off in entradas:
        if ext != 'ist':
            continue
        b = d[off:off + sz]
        o = 0
        while o + 36 <= len(b):
            tam = struct.unpack_from('<I', b, o)[0]
            if not 64 <= tam <= 512 or o + tam > len(b):
                break
            t = b[o + 4:o + 20].split(bytes([0]))[0]
            m = b[o + 20:o + 36].split(bytes([0]))[0]
            if t and m:
                mapa[t.decode('ascii', 'replace')] = m.decode('ascii', 'replace')
            o += tam
    return mapa


def ydp_relocar(bloco):
    tam = struct.unpack_from('<I', bloco, 28)[0]
    pof = 24 + 8 + tam
    if bloco[pof:pof + 4] != b'POF0':
        return (bytes(bloco), 32)
    n = struct.unpack_from('<I', bloco, pof + 4)[0]
    rel, _ = yobj_apply_pof0(bytes(bloco), 32, tam, bytes(bloco[pof + 8:pof + 8 + n]))
    return (rel, 32)


ydp_IST_GLOBAL = {}


def ydp_ler(caminho_pac):
    d = caminho_pac if isinstance(caminho_pac, bytes) else Path(caminho_pac).read_bytes()
    entradas = ydp_entradas_pac(d)
    alvo = next((e for e in entradas if e[1] == 'ydp'), None)
    if not alvo:
        return None
    ist = ydp_tabela_ist(d, entradas)
    nomes_pac = {e[0] for e in entradas}
    _, _, sz, off = alvo
    bloco = bytearray(d[off:off + sz])
    tam_payload = struct.unpack_from('<I', bloco, 28)[0]
    rel, ini = ydp_relocar(bloco)
    h = struct.unpack_from('<12I', rel, ini)
    n_inst, n_tipos = (h[1], h[2])
    if not (0 < n_inst <= 100000 and 0 < n_tipos <= 512):
        return None
    tipos, feitas = ([], 0)
    passo = 72
    for i in range(n_tipos):
        o = h[4] + i * passo
        nome = rel[o:o + 20].split(bytes([0]))[0].decode('ascii', 'replace')
        qtd = struct.unpack_from('<I', rel, o + 20)[0]
        caixa = struct.unpack_from('<6f', rel, o + 24)
        tipos.append({'nome': nome, 'qtd': qtd, 'caixa': caixa, 'primeira': feitas})
        feitas += qtd
    fim = ini + tam_payload
    ptrs = sorted({x for x in h[4:9] if 0 < x < fim})
    limites = ptrs + [fim]
    secoes = [(ptrs[i], limites[i + 1] - ptrs[i]) for i in range(len(ptrs))]
    vec3s = [a for k, (a, t) in enumerate(secoes) if t == n_inst * 12 or (k == len(secoes) - 1 and t >= n_inst * 12)]
    if not vec3s:
        return None
    versao = h[0]
    pos_off = vec3s[0]
    rot_off = vec3s[1] if versao == 1 and len(vec3s) > 1 else None
    esc_off = vec3s[2] if versao == 1 and len(vec3s) > 2 else None
    cor_off = pos_off + 12 * n_inst if versao in (2, 3) and pos_off + 24 * n_inst <= fim else None

    def vec3(base, i):
        return struct.unpack_from('<3f', rel, base + i * 12)
    inst = []
    for i in range(n_inst):
        t = next((k for k in range(n_tipos - 1, -1, -1) if tipos[k]['primeira'] <= i), 0)
        nome_t = tipos[t]['nome']
        modelo = ist.get(nome_t) or (nome_t if nome_t in nomes_pac else '') or (ydp_IST_GLOBAL.get(nome_t, '') if nome_t not in ist else '')
        inst.append({'i': i, 'tipo': nome_t, 'modelo': modelo, 'pos': vec3(pos_off, i), 'rot': vec3(rot_off, i) if rot_off else (0.0, 0.0, 0.0), 'escala': vec3(esc_off, i) if esc_off else (1.0, 1.0, 1.0), 'cor': vec3(cor_off, i) if cor_off else None})
    return {'versao': versao, 'n_inst': n_inst, 'tipos': tipos, 'instancias': inst, 'n_vec3': len(vec3s), 'soma_confere': feitas == n_inst}


def banks_nomes_mt3(d):
    pk = mt3_ler_mtp3(d)
    return [r['nome'] for r in pk['regs']] if pk else []


def banks_nomes_tex(d):
    try:
        return [n for n, ext, _ in flat_entradas(d)]
    except Exception:
        return []


class banks_Bancos:

    def __init__(self, ctx):
        self.dip = ctx.dip()
        self.arqs = sorted(((off, tam, 'root/' + cam) for cam, (off, tam) in ctx.vfs_files().items()))
        self.ini = [a[0] for a in self.arqs]
        self.bancos = []
        self.por_nome = defaultdict(set)
        for off, tam, cam in self.arqs:
            if cam.endswith('.mt3') or cam.endswith('.tex'):
                self._add(cam, -1, cam[-3:], off, tam)
            elif cam.endswith('.pac'):
                for k, (nome, ext, o, t) in enumerate(pac_entries(self.dip[off:off + tam])):
                    if ext in ('mt3', 'tex'):
                        self._add(cam, k, ext, off + o, t)
                    elif ext in ('txc', 'mt4'):
                        self._add(cam, k, ext, off + o, t, [nome])

    def _add(self, cam, k, tipo, off, tam, nomes=None):
        d = self.dip[off:off + tam]
        if nomes is None:
            nomes = banks_nomes_mt3(d) if tipo == 'mt3' else banks_nomes_tex(d)
        if not nomes:
            return
        i = len(self.bancos)
        self.bancos.append((cam, k, tipo, off, tam))
        for n in nomes:
            self.por_nome[n.lower()].add(i)

    def bytes_do_banco(self, i):
        _, _, _, off, tam = self.bancos[i]
        return self.dip[off:off + tam]

    def arquivo_de(self, offset):
        k = bisect.bisect_right(self.ini, offset) - 1
        if k < 0:
            return None
        off, tam, cam = self.arqs[k]
        return (off, tam, cam) if offset < off + tam else None

    def distancia(self, i, cam_modelo, k_ymp):
        cam, k, _, _, _ = self.bancos[i]
        if cam == cam_modelo:
            return (0, k - k_ymp if k >= k_ymp else 1000 + k_ymp - k)
        num_m = Path(cam_modelo).stem[:4]
        num_b = Path(cam).stem[:4]
        if num_m.isdigit() and num_m == num_b:
            return (1, 0)
        if Path(cam).parent == Path(cam_modelo).parent:
            return (2, 0)
        return (3, 0)

    def escolher(self, nomes, cam_modelo, k_ymp):
        cands = [self.por_nome.get(n.lower(), set()) for n in nomes]
        todos = set.intersection(*cands) if cands and all(cands) else set()
        out = {}
        for n, c in zip(nomes, cands):
            if not c:
                continue
            chave = lambda i: (self.distancia(i, cam_modelo, k_ymp), i not in todos, i)
            out[n] = min(c, key=chave)
        return out


def banks_nomes_da_malha(d):
    y = d.find(b'YOBJ')
    if y < 0:
        return {}
    n = struct.unpack_from('<I', d, y + 32)[0]
    mo = struct.unpack_from('<I', d, y + 44)[0] + y
    if not 0 < n < 256 or mo + n * 16 + 8 > len(d):
        return {}
    return {i: d[mo + i * 16 + 8:mo + i * 16 + 24].split(b'\x00')[0].decode('ascii', 'replace') for i in range(n)}


def banks_localizar(b, offset):
    a = b.arquivo_de(offset)
    if a is None:
        return None
    off, tam, cam = a
    if cam.endswith('.pac'):
        for k, (nome, ext, o, t) in enumerate(pac_entries(b.dip[off:off + tam])):
            if ext == 'ymp' and o <= offset - off < o + t:
                return (cam, k, b.dip[off + o:off + o + t])
        return None
    return (cam, -1, b.dip[off:off + tam])


def banks_imagens_do_banco(b, i):
    cam, k, tipo, off, tam = b.bancos[i]
    d = b.dip[off:off + tam]
    out = {}
    if tipo == 'mt3':
        for r, img in mt3_decodificar(d):
            out.setdefault(r['nome'].lower(), img)
    elif tipo == 'tex':
        for nome, ext, dd in flat_entradas(d):
            img = flat_decodificar(nome, ext, dd)
            if img is not None:
                out.setdefault(nome.lower(), img)
    else:
        img = flat_decodificar('x', tipo, d)
        if img is not None:
            for n, ids in b.por_nome.items():
                if i in ids:
                    out[n] = img
    return out


class map_Glb:

    def __init__(self):
        self.js = {'asset': {'version': '2.0', 'generator': 'Dog Island mapa_glb.py'}, 'scene': 0, 'scenes': [{'nodes': []}], 'nodes': [], 'meshes': [], 'materials': [], 'textures': [], 'images': [], 'samplers': [{}], 'accessors': [], 'bufferViews': [], 'buffers': [{'byteLength': 0}]}
        self.bin = bytearray()

    def _view(self, raw, alvo=None):
        while len(self.bin) % 4:
            self.bin.append(0)
        v = {'buffer': 0, 'byteOffset': len(self.bin), 'byteLength': len(raw)}
        if alvo:
            v['target'] = alvo
        self.bin.extend(raw)
        self.js['bufferViews'].append(v)
        return len(self.js['bufferViews']) - 1

    def acc(self, arr, tipo, alvo=None, minmax=False):
        arr = np.ascontiguousarray(arr)
        comp = {np.dtype(np.float32): 5126, np.dtype(np.uint32): 5125}[arr.dtype]
        a = {'bufferView': self._view(arr.tobytes(), alvo), 'componentType': comp, 'count': len(arr), 'type': tipo}
        if minmax:
            a['min'] = arr.min(0).tolist()
            a['max'] = arr.max(0).tolist()
        self.js['accessors'].append(a)
        return len(self.js['accessors']) - 1

    def material(self, nome, img, mode='auto', mask=None, fades=False):
        """mode: how the game puts the picture on the screen. 'auto' (models, a map's objects): by the picture's own
        alpha. 'solid' (a map's main layer): never blended, the alpha only cuts (the game's alpha test, 0x60 of 0x80).
        'blend' (the _t layer): blended by its alpha; fades = its vertices carry an alpha of their own. 'add' (the _a,
        _h and _y layers): added to the screen (alpha_added), mask = the first pass's picture."""
        m = {'name': nome, 'doubleSided': True, 'pbrMetallicRoughness': {'metallicFactor': 0.0, 'roughnessFactor': 1.0}}
        if img is not None:
            if mode == 'add':
                im = Image.fromarray(alpha_added(img, mask))
            else:
                im = Image.fromarray(img)
                if alpha_alpha_sem_transparencia(im):
                    im = im.convert('RGB')
                else:
                    im = alpha_alfa_normalizado(im)
            buf = io.BytesIO()
            im.save(buf, format='PNG')
            self.js['images'].append({'bufferView': self._view(buf.getvalue()), 'mimeType': 'image/png'})
            self.js['textures'].append({'source': len(self.js['images']) - 1, 'sampler': 0})
            m['pbrMetallicRoughness']['baseColorTexture'] = {'index': len(self.js['textures']) - 1}
            modo, corte = ('BLEND', None) if mode == 'add' else alpha_alpha_mode(im)
            if mode == 'solid' and modo != 'OPAQUE':
                modo, corte = ('MASK', 0.75)
            if mode == 'blend' and fades:
                modo, corte = ('BLEND', None)
            if modo != 'OPAQUE':
                m['alphaMode'] = modo
                if corte is not None:
                    m['alphaCutoff'] = corte
        self.js['materials'].append(m)
        return len(self.js['materials']) - 1

    def salvar(self, caminho):
        while len(self.bin) % 4:
            self.bin.append(0)
        self.js['buffers'][0]['byteLength'] = len(self.bin)
        jb = json.dumps(self.js, separators=(',', ':')).encode('utf-8')
        jb += b' ' * (-len(jb) % 4)
        with open(caminho, 'wb') as f:
            f.write(b'glTF' + struct.pack('<II', 2, 12 + 8 + len(jb) + 8 + len(self.bin)))
            f.write(struct.pack('<II', len(jb), 1313821514) + jb)
            f.write(struct.pack('<II', len(self.bin), 5130562) + bytes(self.bin))


# How the game draws each layer of a stage (the files NNNN.ymp, NNNN_t.ymp...), read from the running game: the main one
# solid with an alpha test, _t blended, _a added (water, sparkles), _h added by day and _y by night (lights). The
# others (_hdr, _hdd, _hdl) leave the picture as it is and only mark what glows: nothing to export.
MAP_LAYERS = {'': 'solid', '_t': 'blend', '_a': 'add', '_h': 'add', '_y': 'add'}


def srgb_to_linear(c):
    """The game multiplies the picture by the vertex color as they are shown; glTF's COLOR_0 multiplies in linear
    light, where the same product needs the color decoded (a 0.5 gray would come out as 0.73 otherwise)."""
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4).astype(np.float32)


def map_camada(glb, nome, ymp, texturas, mats_glb, so_malha=False, mode='auto'):
    p = yobj_parse_yobj_full(ymp, ymp.find(b'YOBJ'))
    completos = banks_nomes_da_malha(ymp)
    por_mat = {}
    for m in p['meshes']:
        pos = np.array([q[:3] for q in m['positions']], dtype=np.float32)
        for s in m['strips']:
            mi = s.get('material_index', 0)
            chave = completos.get(mi, s.get('material_name', '')).lower()
            mask = ''
            if mode == 'add' and s.get('second_material') is not None:
                # two passes (water): the first picture only masks, the second one is what shows
                mask, chave = chave, completos.get(s['second_material'], '').lower()
            P, UV, C, I = por_mat.setdefault((chave, mask), ([], [], [], []))
            base = len(P)
            for v in s['vertices']:
                x, y, z = pos[v['position_index']]
                P.append((x, -y, -z))
                UV.append((v['u'], v['v']))
                C.append(v['color'])
            for tri in yobj_triangles_for_strip(s):
                I.append((base + tri[0], base + tri[2], base + tri[1]))
    prims = []
    for (chave, mask), (P, UV, C, I) in sorted(por_mat.items()):
        if not I:
            continue
        cor = np.clip(np.array(C, dtype=np.float32), 0, 1)
        fades = mode == 'blend' and bool((cor[:, 3] < 0.99).any())
        cor[:, :3] = srgb_to_linear(cor[:, :3])
        chave = (chave, mask, mode, fades)
        if chave not in mats_glb:
            # (a picture used in two ways makes two materials: the second way goes in the name)
            name = chave[0] + {'blend': '.blend', 'add': '.add'}.get(mode, '') if any(k[0] == chave[0] for k in mats_glb) else chave[0]
            mats_glb[chave] = glb.material(name, texturas.get(chave[0]), mode, texturas.get(mask) if mask else None, fades)
        prims.append({'attributes': {'POSITION': glb.acc(np.array(P, dtype=np.float32), 'VEC3', 34962, True), 'TEXCOORD_0': glb.acc(np.array(UV, dtype=np.float32), 'VEC2', 34962), 'COLOR_0': glb.acc(cor, 'VEC4', 34962)}, 'indices': glb.acc(np.array(I, dtype=np.uint32).ravel(), 'SCALAR', 34963), 'material': mats_glb[chave]})
    if not prims:
        return None if so_malha else 0
    glb.js['meshes'].append({'name': nome, 'primitives': prims})
    if so_malha:
        return len(glb.js['meshes']) - 1
    glb.js['nodes'].append({'name': nome, 'mesh': len(glb.js['meshes']) - 1})
    glb.js['scenes'][0]['nodes'].append(len(glb.js['nodes']) - 1)
    return sum((len(x[3]) for x in por_mat.values()))


GROUPS = ('accessories', 'breeds', 'characters', 'creatures', 'maps', 'unnamed')


def normalized_image(img):
    im = Image.fromarray(img)
    im = im.convert('RGB') if alpha_alpha_sem_transparencia(im) else alpha_alfa_normalizado(im)
    return im.convert('RGBA')


def used_materials(data):
    meshes, _ = yobj_parse_mesh_and_strips(data, data.find(b'YOBJ'))
    names = banks_nomes_da_malha(data)
    return sorted({names.get(s.get('material_index', 0), s.get('material_name', '')).lower() for m in meshes for s in m['strips'] if yobj_triangles_for_strip(s)})


# Canonical original paths from Character guide.json (accessory_catalog uses the same IDs).
# Only names and pixel hashes are embedded; no game images or local paths.
_catalog_textures = json.loads(zlib.decompress(base64.b85decode(
    'c-n-WX_92Qm7Vv(-!e7kL7OSV*rc^cwy{ac+O&Cn=S60OKX(sA8KWwhmF3p~+~FMH4*%~@%@$Mk>cOV6Tv^?ZJj@6w$6-U6*#whK'
    'i=%d9^e1MHeRpS@v2`u;r~mb*zyISe|NfW1wg3HJ|2F>I{?Y!;7^9y*^!GoE{h$B&w}1cB|M*j>v!~gNH)+*8$}TC{J@YPh##TeA'
    'p_v)RSY_6^bIfiy<67K(*&O0Qkd>hJ?|=U#X(h*BCXF@2>}&f`U3IpOo_h&lh3H%@&BahGOE;CJ_3Gy?VOvwzS(5#u|9$@V??t7M'
    'Ls_M^nq1u`_Gm_qk+1HOk2S7gYIbp$9GbPWwI2J()h};@bKxw?{qZ0F`sZJMi3+v(QDzTy=2Xk*Zkp+PwyA|O>>j4swt5b$BVN0h'
    '$7&|k;G$34okjUS{@PaiuRs5mR^v227Vks#eXy49eKW=GSf|Ztw3zLPE!)0)O#H%(l=tk$dA?@+VGqL}fBnl}e~WV4SMOqN!{)d`'
    'Nx7{#X4$*sTB1WOYPBV_7L2tC<<P;gUeglmD`!#h4;J;G|M^=t%!>TiEr!OY=iY0rb8>>&*iv$Dam~4F@-AmvW2vhc^juoMO7GjB'
    'g{43K`S-v7^UuHc&^ouOl}gx}(rO6{ntr6_x0$AlwWgik#GUujR{LsJ@X3U^H{b6pEC2B?R`!p-KO9;wWd-A%nZ5AQoPJC#=inU{'
    'YeT{Unl*jbWli>`vu4{8e`Y$jS>Rb<`D6X<{~+*he_en3r~7?)amAd=Ts8$eQi>JrXg$P*>6UKRu+e6p20o-4em7gQOet{}Y_R^I'
    'mGx2NFNt}l5wRcFe3>D4U!pIqTei&kVB2hUWsgbYI53YKYDsu6Ho>l1=6R9U{IULf{kFK=M=Y`JHaVJI;!I(eG1rKb|Dl(0C0otR'
    'bK^bI9uW`F+D;s7ZuTt6{;}KmEvorA98Pgo{9WOYs!Jgh_H9R0znIbYa+y_^5lZN>#U5PkvsbsRH)m1qk3YA+wckn-^OP5?==DJR'
    '7lxZk-UDymV(iIAkE=mtMqAE?Fq6ZTMpSgJKIdCe^1$}PWqtW!-^<RmN$+NKE3eAVwcz?%XsWf#j*Uxn{24#3M^TdFxA!(V`?2d;'
    'Qg}EiJjYHRHOx8s-Dlkv=ifsz(O|<Nv}G(_tY#Yqy2oMp)ChgiMigb7C8a0d7!8Z+sNHHM_F^jfh?|&!KR*^ux9!mC2zE|0yz_;P'
    'z$SM~#f9MgS=t-Bc4Kq$21&Lca+Yd2fBbuLJ=cu66CsnSUXE(Sh)3fu<3q$x`moLd%PpW)LlBwrf_U>ewkh~nmKZu7o*lJ1O=FFz'
    'D8()W*IuVbAm+Zt4{NJW&N$i7Q83$3eLUn&cCI!jA4OPg%eUq$E_h-Q+p(XvRa|H0$L<#0Q5dHD5M)xEey477%YHfF4#8@L5paHZ'
    'j66nIKn|b1$1wwQ{LXFGmGFv0iyt)PZp)?`&IS0vZtXbjn4kfSHaTpWUG#0|jH8%yEi4}AgjJxtC=9-ToDJ;BmeKo`Fc~7gTtcdL'
    'XR}uIdCWTURJg;!1CDYn*DH>2SRZ;O=n{zzqMU5`MHBf{b{_BB8+gFCT3Pt+zz-at2jAhXn(4AcAWy=d@dx8-cv6dT{vgmlI1k)J'
    '167pd+Zya<K(`6@0FQ09?d;>=AY<x%b?aJ6ZCBQ|h=BMMlg^UDqt37C_{ep+9RL8j;P{~EW6Yaixe1`)-@L$aV7XENj<uFz_VmQM'
    '>Cd9_v-emVB-jg|X^GXI$T?H06{n9{7B<xJ!82|**;Qg|BWkm^Q&3{~e3n*jO7FJ8V&`ac?U6t*Zu&KH$#`3!utygskr`pcF`J^R'
    '__JNG$=>}p0OV8DlQE-hj_>YDj+-b9e+Y99ygaeQY;TCBfe$4<_6m559M%9;nb1<7JA|V!jQPRBaIDi;(E1dF=x8?%*xL!C0JT+*'
    'd+HqzZ(>YBs5lPT%`BDx+F9;dlzj*+7S!NZ9|g-AfrDtp&qY|n`vZOnCw_KtkHb@J=n^}-m#rS;LzD>nEa_&;7R<0VjAbLDuHG_H'
    'k{H(AiZ;}=jo;pZ=PXJnwUB<+P=^6Zx%GZgPCp`IH`Zbu<f`-(`HmCc)VKa0P#Z5C@$AvoO$5y#AFQ}TSU^rT;#FdZX4<o;M+mS7'
    '>g8)Lo&bSuA_+c$gaq&)ZuVAlC5B|vg|^Valq(1o3IQaT>nzDXDun<h=x8}U7Uw>Q?jG)C%K&R67L-JFQ3wy#%EDOKT}(+^oSRQ)'
    'QSr%&u_Ev#U$rz;i~trPC^`)R-jE7@L-qtH@X$PntS=)bTuZ~y^Kxft>CuYelpITpgjcvvauYC*c2~|W$(R5$1E2~M1zT%ZM+^bV'
    'OYBD-jX#UZcPn0-XkHv%557_j9D#u4hvn!dngLe_@q=wEm}=uE8@5eQ+0Nq~v4FF%`WjJY>NU@6y8?@Vd`0IYIs(erYgrcUELayh'
    'GdMyv9sO_C<>JJ%&uVX_A^&*XOn~6>L?WQa#=49U?_{_9Ory32sMx-t@7@|d-=*o2akvu)kgL=6gSd-qeyKj}JXHsdMFTd=!`bbD'
    'F8IlIm0<#KBoaRs{CzKWF#`llkKLlkV1cuwbPHe{2d6E%W4jN=xmI`JvkOskmJHEEf%fWkq%pCL0h*fnO(ZSr&Z6?8mBnV-<a-+o'
    'H+pXzVPxUx0><Qk`WUi<T4DkTb`F>du<1N)4)}Z=<5^UBva)nBHw$_mK7tAhUeLg@2qeX1)@JL(TY7XRxtuC0DFijs%*Krr&eH0m'
    'VxZdv8ibjewFBf4g)<yUGI-*MtAzYz`H`l>a=>Jp`K};jcoUX*6h-*DS=sDu)V@n{geu4aDh>UceL%T5{ygAk>~1t@jwkRC<$Se{'
    'O$NPz3C_aotCgY7&?3CXM%}b)ochA_h>!#w50zbTrVW?pz)%g3Ba4P0fb$`upO5Vx$Kcp}N30sO1`ftIS^;ggaT^pLpWJdo{SaZ;'
    ';0Y#xdRo5OrA%iFdt=bC%C}qXmM2<)J$mQ!Yt_|Q=bI4UbfbvJgs{WQK;IQ#<*fyJoK(a;g-xP_6wexXf_1puu!$_u49qzszp`#d'
    'D}W!PB1$VTH!Pmt!Iy?Q&!Qf~CeA2KaFZ^*@J%6(0#Mo;5D!hNEQl}Q@`%F#=tUyx>@K#A9|o-Kv!q+tT<8{VNT1arUJ*;;y!e~J'
    'J<0EaZA`GnD#FF#VJ*ZIkni?209DVTp2Ma$v$*c1S!47(hiOhI$MiJ`100Dru$HWoYM>+=j5ZcX4}*%?o~7NwCT^*-V^F;9hJif9'
    '2|I>4V`6TEs*A8Kf5Dn}0_*TqwAX|JOre;wsHd=*h!VZ_xWJ@vIiURRMET_5(<{pZLP@}*-N7Lo_!YN;Q(G2i=Gp$Uus2~7IMrhf'
    'xw3yy)eM7dn;p%)TKT}3mYc>~FeDDe?~WDXkMUdlFV=n(_-bVvZARa!s~7jemq0AjfOvJ-3cocWx>i^9AgY>7BM7mh#3CE<Ztr=Y'
    '*U!f*!Gr3T0jwv`0}k<w0l%LrRB!u)o3em75P1RDVImzG1Ff7;#MOlE)7ocAH+xRlSa;31#phm^qNB<SvLK{`d1EPFm$YnbH@K$6'
    '-i16lQsO~hXHn0$Mz|u(C>pD4(E->f@scBoj-}%u_FORN>IU{V@zww_Fn{SFWFX&J+LJ!|00r5`qGl6H={Y~pz((~V%$#t!75#f!'
    '213Yz5xG54bctxkp50kkdDTZu2$ZWhwK$zpLA;`#K0+pKCeG!dJJ{V|5b)~~7tAVb$P_ja$64V0Du+*V21^UkuB9)#w{8eVgju6J'
    '(6KqU5sLynboh+N+xMI>wF*p#XHmDS91Ghos8=tT(;l+~12Tis+D+u2+fD=aTDtM=xGAWhemhKH9KT=uS=5J>{Rh80KQDB`*xMxW'
    'Eh7HJ)8qMDPB_3lFyk>f**&w*z7kZRRwHeQ?SRk2Ny}MaxCB1LYSuF0`*?@mU`E-n98;a{F=trBQK0B@ZFF660)5~YNbgA(O*obx'
    '))zm#Nc-=9{T4@%aczOFda}6)b=M55T~OSPs|pY&P7C?4bVv^bBUV`B)NN#R`7ADdtnTlB{&dP+1heVkvBUXVD0$6~<05>4UyFsk'
    'm^9EI-}JpYdgOK=MBJE87Weex=zR|uF+f{)QDKTm14?!dCCMt9$w);TfpZyJ6J(rYM%|O`660CY&1sp^ubXAou)wSU{Z2sbF`@v3'
    '&O~6#GXnzx(g1m`0?F}{mmYJ5XHnsH_kkU+Wr|*Y-2{XtX&$twgLh&u8FWYp^+34fM5^5s1~H>J{%AW(dUlW15>Gm-a0|w+yHbw8'
    'HxQg$MIdJ8Wj7HOkH#+J5e2^n7MQ>)&YYz^xkp@x?mil@ZSP@08cuM00c<Azh@*2o^KTb+VWCSC<CxQJkk4Sf_AKm;dqmgJuQA&w'
    'y(KnKw|Te^U{_mP_Z4|$%LZ1|$IsT1C8Cy&i@e_JjsoxQv1O+SZS;b}A=LmaB3|;3j&mfK#?F31)iZo>rj$KSi%{oNgANCO7Ikxv'
    '4l0-<@ynnP9X|zO0R+UkN;F~iQe1;jSUs^~;JvO4G}iqeh!v=M7IkA4@Q?%z+ySs#B1X0%0W|bD!SL8r$ew^;VAHt@?+_o1Nx*OX'
    'XNOmvMZNLF0Y-*Mz}XNv^U#cfDMLSrErFw9^BOP<`vP?YhiXE-6Ur%coa$NNt0(R&n-yAgIx<%XAT7zPO<5igQqWWjn8c1d<Ob!0'
    '$A=6o=M4FGXK^o{7zW+fCOq3U2+@8`SZA;xS5Q_}BxQBPRw56crKIbgpc=&{oYptD>!0FYJh8w$7G-eaGc@!M;>p<nNdRvEM<6NC'
    '2UobSyYM20A=ndxgU9)k`n$U)&dGx~;m9@Bx;Ebya10Q~WeqkEoS$q<ZE>m?9I65~$Z!H&HbMOxI`}E+=7}T76eXW1H7<St>=I}J'
    '2C+D|scZfK@aNDh_&6p&frHTH9cm}a)gMINJTZL5__T<S)4-Iw1r+QKDrxBb79$-cU=(}>0$kTqR#N)T8VR*>XGzbVxDd03@?-QU'
    'pa%iM;&v8;0|Xm<ZO3Iseg%oa))N{80)uM6r-63)EbSSnPM5GFM|AhPL7KXCYq~1V14RJ^;O1E(cygilcH+l&Hbk?~1nJJg-gx2`'
    'cE+SyEy-_;Z7l@GqPtx1V%Z^dU{~6~>T=js*Vk~w(z+q_qnuZF_r%Z=&=QA4%n}ALEOYWtn0s;~hFL4x!Uo0&zR8~L)iY(p7>L*L'
    '2T?aq%oYtcCA;fW@Z&w~kpvzMp(bOu#5BB<GYwXVzJl$lEE~wMsw-zvPj8Ow$<{q%0qc*Utb`4>K)>P64$gtrz@$JAklhHwZ#|Eh'
    'CK?5VJ*)jYPfR#8767p3Xu7f74gLwCE>gWt3`HR#)QUx+o6ZLZIUaLVn8?a&oCUsk;^fE7Fz2T1vlYuwMw|g=I}2|bxc3f}G`evO'
    'y3&LR?zM?C6Jty3hxNU9;tZdS_+F6r$S7k0SC2;c!jCDJM6bvWJP_c~vlPG;kqL`|D55gcoW;F(;<iC^p(0_n1u5$bY!ErDE%FXD'
    'bpiH1b*}(~t!o5KB0|KI$Gd%#MHck)Oyv3EnKJ`>58VETpRxuN0=d~uxmCG$IQ0gV5>*5UrknuItpxuK<oT3z^TY%51()KsmeLd~'
    'IyV;tqbLclp`3&nh#+fp#p7Hs_U7~$$roBF&9kW6br}Jybg1q{R(5j@Z~%l#GYmM<vI#rfdbbwO8BQq+3Z1e^I92m!QP0<9)8lty'
    '#!lCSqeV{?Fh(zCSv)Bj5USshQX7y60}*Z9uqzO2^xq_BeoDJtmw^Q$CseUBRIHW0e6nZ+ptl7Uu@d3UV|4fwc$;51FTj>J6|@dC'
    'KZ|<u`ry)4SI6-cs8dWqsdc*K^w_rt^rG#(D$B+?Z*@tYDi#lca?qRpgRnQ(WdK{{gu<O5CxCjdM^0;T{FDC&ebBACY#|bvtr%5='
    'XL#o!I~jXC3dBD?8MVj#B|Q!}4#>i4ET&W={xMb^8Z3HaP98UjF9X=}FO;65OjT%cKa2CvMvV(^9JsRHtk)@7Jzcf1be|7XO4|#l'
    'G<-Cud$8~-)-y)N*0F`NxEBxE;4YY(uc-L6uFqZY7;a|}mhJ@OR77t||AKSihIOgnqmrS@WVvT?mxuh!8V1O<3XNUBU-pIr16ZNw'
    'SYFa~j}wW>SORdTq|{ltcW^Wqq|JW)u#=a2G@rSQIHv9|@X;3$#>G{Y4Ut^3z!KAI=zx7z6rF_`7-a%><<EiB`9lX;_SLp+u%P-7'
    'pyfdNWE=s7Gr}&gJ{)p`o<@WJU#S?r5J19*p=6MObGPm+Ej?vgZTz_D2~H-$3`SkK6;xmXMRiWzDzCS*ekH8>q69h&Gey1O^?4Td'
    'CS?tLIQ8U?z16N{S{sV;$44_99N=q@>-7Y9OmIk?;#LSZp+kCy^Jjs#l(iZfdKcKfl<<#JPvX@mD+3P(*2dPm7%3q-dU-T>y#r7X'
    'iWZbBo<-G%kj6pRv>e9c-P{R^VM8!rL_I=bS8(_-tdd=T&#fdyKgX(sQr4RFDCv$JiB?O`axiP0hsoJFC}9%f=q2te56%L=^ipSJ'
    '&>nnThN)KXTg9G5Jz+<731uc?SzDAQ9NmVVL0Vi68<hZwh_pm(aVSgL;XFXL2L3&BJBxD9-orz|HgSrBuaIR>Ho<_XldBc~%XqS6'
    '_-tK|0LW3Hiq2-`J!BccS)9Ll501vSn9==&9s=SE@fr|?o#Q+lK={H52|`_jDbXG*LKz%!!V=Cl_RCZK_8w{GSskhoR@i!Z0>|+O'
    '{nT5a0aNnb;nM)HV1iL9^wOP03b|p1=?CR_0dkArv6mA39d0$HeWlAmq&=Zb5YO!b4DLHur3Un2b?J$A!k|WJ<}5BhM>L~L#p3k('
    'ca=<ZOqLzh7XW(b$_Zsn7T;K>nbW}<p&V{ky|}?f--?U+`M`}2xx5+8vKy~Q_#$Ncl`!a_Ow`)Ii5C3L8hiIk_S_tM9(^+cVMK*-'
    'mUP37DwP;{PCuOVPFE0cCEdoA01|f*lpVXnQ7$Dg*NFQ?1*-+R@<;MnRCqM9imVm%3JugInykICG>|>~44MwB2ZbxUz-P?c`&1!1'
    'Ag`M1b+vF7^_X{3cR|%epsP|Qn~WzD!^{H7<F>rXc4y@!HFmfGW(B`&bGpFr-@H<PN_x&_#Pjx2dRERm%n9!lM?lksdOBDt?h3%x'
    'otdsz@E-^^@EKop|JwUm+AW(A_rOtuf;o@L8uhaJL74^R2>*S{bAUyAU2v71l5Uf5*E!D;>si!OHe;;1uWZ+0RXso$SZEZroLjrw'
    '0)T)6T_d-u1g%yLUuj;N2;n^ndzYbskKYg`W9(#?z*DRS9t!0OL$A9l<Xyb$iC+<6R#6TB{KddV8(`-w&^@~kPxOdzWM`D!4Y`P5'
    'm;wRq(})b(v|{SH)RX}SJ-D*qx`bB;%a5U)#l5^A<GgFyNSw7~PvBzfoE~4mcX|X`FwU5iz|O`SWdbO514Q0%ARw%RxTmKWq^Qcu'
    'qsz-Ri<n_OQLSv%FNG$)hi2rlL<d^d3yGpArr^tJ_AKe<KJ*;NN%3vB9^(xVe8k}gIL?9)66j+o4Wz7+#RaVOt?B771xp}uXHkzA'
    'fS8rS$c8Tvj+0(o%5<USMab`pn4RdARR<HRt_^V1sBeS~0Oo2rONx(<3P4CeN@C#-UY@G*sIn#MgJNO>v_-u(7GDN26RZk6=alx;'
    ')A%sqEb7^PINd(vG*#DNVz)I-&cGO@bLEovo}8Gd2J9mFNK{2J(r5&0B6*u<Y2_)6(oN8sQQZb4C2UiPohj>@IF#x26zNnr1Yalm'
    'B&0b&ThHP->4$|qyN?hECPdtclfvh*vX0eepoLLN$c8`w3rep8f{mH0=s<TQU}1o|KMH&2J{m#80V#;`>`^F*Um{Akes#663De%_'
    'W(%Lz#ea(rMS+Ji<o}%2{?(qN!KsV7>P=ON@%>7$Zpn6lq|eDlNL$Uj1MDUt4tTPHbzr>#u`y?H;n`aSI1m1guviRH1-I|umvfFX'
    '7Dx&-7p9(J9N`9+j|EyA9iY+c0jIxr{YgJBn1E1bEeK#MGgL)oRY_OGFFE0v_{CglBvAGsfD_pK#Kxy8R`6xt5YA6gj};D3Rxq^%'
    'pAG<h4tPG4M2Y?^2zG>1vZB78Esd?#2wK*ig{WwpJ)R}qjM^tuWAuR^QUV47EY5aSh-6ifR`Us;?rg;kP7t?`OAk^o)8(|=XHm~a'
    'ovaxEB&RFs-9l`H;c1O(8-U;mC#jbTh#(8bvPYN(o>Kt?xY6i;SlG>|3I9zI1n!aoE_FFQvi7|iyOk68F{`d9Csiz=s&?{yp!5T5'
    '0PRUfQ82RCFwIW3;0G48B0&^9m6QXG4Xoh7R%j(IbVI0uV}$_W0YgOf4c<DQcJiYx_O_El9|@=cz?guCbpwSQ!-@JqpxeG4RP|b2'
    'i95DBK*E;wxiMXK=`1bY9xGPStLkDw5p!h)VhLl6=}p^2)FzM73-AX6gwL`GPH!k-L81ISi%PFMSyNDMLELcH90>Y=8+Hj$V^n!1'
    'FW;dsEEV$0cf+15AWs(v9xngG+VZ2JDQ&D+4|Inpf!;WI{75oQcRHYpU~=XBJVt`6j5ArhN#A26PWhXf-%m-my9f{N#6nfm+f{2K'
    'hfy1pN%s>5M1r~Xm2|I;>m2atePu9#AjaIIo<-FMNWdwt1_O&=0>D)fPz4|4kntqI3_TN18#tY=s~%WVaNeq#X`nAVA0^$(ZHAK5'
    't;zr!REt2O45$@>zP%FiJ33>$GRPwAk{^%`fNP2d!=k<^g30=M@xH2^!#^lHIw+4z_%PxVfjfW<AW0~?o>tZvMz72klnC6aClZ2e'
    'Ka29WlpTnvOE7P!ru?hw^g*W<Owc{f!c~h_#sW6Rjm53xLM8BlhB?H1mUQ#J0GkZjRBHvRL{kx4T@twlS|sLAfCeN(Sd}BoC8=Wo'
    'unukwfc>T{`%_eYNwL)>EQXBp*q-GC55wG0bKt(RMWa>La;Pk-OqJYoekvSgnW|+uOS?0&Ism^JEEaT6+B2bd5h-!LBd@Nj`#r%?'
    'wkTH=_0XG0(7iO^VSZC`^C{{HQsIA;jGwA<;QPe305_|IqOJ{i4OkZuBxaYfH{#A#-6OutJ6#0&^Sa(as^!*|8G%Y-U#z7m+P9*F'
    '0nwtdiODwP;--i*6iQ4~FDDs4TIN~c{i14?p?B>a0)Z)`^=;t~_V7zrVBimY#s-;t!Za)fOjrHhs>Oof&T`(#UwG>Fs0!XRa|<M4'
    'r7*})mCxn)%?OAB7Zg>OjZLH`f)WDo)<t=A32c?SKMRb{01g<qa@2itKn{Vh19OsYgY%Vl2T6zdAqK$Fd`N;pdO@2tOpm3X#eH0k'
    'wSTt1{$5_59R!~MP_3q_1cj-TBM2H%7+yAp;XJ+4PIkakDw$|z#a7knxU+Ttx*hwEfAvook`*U`z>#3Tlp`9tZjoFQ*pCe!M!W`-'
    'rfNhhRC{JezV236@$D?GJYS(MPTsLW1j%9&x(UjH6J2#p9cjoeLJ5715i?YCURP)d3Rm1}C(XQCfqX?7J!+3w^@<91+Wa*g#<oPK'
    '2YlJ8)T42#*^g0E@zodXt*hD^cO1@=;;mgqhiy63zN^KE`ov^HG`nh+>cMf2DwM|dJaKNpvc-d=ikcxD!{v6C^#*}NaA)$~mufNI'
    '3T-e#Tli(KQev25R>k<zV<q<8OWSo}{&tV7y3(`2rzg*vugfS4$j-*;9vaHxzyib)7FSnP`c<2RXo&t8FjW{8x|uADZI83CJJZcj'
    '^ca-&#7}HF!fAWrbfyYF)5w!msu>TuVhEraP%zqpH0qhcoJG~Ac*EC@Lr+IdorAWnJ!ZC7bD%65Gn8gB(#8y{TCNN%uGYpElHpZ<'
    'lm-xaKnIwo5<?9i*NZPi%>~?2!e7rresie=jQ9Z81~%aL^;p(HKmb(&-&xe{Q6!5M!A#^4m(|rqNSqih36u)4m=i{uiFKyWz`xMm'
    'mR(ze!aJzPS(Lju|JG&>P-oCJK}#eedL^P(_<G4(*Up##cprN(3-kbZuo1_iB!vBgk>QIUJV#!l3=Y->2K8{UUEm42Ffd6Wd#bcy'
    'g79>^l6~09--yIMHd!@xXHn@*LVGtsC>pnqBc92G0q@nLElczwyEsI16&DjAf?i^9rgr0~u=M%Ek>!_{aH3b|2(ZzF*WDmGR4@vF'
    'ga{#3lJ8K6Rw&wlNgqTx8`LnS70*`o%Mm}u86P`N$pEYY@e4MwC+K6WtZpX>e?R?osf%ypFV<D`eurOf971#NlU#~^UZC;LYBHjy'
    '#;9~uA1m?8C5RxPl91-+X7!#(8&v<c)ZPjQJxnez!x+w@9;?rwE0sL~gX$4W$zt1kCC%5Bc2J`m-<p!<3C=PK{F$(w-m^NJI?s}x'
    '-@&n%vV-z6vs%9ZU5C{hZtoUG5d+-Q!0CyrP))N;RW)t)%2C4HN;ylr<+%6>$yEIl%fLUXgIU3}I<6rCNfSIh5u!VqW3DbZDwlPf'
    'Z=T8`wr5fKxyDm<=M4tdBDBw`5UnUx9h91Mg&S=w(W~g9cU@ELhQ0t;@s}!XISYG}<AU374)vdrb;0(G*o7YKfD4WD?4ledDh~t1'
    'Uhrp0N!V4-Y|;O)k$3N?z00_#G~o`oJC&%Ih?Xfo7)Txh;<7q2fliik*OUb7&2$|rZ1o`Oy3W4?|G2hFi-{Wpa-;%X7wsfQ!#QAW'
    '=t~&eyI^pjkyUkFgTrsoOM=}v3%j>-BY4c(*s_X(ZDlDdPqgT12{IkK1?dzZkJ1aGo`F>EEGFQ3?mvloywUe&EVVCVUz{3PWiSXH'
    'syd6yjm10fAp`J<4r1u?9J{M4Sk$xV`lj{Gr=%PG6oDp)MYR-@w@^KGO6X-?aP(%Y`qru04wM)KFtSswF<=t3Qfm6)u%79s#eX+K'
    ';&w{ELEmj5Y{PV&fzHbW2LHOEm%SBrL;|p82o!M3h49nDZa7C#Q_m1%f3&a4qq9<cMlxy?q<Ve@X;r+b%a5+mOg2+JA(Ul1&!TRL'
    'A6}I^gbBm;D_RqOeJr?I@UD8&=msoUW&Vwsf|8hF@vt*xS#IBtlHPGooD{pL#D1tA0j)1R3FFy!!w&^$iq*?iu=sbd73ztVDGe6|'
    '>fW8t?5VQC7DHsLWv?wAw*)bx*IWw#AY#t01njPsT6+5i_i|9%gjiAB_D%BGhp4Nn`Ag?hMBUH_-|#yLUX5*a+myeKT^oEL?2te$'
    'Y?Amgjwp(E47G)V8{TJ0@zIb$EdbeK1U=!gYP6u|@Lcs?q0452x@1lY@1)FP-Oj1mNst%IC7wm4NApq-j-_HUb?}=i8JclleY0>P'
    'oQHO5jsmNNqb0x45dvLWD3P98`&rbpd6hoOB>H*PPltu}0W`d~tT#Z-0rp`hJfWHwDh<PCz^K&Gc2&Bqv$UIeRU)s2Gmc~vK3<81'
    'Xd*m?jrDehVs$MG`BR~%T0emtOHnU_9iRa2Eb8fY2NDZ$(4~!4vJ{a8TA`;G@1kN9dknvHFpJ)yqo{?)^V+F$Njv*E3VU~vk82Rq'
    'w;84hN5b_kHGA^PpSSP|wv1RN>JA1cCRDX(3~lHxwb~z6he>}q58PUY4%;1zW4kP|T@6n44jtUYFG6a4R8lWKWmRC$@+KLzYYH)b'
    'lM44K>1NBiX=_u-IYkk<s}o)+5iph2Y^+9S%rIUTETQY}-DhH@nX2qx*veZ`RX@+!-BCFhlTZw6Fw%3C$2GiOVArZCYUBwi%B&5='
    'TVbrKt2)n@P_xZ>mUK&<DLB^(qA*1FN+eWw(5j-;Xp=hb4Ae6%C7$%&uA2%ch+nz_!}=y6=u^}UAi|a_A63BSY8Jt^;EedT0O4hZ'
    'V6U3REsr7Vwump%(Gx5=_n<1tv#2M4SV99MVlS3hwW?Ih3OT8rrV<)WSD9HsAF2Q;UuYLS-i|t1;WtmVpTg?xSt8F72CFmH`INyb'
    'Mt2N0E+ttsfK4(U6j#H7Ti|XJP^0IP`%-?sKZ;V~;{DZ1{#*Z<GJ(}|b7MEEf`J-G)KJF)%*IcF==DsI(a2rZeex>zI!k*KEi2@4'
    'NtGAQfMCDWDx(Sf*6dLBrZgw3R}sEgEfs&Q60trk<gk51pg#rr=Ug}-Y~I}g3Dr0#DUVSE0nA3^$LF#RtMW(OhgE(ir`p+63$n)='
    'zIi(M6!+$`wnOxtUR5yNh#jc5J)40B?tuZo+f&H!KPcZ&XA))45T0Abfm)Z^Szvs=UL0ygr?$!ZP+Ni9LOI5YDmUeiUDeB=9U^7I'
    'A9|dJQ(zzJ;A?&mmp;Y)(SL7f(qo@d3+AEZ=3ZgVV1ulFCL7RJ)R1o|`)^~~9CH%aL0xm+F`eDk>m|Y9{B<9dmRor`7a-&tA^|iW'
    '-qwYVsuDixh2L8l$#o&4B=0o7>ECHZ*MGIVek>OmP;~XIfZt8ME;_UT<JIGn#i?}Frs@R?u6>of1!WS~Xh)Lo-e*zng-Yw@Az|7C'
    '&8u5mNf<)`8ms|(>gof5yKL$yn+SD!cg0E}BM|G5&eHrH9As6PC%mnSNP*qp#t@v^L5_ZP*=uz|W_0=73SQHwrv)V2$}!lpsPNQX'
    'r46;kDloyM>Ux#IC}-R)r7?hW!d3^t0175L1M+r+R<+m%NX3O8cJa;4@K&R`K9I8kHtGR7QtH9O{!kA%A-f9}Nsvs{gBi1x0jOHH'
    'DuC3^0w3R|)xavkh46mu%1`U4HQ<;1+x1HB%VtAy_)SBc)_on3Ce<k@5#|q)Zg11^>RyEMLyl}S&V!|@Rc%A-J~&X#AgWfNaaDdJ'
    'NOc-KCWlF=4ezhJe~G$y^o^OhE8%Sg6}PG50?aukJM{J^Mx**HTQYRkVCl1{`y_!VS0(7bzo`8Zb?beW)JkY=^~S6!iOs4jL*)ey'
    ';v9N#ti26jN#_s+S;tliOz<_gFw$AnGyGn87ZrX7tNLQxQ^j{IHAc_1@HJu_TQ7FXcEZW1`dIit1r^&Bv(D1WQ*CTrbpd|WEfdzn'
    '!Iflf@=E_ySC?*;Duw|N71Cy{z#mo{mNm);31?xC{1#ND8$_d~G~22xg$nnxxNccP0D0s%^vJVu)4HnGHHmFuv!T`7qojK>!EU;='
    'g!~QV-&@_5vvF`DH2~K0x5_}&>_=&mMvd&yb`Vw+9BXErMZEzBfVZ(xXIy?HiU>vx$evTCLRacN=a-VUajNJ0SZR87uu!Gv-s_|w'
    'S4H@ff~*j%y89xqdxM5$TqLnn&sbpmq&s4q6jY~qV4NKjURJi6dJ>k_S(>|bcO^KYW1NXmZ`bVNRir5#m(*-hX|;Gid_`DU100mo'
    'f|mjk5fG+7iwbWp7*$h+aj6m&^^OL&k3)xj;zbBECXb9y#`LWxGE5-e+{!J;OXDJb5crtG9&x#92O5K@Gx4MA3pbU$5`Y0zwr+Ld'
    'F*q~;GdRUKU}jM_Cjvk?OS<`wy+dhE?~D`JG=%zr<5CoGv62hcTtE{1FggJinxT)iqIy)ZT-T1G?y3)cu6iQUvsfKqDKP5nMsMQT'
    '!M{}E4yw_Uepa54o+a^Fh3GStuzD6{@6H1x)(2m)C*2-eCFv+huEGY@PVQ=HLHrQ0*R>J^PJLY(It4I-cfS=TKW|?;cI~WD6gI+-'
    'RjQr08c#<k?ACK9C&SY4D!r>cMgw)}`GTDoJz&x9Ea^rCCt*l<6fG!f97y;Y%08>0G^>{TV5(?TySh5-<-3?j6yO6;!}7kz@Rz6?'
    '6--I*f2He6UQOL$>g-U$A*uO6!(gM`Nr(o;bn3=bAnxcq?503~&!V2Fpfzeli)F4purQI6s3K_)Vi47|Fm>Jg8hQUzO>n^s7D>eM'
    'Fy9{z>qZ4lzMha=S1+!tTV_1E%Ra{1(F3Bt3W)Rq9@V`9i`QL<4Pq0ueFNNni+Z7gKzW1zX`$hhP<x=e>uGd#2tZ$SPlk7|DzwMq'
    '00SO6)|*kI(lFom5c-n##@l1UNw_6V^|nrs1HA#3ZYH5qRonP0*wOX24lqC|HIbs=c{S)}{jj_jDu}|@%SYu@fH|gGe`!kZ*K3Gg'
    'Ryn+!BCsZ?I9=IuZQ*SAUwfbG`X%lS6$E(1G2Hb;)#KH<4(&^W4NIyW)d#y|mYRq`Vera?^sBuc2Vdt|Q(mcHbz=kK!M;mrv~8-&'
    'A%vvf$`L@LsXe%7f@v#TxfoqZuGep<f%FgC`73Ydt9eUTUXv=nrm{c41l#F($$POv!rOu#LMr$U#7bC1nYw$5>ei)Fzq7O#9$4AB'
    '(m4k;1D)#lue4_<Zk!#YrNZfT#Z*A~oDMo4gjd68%fLg<j_cQB@k5eOgPj8`hKlgOa6`Rl;%>HdkxVf6E>jJD(r`p-@N#4;)sX>='
    'SH2lNV+BFnvq$!Lj3Ly+x(H}iw^{|Uy0?H`1_Mvg!ywMu`s5;CL#4)QyluN5{VeI;N?iT!!1benFhD*895yine7aX-sSv?%8TYRm'
    'Tni3xQMLG?gHtrI;4I4BW~AuNKz>69pLWm$k2Z8KjBBz%<A{KCfcl^-$AX@KnE4lGKzGLbE)QR#!VA*(O;>;2F1_xl2WsV)09N0W'
    'Ma%vTFv3Od)s+NW2&?C~x3<Fka9U4Oi86kp#H`K^S2;jaVL<p*7ljjX>PrW5nANKyv8%iBG6XiYhtKT?VeiVb)kILW_)wIl9yL|3'
    '><-M6T<>_!Zq=;Zmuz9VVd`<|s&XQD5C6V3&8NU$)n+%pHI)rbSez=RbV{7`PUts6J9R@a^-$KF`j^g)75bd7D-)=IoLxH$yj@Ks'
    'uoFDp>FH4^(3(pEhhYD3@zrc}6wbM!14Z=+Ib6-tm3TXr3dPQ%!b=WFT2MgslvS=;RwtK+`8f!u+Ii+$b%ypzdjhNC0^o{0t4S;1'
    'oI^j$dubRmW&y`dO^Py0?knw;=OUQwNvQVdr!_!4HG`_+iprcuu2(PI8c(|N{2ace4Qx~g(5s@it%%kD4gsjs>*`DmAM{w~Ikk{n'
    '*<t7k6#R!1+h<WX<5o5+>oOG(5dEkD=!06+#?IpQeI%Ci`#7gmGy_bHx~GG{5qwuG<}B)Y2pAzuZ=A_GV%W$W6+k76s1qf-9(*E%'
    '#<%F&P#Z<OG?Wz&u+=Ns9fiHqeqC`)!2=MG1M4WW#N?<TT9kAMa7JXEF-~=^c1c&0YJ`HBtM=n8@TUD;DM7R7bvmgKw&m3ve5N~>'
    '4bc<up?eE<wrFM&3IdHUwy21!MSoV0H`*Vjs`vGNLFmuw2xX^J5gn!t$<=@q_E0sF`0G;C3%+Qu0KdNsy!<ThMf*9MjBiM4)g|4R'
    '6;~aY!IYy?5YtkMql#42Rj8_8LC`bJ)sFwYaeMuI1kuNvCBiP4wE{wxt_je*CM377-0!ZuzqnKtR<`HA*WITsCO6<q34-n{>UrQ^'
    'PFKGYIAQOqSa!<%vw7BW4YdFv7(frKDmwXo^#cbeeB4#%^1kKwm$ci!J#~qOPRv0tQ-y|FfUyL*F*a{OIn_<sJC!gF&AMvpuABO9'
    'D)rkxEbPhFnqIQTzOKN~486z&a2vQ0oe)?M9uF7z$nyd^HK9cW-2s$*U$y-u>`iFXpvu^cZVSNXR&V7-d}l)#>rly-F*rh_j5U){'
    'e>Jt(sxSdC*Y}ePzXX=Yhuz#@V!%iKR=`r={pvIT3Dl}5ue{PVrp>dOsC2&oi$guSg{Zo3ZaF_C)msUUs%vs>8Z9$53&GD})I|}N'
    'gI1t}PUI1*SHB$HN*AvXpL$n*LpX?fZe?q)&P=M^C<=^FnQ1gNttR!wE$UXyuPtVv{{AkOF!oZj!A4B`2JwGNx;IdCN!7Ss0~>T='
    'y4;>9H!8y!5k-P+;P6?Xy`a5?N}`rTbZb>~?a!hfGf&tHW#h9$5rghAf&tXWLi0;z@ar0t3GxT2nyhhPVG05H4row^?6ag>gD|h2'
    '>;@Zk!+=MLzG|Nm^}4mB?DfjoZMZLZu?FJlE$b>Zt+R*sS?ph;o|7kg@LhxX)T&M?eckHa2OEk(<uBIPMxX<^`D+AeRM(Dy5*82K'
    '%C(%O-TUbWG*E-y<oZC1-VWXGgGE&C0Is^Cvd!%3R`-^nr!5FSP!2^j^(^X5r$)U4YFJx_G|dFIaq6HeP};y%nq8@u<*G=p))-Y6'
    'XABYY8I-wa&zksrT~?Kgv_WK2;=I*0ym#e^0cixUEWaKEZTQ&K1qDY{?OgEc2HkmIA!~zvp2-<;AB$4L;8I1H`bwz9L~1EOC1w|='
    'F3Lja$cQ~{-M$;3Glrlmg|no4f0J2+a6pUbxbh~|6ECP<wQEQ%i!9bAgO^uV&+2f)#wh)%2DSaPXHn06LseF<!9$=;6Vx$7Z=XS#'
    'PJrHw$HGk|pE<)d*~_IC3EgY-5AnRe&%OSVmhX8QR~w&^@CA4YS5#Zf@#P?IB)tz<1`f$<xQ?qI_Z4}IM_Ky~!Tl8VCbw4iNmrsP'
    '_^r=+HMmh5d%Q#RX{=>bbz{|e3hO{~qV5h^9du0>(?@~N(_!?z-I|;_uEW83b-99ARgmC?^<1s|Y)y3l(3=#lmJMJ%<r`Xm-pG3*'
    'FSy7dB~{&gSd}=ilU>R9F{uZs4Y;g1gPF#UsGgXxZ*>Zp35@g2bH%5qH_bdtxQ3Ld3=0gkR?%cwwBIiEl7?HfRfvuQC55j=RR&Km'
    '*1meHlyBVQhrpL)Uez$fq={|QU!$Cg9uSfVz)m<}!sN>e>iy9)xz0n=Hbh2Q)F6Q$MBP(tRoNvSSn8CBiYOO3!>lt3q0|qr94wXX'
    '4Gj)cU<DpvWJBFv-WNiCiAoRNqiHOJQdk$x9xxiQ=>_4{l+Ly4fF*79>{7chL2zOi-nwjc!vRs%v!v(ePG!k!U|LRU#cWpGruMc~'
    'B8YzHy3I8*i%>cBWIp*_uwE{<;=1NHS1zB@ZrO&K<`Fn{CA$*RW>f`F8Vx6+_NvnpCX+n9W<despqITiCG@H%+5AD&Q??<D7`oEc'
    'D?pv4G>%AJUa!HTYUl|MOzdjML%9Wk*L=;aQUDG9Db5^)z3uK3;wCC44dT{p5g?4JWsA4!oVzB$m<73|+D`bV%knJkYK9j9|NAWP'
    '4dZNk)au2}f{<a;xTT@iajsp%9b;9|Ii!=Yqk=ZgU{$2B8bH<Gx52SdKQBCquox0?rCQZoiIUW!JZs{bI&F^RhigE9%N&6voSmkx'
    'DGObb8QNLYOWVYvOz*z<2!CBYYdj19F6w3#(Aw3!y5iJUH7cL&Q*(CmoIB)^zqxV$l=g;C=uupa%H<-q2F4jRl?BiNhS*UYVZ~EA'
    '<qUfM%&JqbIe5^rbSLf40-v7z)tv~71IT!%c7C|VeHFnhcs8-85mBAyuc=zGO`A2RJ>zD43ZUh67WVk$4~&OW`i$zMUnTTyK{Kh?'
    '2;D0?`(*sqASjRXSA#j_?+v_86Kj8;Rrx9D{_ZJ04Aw*y9Aqoktanh4J4t$9)gZrJ)lAOKtgid2-BL=$Y-)V(%vnL~E%9X7qyd4T'
    'fU=Y_38B?9i!r_E1#8GNi_ugym<7V=eo&P;>PHgY`=*+|M7>;&sW!R+?=y!&^o2~TC!be~M$kR5t*S9~3c6lG<1q`b>r5Qvh4jv%'
    '9$OU<hSe-0Dq~$8sLSf3168ZA)7BFdggF{qbd|Fbq+%Zn;X7Porp}Tct5RG_N$<E7eC3_y-4Y**Y8nV_X#doZN7w_QrwF4a2eE2d'
    'bKXnF)tn_g1I9Krv@h>Q<ft0(0KAQQvb%EVy;q+Vt4NdFjH|;9i9l7ia=`BTzN^odv>RZYqRpC%2}1NNO%rNWKixHH!|?IhrZNN^'
    'C!397R1h+td8kk1sN*c^$%upIN2*=8%B_^SiDg=~K7+X|Pkhw$APo%&E2?D9;>M@8wy1wg^haTDbJ=yX5uwUSg9SM(-D^Y2i1+Gu'
    'iaQ!J>H$Nv4KC5ULGJ-1vua%ESwZfAu`2xsGO|YrTM5jNJU==M)2CNR5#ep3D(amC^Xn=Stm?$(l-btKqVA36y&i9elNn(#LDfPi'
    '0Pz~16g6mvpUvu^hXIfb{Ka8aqlVmWf0Ol>^z%ZLoC2+S6*VHu=w1XK2<(9U-PvKbYO#`rD{MtnkX!(JnQH`~O6<>~9&0O=N3QpK'
    'KgNXIss)s4{*?c!6tApC_kimuaIZ4VXe|L-*CB25%XXG@yNMu_XcmT?X^0Ett8O$Jy4RuXO6`U+l?Y;lp#wPlh7fABteYi*!hcxQ'
    'b6i%2<Q7(GC8iFZutu{a?Z`x4>=<u5MAm~YBCehxL!H^-9MGw6CWC)TySFM=L!Cg3&rSn&aXzDFbvW@25SsXK&7jNBT{}aJ;Dseq'
    'PH2WkDE=VoDK%s8-`EO_E(M!P?9I{@mHMCJ=_`&HSA>AMT2f9=09)Zof*z{zVL$BRJE~cRhQYyR)x+I12eht6v%$Snrzz+&Q4Cl!'
    'XHRIR%J#ET*1Sd%^pn~@cNJ7pyo>m%ocPS<h6xD+1D^IW?eZlUAA(+EOsoYGP@NjsMva>Nrq$n<q+55Xq#E*KN>p*<((7rFUh5&w'
    'SxqJcw!y_BfL>!pvI-#^XXexl!P<5f_0;Sdy4=*H7^o3^K=V}6qZ;46jM06f`b7}v#!`!kjN)*pIVm9&F7>_&=1bTch?vyEL_@N='
    'W->3$9BZ?x<&%<i)y*h@0S4qk#XUpM#cI(H)>3cdIL`vhZKwhcSJOdk*ObW$i^vn!qz8cs>@lkBRc6#I8c<(VP-F&s>(!a}eFgKE'
    'q<f-}W|`shRBmdz>S`T3sE31w%hPm8a3eYqG+R)k5|xK&hK73sg4=l)UlN7D7zPGW6jMNJmLQz5=TdY|@Ci+Hm_@{Qn3fbmr$!|='
    '&G@YLn@7}7X}1st;Sux&L2G8h0xPKmduf2NvTM{`B5G(nvhcpZ)uE0tnm(pyVt>}fr<v|*A#8H~c-Fg!UX*Ra5KvGxkylql&Jv`i'
    '?rVUW)<;@Knd{;GEUsUo+`VhE*Boo7aRb*B4KqdtA_7h`(FP~g?A0R)^sW(cYRRODK7jg?Rm?ZflAemBJK?whXgQ|qX4WfrSQ8C^'
    'p~OZF)>tEIaPwB1WBe9du7?9~vDs%)kHIos%|SKdg2<%~#SKtx^<ZUz*XW7*`gyf5vTE#;yn3%)DLjs^H^N!ceGIM#3~Jt1P&dvU'
    '*0}ofXgp8`*%Fd_zFulky`m&DXc9nVg67Q1-{i4;ih2%~wRk-OKp}zYTjLh9E+|`9A8mZOazDCPHKpD*TaR<=aX^iots1PIrQLfT'
    'Se$oMN`%UtRJ6zLs3#VX8r@sYPtMXnSkafJp&^9j>Qrf_St<D}>Uj*VCA>Bd3M@;7jTUC0TYxK-F!O68rA!$PIXBt}<y&A7Fn1uf'
    'zHejoCG1VGysm@fyftOoxMjV{8~JqAVPpr16y`@M(eY}78is37vRa~tyxRNKW&J!~+sl5u2IuHO0+I#G3}aj+8yXS9Np)ADvr&bE'
    'X($JY)70Ap&~in4mUPdlstO)ikFysqubR@(pqpFmeB3p6S$(Hf@WN68NMLH-sIpqdH<OFML_Hz^(LIbaYS?oQx<;t*uQh|3sT*~x'
    'pSu+GQ)we!&9wtOy{NBoEd8fN-L6QJk|#`8f=o7Xs)H%tSpBasa_9XAOjEMoh*BWHfyz0iFhMKt%cQ?Vr9b}TU;q5PwFJlGaZz(N'
    'D%X~k2>?sz%7n&?XhdL8v4Ng|t%j$D)-15C<L&qRzRX{uUOS-UgEZpAxjxj~jM%{u;rLbTt<zVFOo(TIWvrw>X4QgS%@H|Of0lN;'
    'BMmAwFO~g)cy|@uYIdut=OKEgWTpLh&H5yyh^!E#uNEKb5Z6-tLEE41NI_;jX!6{Ik|ZJu>=M|4Uc-`CE^w5ft93K*7gH%gYAfuT'
    '5^afd^(c(^|JeG=c9jpW>9MOtV73}ZxTC5N2R^dboVR)eRL%4%%Jo1d6ox<5Dq4A#_2xdd5LGnd*`fV_YZd7S=nE_wy|~6bM>e(L'
    'o}qqQ)qB0h0ZGs7!F=E7<Cnmv_jKa@P_WNUT^XUXTN>F|nnu>+uVVHvf2c$Ztj%V}{^6S@*01iJXG!<>^zA!@SsB(dOdSHe4&+3P'
    '4@Pqy-AA`4T(KG<Sv@NDS+2;ON^xgVkA6d!B)~sSP{m@ENk|OFW#DbS8e*UW3ErTY9Xm`^v+*~TYuMCUen0Q_OVZ76EM>oseYKp+'
    '7_3^eLF9@?*9c8bl`{(7FC|Y-VMz8+Eh(q2z1vyTvoVh=hsP~7y1yDcYQSc<SM!{l%2cT`Okx8AK*bQ(r6Iymk4QMsZz?E1rImYu'
    'K`UtA%7m`0JUf*NXE7hIN|xAr+nbf6eZ)WTX)t=DifgDwc9gTIm-Y&AX`V%K$-}n^Pb!Tws)_h`m<5zpwR<;B1A%&$B?7YSLN9DM'
    'AJ{ts)AKI8zp0f&@&tO#;Q=Dn4ZbG)`l4pw1=I!)TvZeG(9cw4-ZQ;#uV9OQo&z)g5daa0uB$d&kY2vBGSyR-?8qTbW0mBr;xAvp'
    '2MP`991{$-e3tZ-uo9Jl8<$aSVNijvRZA-M+E;f%-=Ppeb-mLhhdayQtg8OcCXMmFu>DKaP3@cJ)~#0Xx}m8zgg6hDqj6~(13IHi'
    'P#-|n)+MHIQM5Cwo7L6R>@4b8?Wd*?D+x@GzdbAi74E9(g<_S&zL~%;vnXc~{?<eyb#z-<`?-JE!<*W-CM_mtR+O9gA4bJ9<gPC9'
    'x+KzTv~FLWz(Pw(GBVi(!i~y{-Vf#e67{6^edj&!^x~*Pchp{p-j|m2rrCokV7A@^;11Jhey`25T@4v>n*OYXZ`B?OG`o`E-4I2`'
    'P*FDm6`mgHS@Vf;>IrHKMVY3ky11sPgfU;fDIES3`0>ssE&1I#@Y)#%+*Q+2m-wKrZVLsTRY1Nh4p$5q!DDH7acX&X(2*%sc)b6x'
    'K>sQ4_mCr10L^I?Q*iiM{dBx;)z)<*pea`hK?&};z4M$P>a<mnV*#@Jn?U_3FMP`Lzrhv%{Q|_S4biV!t66CgL*bT7<rJ)M0HnHR'
    'xT@)s;$3kbo(rF7`z$ZMzMGCh;8#OOAiG)W{idc>epR@It5y&E!35>&F5P=Cy~^pzOnH;?VP}Dl4HDgFtD@Gkb0umN#2%#se4R2&'
    'h(D^M`zWKsJNjwc!oFec;#GP$R&BspVt$bLdsB-s8s^N04E5ZDfrTo18}XshqDL%FMY@{gP4vM5HTB93trFp8|KSkpgT(OL=s#NS'
    '0qc_qPKGXZaTcfLLsV)xED)W7e_G9&QI419;t}rQkMU&m7YKT|GU!EhsGPp0bN8#A@9<R#x`|(=YNxv6=PQA{){F5%L^yQEl4m$e'
    'a<>OS<*O?bX)E)=sxh@n-IJgl$Qg{H@dNNoJTx@h>te~O%R?5Dh(CzB(KI0g*cXOi3sD9P*98<S`=pNP#Ivn7p^Ab-qtRKn%JuXv'
    'zxFrjC7+V+G%Z^7hMnxbUe7h2kbgF?h%;)~HIhnvlBzCYzo971dL81{yv1*xl0HQ}$DOWGy>Tcp3tFwj5{&wq)~aIYEBE7S&4I~Z'
    'trP*4v0C+=w<>=hXK7Dy2ge&Kd|5AwY9X%9@>RnXX41HE;<g9LiWPv6g9ccQ#KvgER4MBy>fNIpv@c3Ox}G(&M!2tw%8u(smYBNP'
    '!ayhx$~0Z`5PMZ`*U_9y`@FX2^hIK0*cy&q;7ubbQ&2axe6;e0`*nSGJ-5Pe)Tz*3H%+=9FEC-7&%$2gj*4Ji=}PI>2-DQmYj_1T'
    '0iQ&8;Y_nxP2^0DIj5ME(V%wA%a;7Z;$Gtp^l}uV8>0?Vu}cNLgqg%~X^gx^n;D?PYRV9`M)P@9OG{(~gqar4@?PVP@1X41vXVeG'
    'GD6))v0<VLp=K2|JN6oWoArunrzS3`P{Ur`w!Ui`@G0+2+%e5`)sq34w+6A9<w22Nt&D<qHC+|QFe|10_n@&zoS;zP44D95&H~@X'
    'owXZ2%V>hN`hV!MK<!(Jq#T;?gz&NY1qTqNMj{OPQ&y@sW*7Zg;=8z`-WguGty86CS3_Qd=g3+TR6MISu1f5U^CdyK)R>nL5ofu&'
    'u)W{Zs-F)|@M!HB4#6JE0Y)Wy<F95aSv{|Zu8g~rQo>PH{zj;1KqKpwzN1&xdKUGZJFGt1kX_B0wi-$??Wk>CRMAY_XLm;9!P`!~'
    'YPRscUc9Px0e<w&)z+sl|K|20!r3%ibi;8_I*|B?N-??S4-7R(V(C+5vYJ}JdKyr0*X@G3)P%FZaO)gK==54kQ72SgZLw5<5IkOe'
    'GAc1Nm7QQa<C@#rf>;Vrsmz9b?z5;{BgL6>XuGogO>NxbR0o0V)dG`H4zNy2Rd!hcPUBa%NgcL2b5oDy70;r|^A&tor%n)ThXljX'
    ')ZF+AK~|kSml(HRbFHTRc=aw<lY3p;)qtLSb4mCq?J?5|H(xc#SDoH{S0;+`kQ;$VuZE5FX$(Wt)0bEKbp`pzp+d;Jns2|8<djxm'
    'K3L;x^H8fiBt<$+RI6-M;G;E77R>BaN2<Z>$p)jxU#N+0(eXRF575A!v%sgvR)<0-omp3}n#smB^+pwLSHpxDoEJ7%F9u}}D;vb('
    'rn{OGNB7<{e+j#_N}3xl+hLFRKY|!1#IXcT+?i^5R#j_JoDzq<#!9HPC*onO+~zkOExsf@>xXD(liSsudedva2Cc$$)ab-%EMD_d'
    'ZJ=NWI8jyD*D9YCRQ~@y0(?oky|g-P7!JA{WWuQiMWbl>t*LsO&{N8KERjzJ5aS`20R~}k;~GL)`cc$<tS~-E8Dh%%#+Lj}07$KH'
    ')oX$Sa4baSfOtPdmgmsmdUb3k&h`Ah8tY4xy}zibu4@UTW>i2u57gAwTzT|K^|6{Rt?^D%V=$7EE8&)Dsn*ilvlhNfd9}F(RDWF!'
    'kxXk!t7=Bn!`Y=7u{~7jz3<HmE7-0!^H&#G<>T(Nz?Y%xY+vSkqvJt0R(M_TMm5muy`gli#vtLEkp$C%=X*F;#kjj}K<e47e?gMR'
    'cRV%F4@#jC;qFuK#OecF)$46H<!2_ViIl10c*j)o1AnHg0^hqIyvTh>fJy2<jaS8*wja|i-SeY{g%G+594b}yPfAXghLGP40@Ppv'
    'M{HyF&!RrC$p8KGU;g=-hf>v5EzT>m%3|Ii<Zb!tRpZ(;p=BDttIF!5S}HCNND%DX>XmL!F2ufdkV-Uxy}PB?a5ZyP3n8%_qiG<c'
    'i7a+apww^`HO?#n^Xs@R15-HK_G>oEl`IBC(?}h@H3Sf65@mpT?NaOT3eb`tgZXRlnCrky4QkvDOxDiAp52zN&mc^5s^h$d<tlp@'
    'WzpCa722uoZGk;H5!DEcZc~%r@yqNwn|+p6ZyMQk&0oigY8CAW0GhjMbzuXXOx7qXbws0X7fW?u>VK(UfbYKRrvEAGo<ZDdz8;Vr'
    'TW3&`tTLl(7!v2jNokIo)zF2YiUHxuHadHl<5W8TK8w1~e~f?`9EOQOLtykUBzWWa6#TAI=W10#TbxY~DEtkA;f3#3O67en&zGn-'
    'ZYwyw92Dj94iy$F!wQ4eefY+1M=FXxRsC2oXm!}-2$Qbnao)A|v%nX(1#i%hOxQ0NT=h^r1weSLdPuHaGd7KSrCY=fGphI7TtrGk'
    'n^vx8aW8I5O|emU^$4D5n<qx9!{r8?CL*@lBDfBhH|Q+C@OqudP%aJNZ1w$pjMGibYa1$?)Eg#Mkh~^^5tbFcb8KuG1V?XO*E{T}'
    'jwqu6wy5qZCB<v@=2_BBM^rDAH_=nBgP@~9+Ujh+2YS-Grl3ttYaxDWR|lLCim<Yk5BMh8=1bHqFC}JBv5K<P^=a0mR~x;zVoXC7'
    'fn9??3ZPW&I)a9V2DM2Bk?gn$17}gsc_~Sqs)rINVo{sdR-LVEW!M@wJye;_pNHQD;tSkYqkxxQ(~VlCzAvu$l6K2WX#mt&+q@>8'
    'd8N?jWQ2D{fL^LolT{C2klq;E$cwD(Kwg=(s^9rp)Kgwcb1vYc>eczwszMhnU`L(B2Lk$snz5?5QkA$-h3T_uW`M%1hQFSLy~#^K'
    '8<yT1^tiiAOu)FFbi+!RgG5BH8uU$61^R>2=S6;}vYqsH`aZSYDLd-5*AIVbUbEM<b2vSqP{ToU-B!Z}XHdDA`hJRoLPFK1s;c@8'
    'H-ncmXGu4;A4;d>>{U%%7RyrWF$kvKz#vkpF<zSPmx?34XcD#__wrakO`u3Si@Lx1>ZQ(A74CVgG~3CJ1`FF$DeMrgSw@4&fK|{Z'
    'v3r+CzS^h9VbWRDOIOb%LOuXZUT;lf7fl+3UmHBWaZ4dYJ&XcK1WN{2UNdXpkKj6>@mbn^W(CeKRyFbg${A%G0ynD9xDc;==>o3T'
    '+e%^gh;Lh5s&T;E;qAlwmMWj3-d#hEsWIUIj-@$<2FK*}H+7AH(C^YdT4yQq9M~928UZQ~)B_-^`N&z|(@luzbnDirJ#$rax;+BQ'
    'Z)Uvi0^4Mds~T!)CSKec3aow;GP#`h`+Ub=!k*G9n(Y?=)QEQ#F!61jB8Fbm@QAwHM<H~{WTA{vHy779XI!v#Fq^ZaJ0fsZ%~=K!'
    '14tZHKMf#t-4I-cf^{vRwXOU*t6uFzPYzYj-5zlM{<h^y)IF^tH|sPAQk^{sl&TRBa|T+#&S2^jM;}yDly$>9)Y5%jS=+1ZG|rOl'
    '@5@HleVV5VAv5Yos-Bmc5V(^Xt%22)n1FvLGNbvZr~3DKsR+pGhy8mtFj$dhL#TIs5U>aD>c+;Z$gu*cXN?P(fg4kE3th-Vw>6hc'
    'tqfNBLE6($m>HCXch#Jv1wl&codLH9Wp@p%;w&{G0jDX?va%X4s#HMD%iMVn-x*j{I}VjADIp*9Vqr~o0_6A}ntv13J$cMthTtk}'
    '#zg3C@faNXKhjyCeIXNuGtp3HRRVfqlb$Wa&UEXhMz*SNQ<qd%)C{Tt6awtK02$2tR}AO%^Xm%rY5a7ZEoqX?RxyPkpa8SMH;{*j'
    '_sCZ-_zE^0N)}Y!V+mDvTyTK#P1yXDX7ByPdvgm6AH52|iHRQ2$d^|$f-(qSF|x9_RClTFmFk}bnbCd!3Zb7xx#v48;uIelhF8w!'
    '62WU4(^hIT9XF|52u^Iykl0hz9O0&QRo6JZ^255`b<PEnwzx}$!1`U)q63BNLGjwF9V_l~N3<ugb!v(|GB9t5B|0^gJPUm6oC`tX'
    'zq7UkwMB%#%q=D+q)+JgoDM#5ExqW1-&{d&RGk1O8Vc{_Ea}!c7veL)9!`CxTvQ>2pSi(KRJjb+fG)w9eMxR;T5~kGV+-a^xtBI~'
    'J&SsrbzQv%n@y`GR`5UI6DOuCBMjM1wRgyRHc1-FHDS=g9%;fyb<Y#uXX|}Rx-(5!^VU>rBBc6S6-bx5{P2n68ppeuW`?Tu-kPiD'
    'H7~$wtr{gM-SjN#Y4B2Y4%~qWanM?ux(GDP`icSg#lSbw?TbMlLFF6~_{&|y4-<SVD(L5V)-~I22=!i_@pY{S_V#*F^_mDCoZbdf'
    'z`l*Dz^g^e*HX3t8XGa?e3o>3FUTr%hb@Acl#r$Qv>Px_<ixb+3Tc~?tkd;kHggujf2bNkat$kgUlsc$D&OatVVHW1Hp)>Rz-zr?'
    '$-e`tRY&IurYcb(@?=x6cW<g{(+QQDe|Hx3e6hlRy^OVlk>stq9ca=aQe(m;kFHr~0vlsqeP4l%R^y;k;?Jo(HlC&3E>`eKfL!)n'
    '!*-n#)&iW!<BKcc#@f(URTj9)My=DMuTo1r&UdP&#T-RFHyeTM5%#l+h4HR<Sg2+R0bUGaB5WZjdyo(Ovgz%jC9wu<F{tTbJg@6r'
    'id0i3@=(98po)BcIkF;ER>>;+7yuvx@4VIf+Tu1qC?HYW*%89HKMQ=h?^xBskQ~I{ZYYuxvMY22w_jEbbE;rbEjx#4DqX~x?AkJ3'
    'Magb9jDt9PcfD@!tuTlgV^!mtsKeQ8fM8w4<=KG*Ni0`=qH&Tv=@O6=T&PoxXGzb+(-<$xICN_muf!-d3U&BntLyfuWWm7J`BY>f'
    '090IyZdR}dr*>y&X;1taJuAAzRt>ubR;brw4$81)fmt&v?7|w7+UBE>YEFsk*lDT1#f(2};+x)2RwEQ3>$oeYhLGwBxt)L&v{29A'
    'SD%MLFu+zq?iw#tR6&TH`2Njh&ZofpY$WU}8;2`L*Fl0+{l>a_#`3|r>uC|Vqt2l4O*ME8S4Lm51uRr&I*NLleUQ{ohtKr6Xnb1q'
    'O`Qq00mV$>zwBI0y+%#z%9@X;dn#Q?8dcVvMcwd}o2CRM1#abM!pL^|81e|6=o(V7wpx+kFv``J1iH=f0vbk8$MJd=^<rge*s31b'
    'trGo1Qy=Q3^3uMeM(f$EOel3RKxGUOPhIPRs!N(z_xAU?ANBJxcx;LDEnTX0Z~@A!DTQq&J_z2qVU;cbr2<aPXiSm3iF&TGtYzLe'
    'ZT^yE@2%1`i5u^Z;}Z`n-Y-?qcNLf_4^X8fdf4ikmExybw=a;8BjVZh&AZ&EsCe)1r`K<A1_qYAzWdHsyTXO3s`*{O%t5D0c(KYQ'
    'GBs*a#nf9`%|EQ_g^qcpRKbLE^Ie&^m3UdO+ntqssAkg_`+|c)CNwcX{W`SF34;9wPkl<e(J?<Fk{VQ{8yKpM9z5Vs3}A4oYA0E?'
    'dPHZ9VF*gCL=x}=Y;=Ltqo{XuY?+O-!e#*SGdp;LDih$8_z}B1piP-;V`zATrs8R~yjtaei>EFP&H|t57zfprbCE?Rs;Xa9TMvAz'
    'QgWro8I?F$jXjNyqqWKw1^k1HzL_NTOPGC{BvpmaK@(ZNLw#LwAX8JLKu})u<U33k7UB2RT`nl&e&C<F5;oE|Zt7E%e?Z%17WMxu'
    '6D=DH4v4Q!SE@xYS%m`tk0@0oTq`*?_#VXFA-L+dW6zSpqb(yzEgfdoeRbC(gVm>l6gfSPN0nmg?Y`6oU2SXG<CX9pxcdIS#Q00n'
    '?YddbnQ^FfqlyWxumRVaZIp}drjlM%x>3%1@4#ynk2pUyU#iOo)Oi;5+{K5WAGRg~_M}wvq9IBUa7-Bf5CsDGCLY4D)Iw9Gic_5o'
    'RVx(g`yriQ!rojrL+=5+y5!R+jH1yV5tTqi)R1)LiPx$qy7h*WML4?Gy9*j^nA~(nf%e`Nm!02)cW1Mn4be8$<SteLU*5`%8wLns'
    'BQ{)y<`SsfNTtSkeODI#CF*&cPK|!5NDwR#D*tAx*Pd*9H|V80Rw(11-%=WQy87;ps+uvt30(fHi+4I^_SL8J%J@)A5qv>V`HOCx'
    'v#sh+Byy${&aDp4RqZbeQ6U%gR(vli>E}&XTnL>e*yOBy78Sv&3j@qzYet%KO`vG}%bhjP3jYqd+zxQ>RJjB8J`1}K$Qmu<0@QXL'
    'iYZ`=A}pda8bcJwrp_@mSZs)Y89+Y@iuw{qo%`-h=Tp>;kpXmTQ^)q2G(^M~&2lApdED?+lV|{8o7i<S8qc{`i<6)bmHwdy`)5%v'
    'j4TrrhYW2x4dtrk8WJ0eaX9sQrT?gx)q+Z>JqWmfsA*Nlty-}k7ItG~R(VmtCsm2Znlv4mZ9=o>H0YTs;yZvuCSRRqj;T3<=8x}P'
    'OpE8^vgSVd$m#X1*`NWAwxZf&YwluJm5~P0Sm%;PsX(Ay*8F0PTT*xcKi0FPcb(~+D=Ac9t|oq|1fkEUNho#@+ti;isGJIm!XkiM'
    '#%jLKnj>}PHomv#te=-gahegRH2>76R6D5jaOI>yj_SjFjcd(K?`?6bJ#C3s^GS7-PkORGi+T)U9uEiu_r;+XiGL(n5ZoX9QIa|h'
    'UlG8Jx;{EgSR=hGN(uy*nzN+aNFqHEHMJc}-Qj{zW6-?Q#Q^?F&phg=$8TFVG(8QNt&SilklbPXCM)ez)HCZV5$7b5Gl&~5IJIHy'
    'd*^DzWv5zoVs|QMQVDID>1yxIjuW9F1pX}T)-nqfSIhh0!fYJ>!UqzG&D9p5>K3$u-BiCfTCK5LuXH0+BCcMDJM%2+DPr1*R&UM*'
    'iK2EyD3b;rSy=*AiJvuUX1BVP#=ex!!s;yk5Nn(5ysmdJ(Nw6;j>GRbCte-CG>E;{sa2<1R|+V$IZKD7T@Rb!NbR)lj=!04`X%tO'
    'B4tAKIj*WF5L<KYT`daw<s4y171-VI_fU$E;ba;!zle1{>IQ$j@8|PNl6{_fKE%uyEK|?GUQK~e7B#h8!~kR!Vx}@mW=u-*@+;(l'
    '!KuXwD5#%B-I8_l3>5>z8!F{pJ=Cm*J*yA?Ru||D_3IjdREf`;C?6wWC~7Wa&f}Y>s!vhRgeB>nHLA6!K^oqGW9ud=x3d*ZE79`+'
    '088NUYK%y%R^PvBaLUf)v$PvwQOgZI^=Vju#oc4CF{%P8;h~@{R*mm4bl7{|*RZ+&PuQC!SCbq`x?A#j*h4?{22y-1mQ;}xsV2MS'
    '?*8f*$UHzC1RSLN95Z2v2zN78cQaLP7_piv(+j4aL%q!>BDpAbK9o$w2^jE!{$p5=LQK6R^M?%p69r5z<F=TJ5MwsWKhGz=f;}yJ'
    '2C>CIv_Y3xUC|oYs@bA1t<zX%o1r&XUsV7<Z`{=dKZ+5pRSIy&{9*6QUd2#}QRG~8lct7k_hPusYyBk=678+pATs`%y1{8+V~nQ~'
    'eRUe0Bi)c&HEq+mqMf=iT`>{s>MX*=bO?U2Yk+)^A5A!MYPAm|C|+mLPJ5<Cg+Cuh0-tr|68AT76F(P<^2khxm2sO{g+24`i++1{'
    'gU3@fkFrt86*|yo9p^|lLlmTzyh@4?PQ<o5>7nSzqDwFe!6^kJeWvfCpKQ=*h+@=68w2^y{>wwXyB$@=@RBIrLOS&tS{qk)mXhS4'
    '>tblh3#T^iKCMR<JKo;j#Y8XiJV(1pfr<Czs_zm}?~cCGpEwyopE>(32)750&-#tJC_DTWVJ(cDgc8U8CDdE<rMA>Iv`^EfMXM~='
    '^Sj!sOEM}W<GEKYTHYQtF1>9PnaQMt#~=3`?5i?Yr>|}(-6>UZWgo6vx3uXV?bYQT#n*RYd=BqSs~0B%t);>Jb9z?d|BQ4yv0R%k'
    'jZ%Gpz1orK@6@A3rsu`@n2DlCA*!aDzyvg=aA?G0!0wNs9@R3$_quBlkd`*WzE$wH4y;^a?<B*b1-|J{SUD7~`-YyjlYs5BQ~hT^'
    'r+{y#zn;4yl?hRYerfRweRxz;6Y`%z+VoS2IAzR#eZ(YDImTeAkbY2@`i$ql<_?i?P6EL7B7QIlkp=V$xHEI;W~!t{8q34dbEbX`'
    '#G=hEfNb~kqgDRAA6zDV6U4x~@Oq;L7aj|92AX8TM)%h>JF{S27`D*0#VI>UT1j}HBi$9cxPjfu7g~ksk`oSsxvKS6OmHj1qBI$r'
    '0JjOgGPqf^6B9>n6H$+IsCe&BL|;EpJu(%8CU9;-H>VHUL`;Hn$59v3YKeqsnZng(&}*FK9O@kh6o&q|ne@gNqkjm(rGy`#HgW11'
    'f0Q0jXvF=+rlP0UD@9d61ShX^wEMwjC<Z-p=>1}*WMRUJ$MoLOvy&~y5MgS$x8}3ROcIw8HVA`Zz+<S#(!A^?l-gRDXb+gASE#Km'
    '<RcbS_lQOL$u*B`YujRKLLIm(i0X2La1Qu(aEWot?8xXTkjhiV#D(T2nh*A({f0@Ny;fHl?XF{qm;tV0!ukM*VBd6-{Sx?H*SUlE'
    'qtNu$Dl1}MK@3nCvgwU-l%fjPxFA7og<;qZ$9Cx)>g#c$@HA8pNr^ec)w!Z!2vroKGhk!5YoOJ1DfjEw5#&-PS#y<%LVr0&dONS@'
    'Tw4@XwYL^={4gy%Qk>t$uqeQTQ%p-zrkA;keyNnX$&vAF=TP5d_+6v<OxT6{BlJKp>)>dT9*96EsaOMN1S-YILROSQ&<y1q{fG1V'
    'SG3!*$AeG1S^TH2hVCe1e$AN$f7E8u`z%h}Z!##BDki%d@1N_m&+dH=Rp0w?ux-~qvs?x%_2NK|0h_qA7zB+E2`_FJP}@NU$ZyVs'
    'K?dmuTb@_2$Ghi|u@C@ii~ki4;}h~yl`JC2*z6k3G{!5_h-?6~P)8o<3D)v>y5c!|Fn=~Q-KFZI;FLBeDyQNpNYi+%gWV-SuyKSF'
    'EN!Zk%{5i7B#aP{4IM^H=(%_MGuq7yd^LM1Xo{OsUvhACWGQ`Fj@LFr-@-FoVoh`#88Gp5gkYHC+79PX{_S`>>=iv7?~LaNFREl_'
    'er}+FYoOXNsW$_C`A~u=(^ZHNySAm5bFhbb9kD*4Lcx4GmbC5-26xIt-TE4;5U(I9?QLD}bKqiHmoRw>-HI{Q+|L2O+G}v?Ka}ol'
    'bK1%SnMY(fig5Qp+EPecxDGbM)l1>zkL`gRNM2=`bEJH`ceapM0sM-3TX!{T9V{hgeVw?3SQFZaTNSj-E^xI<M+zlszZ9`sdkl3S'
    '#nax&R!QEW-8Yoj(frds(}Gi(OBRL8k1^iOh<gMB7gSG`HC=fwEuLGW??V_&0tlPNl3J{e%Lja)3vDubK*1b??@<~<OL22A+^)SY'
    'DCY&;+&R*%uBZ}^g+Vr=C5YXKFAtT&8dS76x>qG*v|OKY(IB=X{@JJuEg}COcGoM^E!+ErlSbRxC<0BDwkbNMl`FEq4NX(Znj(L3'
    '4AE;oYh%EQO?J&?pF_Q8d!L0N@LO4;Ljm8tV1h~}GKivQG&q0>oEbe}=~6(YqXat9SACY?_>6YT_6AFb)VoSF=0$FL6-bNuv7tk1'
    ';t$2WTtQQ?Ub-JUTx(>EP@Zj#K101_d*u6ruy&#~5e4Mk;t~?oP8A>0LnLM2S_W<*gNyg8VX_A&Mr-%;r0^@)Q?{oy5Z#i@ND;#<'
    'C^9M)dC`Q;(UnC-#4#OAd!)#O-f+2kHQ9pU9MHY@K=3_=vUeX!5Jgo#lB~3=1bgFbxhrPM*LilE$N(#w3IEfAhtl>whx=%`Fz$2s'
    'PAk14K7<zILYhvwX(36AX<rf9(PH;yVYrwC{<%5OcFDpk!Y$`uA7fnRFSU<pQc)SMg2Do1$m@CGfr6*|*iCFkh|B9ECf1)Alh%j%'
    'u+46G%AD5!n^9lT-<VKgX4+2qLce^no|atfM}&Mujl|A7v-Bp@#)m$WHY4JcA%t@ze{Ua*N=&pL;JP+!zj(CLd>t0ObrE-Ly@cUn'
    '&M~j4v}n1s?OHX{x^t*+ioe>UGtSTubZwWEuoYz~IEovO;Iw$ImZ!>z@5+sOhns#2J1313`yA~qk8fgPRFd-`bnis}>251<cGH@Q'
    'n^Fh`+A%tbsI|AI36IbbV$wW^dRP2)2AkpR5@ka_t!7%L!2?2WDF@CYM)Oc3B`ec0WNTcqgk;*YnD%F|hpTS=RONl`p3+=I0}K}d'
    'l@9J;lb@Zl9Hy>2s;7bii<u-P%{q3%ci<TCb`@7de3~F99#>9aL!Y6GtI$B8CDJbup&)>&B06Azo!nxWbAX?v^P}B|PL&mMtR4Y1'
    '+aOF9mn#lAR6iLvavYoIHVX#>S~k(DZh|P0uJ~mw{+X#hcXNqa8Us06&&YffONg}HBn*dE<qRTlI-5Cz(|R-p;O3Yj6TLmJkM}%<'
    'P+ZEwg-P$<3R_idNwn^hsRCIlXZgzfp7RLp30eq4V9o|ZqVmh<3hy}>W2VK?*GyH3K2Oh8l)EP4LYxAm&2G_a#=Ddaqu7kNU(&w_'
    '#cFFG!nwQ97#)cs8f!9#?;|5=b{hv<?iQ5T8D%hYhNyI}aLxPZ!qVQ0BGdjH=_WL$RX6Aa!{<T(erRjikT3)k$E<TH#jA=7_~Ra&'
    'Rm729NPDl2G41mR*Jr4&14ydMp)7_x_32B@iGnuq;KVMwqBAM3q6#V6i@v*FZ)cK7Kq2qi<~h=R!cVo3&NYGPfx(4}C(F_X$Wkbr'
    'T}8-5-89^1W$UE+t%U7W08IGhOTA+%y%-gZ$;`m&SxG}Q#L_RrI_Y-e@Nu2s<2X}%G^1+4Y}$_IPnVgW(e6TH9Fh`hF-DFVb*h3M'
    '+G|P<J(=R2a1Y}k&Z~e6cyoW%9g6>RnP0xv8>aFgs63kJ0a|KG1(;F_R#dvhx00h6I{K*iu?zvKroAz|VQ51;GaQ3GVXA3%?8;Pg'
    't8!&QUq>6bwyd%{-8o{E-bAi}Z4r$C;L}a0#i^XVp4C=A1HNS{3ZREtiI-?4GN~JrN^w!TVw_7$PwUl)J>yX<8rZp#P_9?09r0LP'
    '+_y|sxhPUj6k<bBNXsI)ECkXF?Q=m3CZ+P>xY4KUn^rj9rd~KrX}`S6Z<$J&JZfEcaip|d(W*xL6p>~n+uUL!Gl^nfow`b0y=U>>'
    'Zt9;}z2|TrA{)lP4v?Jk?JzVl$7_3|Od8#A*r92em|lg<^>MYahtjSWj*KnlwyyiubFdGsFB4wZ6O7c)jb75MVqQvx!8pYn+^lOI'
    '3MaUPy$c;6DI#fG#ci~Li`K|FSosJRUm}bF%PESKz?EK__;FIQh;^wzclvh4X_hlph%s?Lammtoiza-2mTT~sLwp;wb`8VE3RJ90'
    'T_}Vnnjfzgc$B2B)J~U}QBe>q?f5*=E2A~jo?CQ3Bi-Nt+S&rb!kLNI6>X@k#ILel<HS7}TMsSF50e4GJ;z0=Vfxf)yZ>-B@Cx<r'
    'Jg;97>xnp&L_A#`QS47Y4(W_7)|4lbnkv(1&TuF0ruLqLPqPQhIa+uVD%>Ma#@oaxuZw}q%snb**V`(iMh20qpleH5IgO;kGb6H3'
    '0(0gZEImvT2z?5_MNSQ^!09#}kyAU-ov;O^M{Wm2qf@h{?5zxn-tpGbwZFZ~ySUQqIngFn#B6KYoZ)ruLz*92F<I|QyXorf@U>%z'
    'iBDvnp>wE{=6Qv@dDt|i+iEx!b_EwlE65}8t6U=b*Kmhgn22gg_%dm|NRf+Ay?Ie<fBt4qzP-4Q2zv^3YWoCkZ?|Rm&Lo;zO<&z='
    '@yBZvrTSuQi^|yahDLl-&)@C4Y=~f{P0a{64lDM*lq$M*-kQSsrlB1z7^n0s`q?MfSz~ilVXU{JqR%QNpW#0A7ysV=zkk0@H0j~c'
    'LdPSzFinD9TE^&R?7R!Te${dF7p<drEJ1XKcb5?9vq{Qlxb&X;H|n;t3$=MPqV;Y?D~FcEiYO_#WrH3A`hgWlXlT?qhTX&~=x#lP'
    'dmEG26U6QH)%2SqFX!1*LFr^CqgSTI+EvN4M73HbZas(xic~EzMiS6D(p?m#(?7DoA6bAD1KPmhS4hce8LD&!)y$>RCK8aCTsHdu'
    'OR1IH>HbTo_oQ{r#Ed4YP%-dAOkY*4aGuYxQWaRe6#84Bx@cK=3>IBN(I@R6jwD{u-jY@mvE0I>+ECe)d7Vl{@usVPVS0V9s$Zef'
    'E}^nFM4yyv1{&A`N#c&@U=K+vt3G29!R6SXPi>otBMYv9!1K|Yst%)2W>B9y&P%klH(xQHJ_fueE#JHm3{bwX-S_5jqf%nhvd&s0'
    '&eNAkMiE`aX3=6aqI`Uf0%A9Q4s}afG!`#MH?T-bVS-oekefd=Of#B8TO2;?;Zw@mfpw&U-nNPjr!T*Ry0rue;kT%auPq!H*by8b'
    'gBh9?m{s19qwpj^BI=f$)=?CnpXh1Mmcp~J@MkFhp01QJ^dN0G=8&yrEN5JWP8eMIIdU02R1rAs-(zU?<3Sg%vqxutSs;I9$Io;%'
    '-O3RY3}-~$mG-^uf}k;CD5<?&Ij@*uD|<FkUWNp>MbUei<m&w8>7G>4^>DO73XZGZXqC)$83SFNj8<iN%_)qpKPuVPsS429+mpT^'
    '3G0_H_boqiKPw2og7+k+DVW6}a7YZ|+kQ2EHz7uDaPa|ODBEybXwb%f9ufUBoV(}8&<2)h+Eh!+L5PRQ3)RJ@VjvjAnMGEu&W_Y2'
    'Xo9n;f@mf672G+}EkCxf`2rQgJjPBYT_$-2Z71cF>xNeh3K@^QcAyhrM6DvfXoX78H>;nazU4<W{<-z;UaK0($R1&ef_Z_nx}|!O'
    'vp$VbI2tVCq5Lmw5q-wG&e7iTqZar8JL#vOkJ*GZ3TYNi@~%2ll{0B$H?sr*FQg9yNXl9hqwv_y!P3(qAfuGROxz-PL_>rMtmE|C'
    'VE|nq+^Q?vbDfHvJN+q2#b$7E*UtgJN)L?7Od3_TZIVjkx<q3mDqlfqWfZy#QFhEIr6jWqwR6lp8F73b>U~AJPlsxuRRPbcBoXjl'
    'S=^)|s>|T=5Q(@v#<ad20%O;-x6ld>a*-}Fdk%G*4lUyFDvdEJ$%+Z0c|0Q*rv(ek0xV73F%|6x?Jk7Bgc^#)x=4BYygHuXBc;()'
    '@#u9qu_cjtuirj#Ik=nky>tFk#mgXtb=tz*h~CYJWUgOc<2U#y#G40=cQ|H+K(C3|(j|tAN|2U-K-;WPT}L;ic61FF<ro5Xv7W<y'
    'gOAsIe634MTBU4b9f?|ikT#cu-Ry-@YqhvKtZU+c3?1Vh9HjJg4)-lR4goXkywH6|!oi8BHHD(*yKwR-EGv4|I!axbQmomW*H+`y'
    'Q*h$>>v{e>OezK80+g#K+Wd8($YYyp32%5S;?^#u4KrJ8wb3bz<KA%X(hU5;rsy-+`+UQWp>*2cFo!|Ll730M!^}n`0`o76WYKji'
    'sTe|(Jye7CQWYd$_8jeY|ISSWtHMTPVexP>2G=d@R5=~yz+dn#=dNrclv=U8)mG5*S266rgnF}j(p%)#$aK{8@Hp7?h(<5K>P6Y~'
    'QgK~E=<e#BN4uEoyGkq3^APN3sIOYn)oX1j8(pUp)?T*oHRNF$m8aN&GfeEMt9U7&4VnwV&@|}bzHp56)V0R7w`XU?QR%Q+g7nIR'
    '%i}1RT&en!ML*flFWnhP$0T;?nFlU_=eKx=k4gxFA*(Es6s_f}c>R0Vmuq3_&FTqNan?{4?Q?r84lhzT(KzK~_Z;fak@imrsj|Ci'
    'z!RJ7sBdjf*2Ty?@;YIg%xsrY^%0yyVqL3sT_@R2Yu7ys>wSj%NLgQiNO#DFaTZ8x7mQ8M*_gvK!*|03lb$j5(D8KF9>{cKGr29A'
    'UBfxr1EdqRjQV>~1H7z#mEaklr(Gro%zTUB>-N(`t^L$RM+Bjbo8op8S%h=I^qwNE(3`#<l6J{*&6HxBLa{Cgp9r!kTCjO(!JC4&'
    '0#>{@S$S=j*zzyyB!9b$PXGduci&6JSZsNJ8SLe_Xq9u^4w(|lnA#K94bT9P8*iLj&r*dx@aN;O?#n$;Fu)%G!q%#bo}IS1Unr)4'
    '&b8L7^PH4zOk%K#cG{5Wn=q$+j&!>R(q`4>$=Xg_`gA2IC!D{P!nDH+&908&qBXE^HC4Yy6^7s_56!<HNX;wM*Lxt;bo8NCuZkr$'
    't)(`u<Hzp2v04(-ipA~HtCE<CjIx)H_PQ81tN(EP@``ltt)T(cqjN7%>N8?~#u>qKri(-Zs`n^mIk6dxSX!E!GZ&`8+^#<?j8~{{'
    'hBNvRwj=ccFa@d>ZsddATS+Ppm+FOe7^bG5S&(&JqM-VC+5zqy?cP94D@ehs#8}2|1*ejBbaFjk^F*<WX^ig7=8RWFUj(FUR|^sK'
    'rbKfN^>z<5(18`O5*!X_o9aIY)vxKby|*1`AX>(?OT5gWX~1D_D$NEP-{<Fgx(5<C<JM1~#bDJTl$=fDUJ~SC5tX2eeW<Q5`BDX4'
    '`Pa!`5Rlk92fUkT`vk66ekik<9B`@w&~KqP%Skdf8W^8PhpRGDv^fQ%`sb?=D>;Yy6RiHbzaU76d815HvsV=k%!%szEB%IqGa-G3'
    'D%(bxV{40OKaPnivk8o+Kf7anhWoq+`d_b;tnzWbT@bj|m+C2FJSOr|L_M@_^kmBYQwX_tM4AxZEk$T~3aXy>+Mk)9c>nt)9E6c?'
    'QnAi@1|fV*12-LbjV9@cE|G{SY)$A?a8=wF<*A8m?0goX`HYv|p?FTl=?5<XapjEensTLJ*K~qeQTs!go}oH@Kcz5EfMSVO+r}g4'
    '8tpHyGrz*U?(q`oLS;(7x>agkmr}7_EbiwWRw#%SaQhq1TT!)<giw<9wqe4$pH}8uvr-XuvqB)khP$JfuZ)Gp9bWAE!%0icbuekU'
    '=&8)t;T(GME*Ig5bEI%<)Jur;(HSj16gYiQ()3m-?7GjG$V+G$RpC5w7!lLBFf8p&bjF!yU((M|w+`4{IV`0&BhpzIvRFn{S})Nt'
    '${`%g;uP+yVsjov`I^u&K%{ONe~xrR;9SEOBy>tFEnYIDYtkcRRq|;)Y{)>0rP4@=>+TXW7DS4IdCEEA9O_*z0J}=EM;F11i&?~>'
    'Hw4?(qSr6Jz2T^;bJEVyxLYbTM)_n5asJde^osV-sYIt0ZLMe$;^eEEk3Lor)ez?p2nsIdQj03)+;sD0@l@P<5k-rs9Rt3p7TU-%'
    'hR^5b7X4W0M`+2UJ%mI`@lKFDC*Ki%$V&a&qMHbo$i<#R*>5?-cr7_@5<EJ;VlYczOzC~8I3s$1g(AfbS1TbNi>-m^c;iTe|9p<;'
    'zi(<$mJJME9U%~Gu`2d}G@}YD6r9$Tmzj4~Arj>k1sd!+Wf|d?XO+6ofZxs!P$(LxM=Jdz?|LcGbPP68qlwC9%A#c}^LIq@6CU<H'
    'qXu7<QQ~=J{^iE?S#p^7753qV%i!>un4jxI?02G?Rgux?lR~}_Koe2eN-NBji|*@zAHzlde7jo4x)LP<Mh$lIqN9PaW{XoaMikZ1'
    'OIZq@l%>re?22SP@i=H6=TPoTB3T@US0R~csncd4rd|U^q*@+m(<8;9KLMR9ny<_zu{G_9WS^C;KO=obtNML;B^EbuY=$bvjDQ5?'
    'G4GM>WabhXFi4xj35g-@+J*LLJ~&6Zqg5nzmotlr=~PfEu3c!Mpx(vVT(-2u22&<|;6@;|siqi)E@FH3cl`|YZSF_umLU<X4Z78k'
    'fe|sZO2#pTQUmHKDrTzF<x=>Jg-fS`8kr5T{_+a%M-&w`J#h$*RWXy{!e1|EZt>tu%MEAIS5p|hY}PZamYMUzYa{)#1mDnVzyz=W'
    'K2$KLUJrigAF|JMR!rsSfcUR?E)u`9deJpga!@A8``HNY73|TLHvtztmyY^@i|GWBGtk-+vRs^}F~R~U)<3EqHyg~x1iHjk-7f(j'
    'Og%*0kt-0qU$h!bo<Z12VHw1Ymx`-HxJ3lc_=Q`xe!+sP^mNIezub4sDh?xN9=AB5GrlA|{6suDzHHjV2!%BIWi6+VC3rm883zeM'
    'NRaV!xWDe7Zj$+2*{Mbvv|<?H(5~Zt4<j8_Xe59b8OzGo0uj!*(qY83$>dg^^#wm8#&7ONiF-h9<CTSk)i7B~${~>sOXWpOWGB*1'
    '2Jh(3m3OIEmZR;roVWO&3HiHfbMX73Yols!jT9(v`fQ=Aq_5T;?ODPM`_dFIdgW+sI0oaUEBTkVnr~ys$uEyP`m||H6t#`saKp(-'
    '#BQ%rkv`sJYT=>6$(~-SFpyt;{opt06Mw!t5NM+d&@k(u96UimdMqsx<;1elAz>yosDPuLq`!1<YPW(wOr|6F9O~;~WLFw*AYnV3'
    'fB-UHjO$|el+&d3a`>9)yI2Kx0*)&S`XNq>Cj4-V{a2*>*<j;#v+_iUYib`TZdIY2s1~t2m)3={KZ;FLNZA)<a#f<4Qo+Lc94fva'
    'FKIP%pX{76ytvIUPWY<rjXDG-!-bZ6GzP8M2o}z08&otM9V@t;!+k$I%Y9EqtD4qxDLf44XpYlRk8zXN{#J5ZxTxEJibwFn4leKY'
    '1^PK$en0s{Vb3e=DHUQ&!a#FP88=B@tv27d`f<>cE(tjbVOnKR_#3Kx&wD%b=ZE>e7)BY_bxGh1H1_FQ(n=ZGUIb3Kw$Tr##KIy9'
    '%3=7qZ>?R=DE&F$n<RwS`bL+;3;Oq*Fj>-e>sSAe^5a5r?dmZ_JDtHV9M$Ri)Y}l)^ygsTr8bwv+XXL~LD|8bf)QR@7GiUmMs2GC'
    'inti}*``&@hg(5F_gVS<Gg`ST^L6Fj-n74%iQy-4&o}iSRnhbThpNrMg;#i!9%_LmD2frdTs!~r*=~Ah`c_%>8oZTM=^E=hpoA?l'
    ';e;WgxV18`%8=dqc3W?c22W$Q7+CnBPyDY?cWRTwGa8d3VXAWM)Wj2E!nQITsdqXe^LN_LY3k>fHey4-(xbO9-1&3e6l;X8#wD-A'
    '%*76>$z|l8Tu3N5Zy1ayq>8v>&KosU-^9TaN9dvbkb_^59xg?>)=kw+hOEithTh5%kt*+jepMCJEzS}24hxOK-Pp}2HXcxdl;?oq'
    'eOm|2)DbnX;(-%4_Be*0N+k-RC3@X(jZr6V2#6>T?U2okz7mc5Wqo|lkwGZL7y4F*Tint$A=m)&4@Em~DO(C&hD(iA$trJbOO;KS'
    'm+L>#-&eSg9C^3l1$5}=(t4#Ad)XqYnmAzdR)waon@cXPx^~{v7v<4Sdm1bFSr7g*;768h|7w44FJUkJU#gudrN|v~pU@_klq#VD'
    'W9HJ1EFkfSmAbPLpUFBK{b2%6=XmAqf=CQa8z>TOTSoks-jryg_>|=us=`O>_A0M?Cgo%$PLWo$e3UZ#I7G8|k)xrlY7^6EB2!gW'
    '5+^aS8Uz7STiR!_=h}oeH-KTQ&ShU9s!7XqhI6Ew$kE8x-L<tU)p`!vzgdY0>Z-gjA#9K=(?YqLbf^YO*h*_ckwf+U9O`z0wyFKw'
    '#zq4Zaze8)Sz9=D%Il-wQxHLk1j$NIi#6I|Om3$7gB|;4sJBaVB@qEDv0nx~=77IdQ8yJZ?X3>R7q!|-Yq_JpSuf{A+Kucbaca)N'
    'Zii^BvO;AUrWT_YS3_N5HR8Hj|1l=K=X~hg>Wv|ae@O<m6_rW!-_kkMSA`>6l>WGCQkq!eZhCe4%>(ZX=*_rmOE_~>rk?WUp(!-1'
    '7r<~?IY+YZ-ZNq;)*>p)@Q4y4>hnq-%9A`B4&tt%=9`>vuDj~BHSm~k$oH4^OSGqH;U0u&wm^;FBhscS4Bv_!4Hr)2M0ckBN2yb2'
    'XDh7@TSiN`Sx`>T0o~hnW)>7$#68JEb5M*06p*UmspD7`tD7VY$BdNzMZ2sqf{j9b9`+o~e@|8cQ-|p0z-1VelcFeo6lmzJPUNxm'
    '-$ozK_5|t2JA6k|v2=~=mw4Z5jdrJF%35U@PstX!cO8j_tu8>>5ia|f!9xN;_%?3*3>}v$T0rw0?pv+V#$}9Jf47Muq|xlPqCQq&'
    'es<CwtKuE>fhThy6ZdW99ej=S*En}hSx>cw>5f6WxE8rE0Q%m3F|r<mDqc3C8VmJYWo+@M;`Q}}BpGw8Vm;43OrHU7)DQ<I0eT9I'
    'zzMC80*&44fwjAp1hplHAl6P6VWL#gFIM(62=>uTat>7<TK!$K*n!oi{VQ5_oixR&{4SzlQoClM1+-K~G0-&v(b^v4YWCCyeMaMj'
    'Kkp+o5L&v>GRZLth*J8EsD;3Awie4@yOn$eijcr9K6(=-THz}W`@?+KE7F^Zo5kSFpqQXinwEeo6|2q>X4?eBC7^1_q61s7;)^0A'
    'HfGvq`#IEI8%WGKhNzFlEwuo-X9%_LOILa!P=Zg0H(Wi9EYN&4T`!UPEWDN6In=kw#;P|Zk|992y|Ty}*Uwp|H#hLjbY*GNkKUEJ'
    '!xZ~$4Dt(=i-)uys`V?{?c|`V7;jZ)ggwM*z>v!KOEfd+RXG&JIRSCjp>ne?!C1OglBYH1hfAnesJAmh9PN;99>^uoa*3F~iCXSU'
    'M7JohG-pHwy@}*RCn&N4LmKW<syctL$H_)IfLpMF-vME)MdQmbJ@KzvqL@#rsI3++^Sy16I+>Nu@r(}5Ip72QuNZSyI&D0?oY>rG'
    'X>!0jkRw2DapOqSx=NhDobTd=B6J&}iuUYR{%1h@UEwiLzl8MNrMxjvzw!y|^`v?y0E};9SCUCIot4fQY*OxIY89aJL&kbVi}&Fj'
    'D-y4y<@}{kX*lJ?04$`gq#2Y1tG?+H`opJ*{(hksMn|od|NbS^8=a38(_5Ckiipan7rIvUNugFH%Ql21RloF=y8f+jId-WW#3nx6'
    'YzpUK57smT)vZ2~VU|*~3>GI^8dSJBGfvmg-=6qC6x5QDeAGwY^r2x$cn<jW{7f|7V;Oh3ON}VVs+>&ky(%iQJt}4@J&285lTn<$'
    '*e;%|%sj-|{4vs7@3B^1nyh<mE{<8mhm7EF3k?S_;XJJsG~3Hi2ENRVpgdD~lM(574t2kQQm(LGbe54#<V*DKRzwN8?twygq-rBX'
    'f%{<9qE!+_z?x~d9MA9X=`3Ef3?H(q!GVscA@GP3J6E&bcOys=KnEAF#0(FQG{#YtLr4Arj931=%fnV2L~y2!LR2^@Gi`*lvRgP='
    'Ao`8SsF}`b<u!u<o>qtzdYxi5;~eR$qZ?PLVP(-1j^-AfP=aaNJq1}k?PW0me~t83@d<%`0ooe52~JG+{1WNr=r%+k1*ig}!kjjW'
    '&8O>%xeQNJqK`!@RR3m--q;dqa3hGY2|Rkve9xi2S@ABb72ym=wAk`?qgQ5_sx9~hl!gCUDq?KYo25#WP=0Kvykozz&(Ut>%w_J7'
    '4GN(4!<SGsEhc)XpiWDGriHBpkC1`@kN~)#;+)(mg#D~O_ZjM4>3OJHYSSz&vm&4-j4Qa59JYcsFAst4o<_7wx5bG0Eacrc(^lq}'
    'rST{y*^Lqf4q14GE*Ah)>$0F0O)ILM7}g^ZTeZwr*00hhb_RmQN;K^p@U1b|CNT!lYcp}B*%^HWhVNoixz;KSG-4s@m}##_Ru~nr'
    '3}tJfta%P~pX(Bw5c`=)<pTL8gAJ4RsBi%45E!kBPHkwTNGM}V#qW;qY{oO`w3pu|C(+9lA3-HYDN&ns_-3tO=}gIM-(fH@ahM7r'
    'Rhp_Jjf!9cOyHwCM|ztK!kxL~S&I|Mso-yPL<OzUU#_&FDXnA5RKj&%9!xOy8d-I<+jFS*7JGJRK?N!{rY$=CC|<c;xJp^idiFNX'
    'b&V+~>K7+iC5jaUE54Y|(QXz3BB~g4Pk$LJ2rVKdf_NTX#7c}7J#(!Vtc77u%F$ja-_sZ`dKS;2-Yf(V5LIG`QHY5%B3rD;9#%LU'
    '7o#2=LYyfFEW(jqC`wM5{_f>cSm&kjw8L5%lxF={i<}L<wcAB~6a6qJkTnh6os3BY+`Uy&3$n(vF)1aRUjp8CnDD0<7aUXMNZ$?v'
    'uR6uBm-eejO0L{J2{MZmDZ$6$Q2lbKbLizhgZx0EH}Aa^8Ng`-YYmE$V{)DtJX=dk0}&@>z%8HyCqph%e|c_VGa0`E@60(;eD_Jp'
    'Hspf7QDQ)UBiW!g<d{unrz`O*L3Gt<jHC5AwYAqW!Umibk8`kxxiLl_l-hA8ibISLXFLP)#jC||_7F;LxRGmJT83&dav6yEh5bVp'
    '`e(q~+RtKvTWcQib}v*w&m02}THu|Fb4E_K9%7=at&#^$p1UB59GlDW9O}Kf4bLD4#@#3)7I6ueyLJ##5h~ky>NI-TZlM;g<l;-}'
    '+8JfVIEB9UIoeHqe2RLBri2>Ao)h{%%Cu3b7o$I%?1790XE}^eP0gaEf%bpZBZ2gK40T7P%y;CJy6Y<QN|7#!wfGN}Qz31o62D>E'
    'E*ilN@od!4QMoHZ+tr^J<NfZ(>+i&Ixr?iAnmC!QR{hm`iVT|wa|;#*2G?rw40zD(m9P*g<JraKGt#Yu&4}6;#wD<#-SkjN^b$vH'
    'm1j`ltOzd+vxV3;gPAJNN??Xjx#zpH&rlCM6OpiHMYr^-(pK^?NvVWh%Gl^g=@y!@1&KwWk=Ylm@vZf0ooLLnxWQ+@Z@qIpaM_4!'
    'tWupymsw)*$|f{zlAUO>#Klf|PQZIntpy@&6`N2^ZKs8QmFTYsZorGWRvQai06^rO(Hta+IqHnU8~TxL;5tF~wAgGApVod5iWuu0'
    '>h1-J7JDpQ(M@Jnoc68RT)WgdMnfy!fTku>PG~fYR`n|tdR0Z6`Z?5B@1ljB@5m}w*e@D1S(-jX%89EMuV=v|bnoO%<}7Y&g9{8_'
    'uIy&#c8+xOE^^35a(p55K9%)GNINKza0`I~i%^pYhE2@7A}wPChV&u*&fLZNUp`g(ep1yDKPg&u+GeQd;zqVPnQ~DO)vxO?TyRZD'
    'pYlmZ=eRubgcj^MTK=+|hb4Ole&bq&+UdI<^z}z^Chas17s<G(siuvI+Cf!mi=!bmW&JtQ8}8_%gp6F&qEocdkF8~ot)Xz5k^@35'
    'SsXfY(L?8VTPk<CbFeOGe-8G9JFXZQ#cg!BFjq|+G$S>nA8I!8M|6%()fZa?wS-PrL(6Yplf37E4+I*K#Wb?=ZdT!MbV+DC<jhE;'
    'aJTpaHsua`OYLb~PZ~pv2%{sJSk3{zi7B|tM|N90T}AsY6Y-Ull{=_ODMY_TQ&rgmfqcc}n1|+R48x{>PLM2p`wn&l@y$@e6$W*l'
    'lYCrc%hH}`s${OKq|wi-^>=y8;o0HQfcBo&ujdoE&q!}zhoKxHRDe9%msrK|plC#(c&B>C;9sbb>#WNUNQ>68X?ig~49R~6`-bwn'
    'SctaiLi3Qmf#T=@QQF&RIWn|`{RBs2;_ed}&($vPxv5?GtnB+4?dxWvzjmhUJWu%;<2w3yo3=U%2jXLqG94iGorYN;vOv(p41+m_'
    'bENx7)g`8JnI$K~e4x^-IJ8y4(zoAhG786E(aX@Hw6uQB9nm1m+K2WW>Y;^SD*~jWibALUr1y7<NIJAxn<{~csx?}U`juJ+m8-HL'
    'f`Exevg!P6cVA6o#=KNTW7E36R8v)JFdU?_8D&n}nzmVQD$7Y9jWJBUW9}cv4~Ar)p>Ax#qA5@~3NCa+Xi2&(q|ccjNeW+OF8-O='
    '!79O`bJs+qkuD6TpI_r0>@?gZk+;u`bPkpw*VEUb`fy?ODa4zKGN&lB_;t?$0%D-tONtK0bEt2rLy!q0^u{D^rUgQ2gq&}Xb=q1b'
    'Q7O7!?p}JUbV)l@(6h5xNI$EMeun#|!y=T}^VLCLdLPUJ@em0c53Z2<rRU%65Wq%l46*vrM4FKLt0|s0+0)Rjqj97$7h?t4!c=+d'
    'Ti9A)AWtDhi;=h1x>jXCv0ED~a0;kj%!VIKhCTy+n@gzTUvXZp(_)&cjf;~@n)$Upka*gNNhjNla=EyRiAAM*TH5-9oBj~)?X*R8'
    'ECyJ*S5C(_4ATxqX+_M02V!h`zerdQN1LNk6<rMiKf)#AqU#*#hUD}EXr2)kRK=)vYWWF0dL+e=He0BMvwQ>-#GaH=&`0vi<EMn8'
    '(>c_=y@fVmqXf?+2hPUHTDq}g6x!CFm{D69Pn$B0$=c}3q>IiBp;lqaaSru<!(#=qvG-*)(-P7Uw8$CjG5s&NT&voMZElo;1hBvZ'
    'u?o`-{JusxM|-bk+Eu%T;`K>-UW|c>R*KjJH<~N66`^8muPh>876z4Ye76_^X$PKz<p+ynK~5!xph7(9$TQ-cXz;6kt*vZtIQ|Zn'
    'v!xZ#Dk%ug#GrRPuwgj{ysM*Vt(zzykN)j)RzC|KZMcS<+2U-(0eiPm&(6huqFECe3KUg+H|J3PJ&SBeA5d=LBC68317qabPwjR+'
    'v9^}CUirddEMKOInkd>5e{W)uqn^Wk<7Y~`C2ZDt;ULU&EUS;HH8H1B#Zqn(%Uy*bjjm#A8n$WG;sH2EKQEKNa>(ueMX5H3d2zQx'
    'BQuUv01$4gvnpp10k$YO0P@k;&<Bmow`aywpO3x+B1GRLI@3mqTMHpOaSP*wI9ARXGcp{~6VBmSmKtPL(LxgD&wc9uG$>`{bEI1q'
    'VUi-05gI~eN<m117}%7pMS0k*h#pCAmC?9pDA|nhcrGb1Z90d#^%H2Ji@RQeQ8gm`;BiP4Ph(WT3E?rrm{-PIcO_5DpHIm!k}QDq'
    '1ND4``ew0Zan4Wz2_2b0u4XZ4*DA*yt&>s^-OvMXJsWkdMI2tVLK(;3=V&)LXYJNT3S4vhk&$nqnPo=XinwefAx@Q867}YI;?f#X'
    'VYASk{j5>-8S3o<riiXM*Bo2hCoT*Cj3$U|x=`X}uAQ|&wZpB5wizFKKB}77EQIq1dz_FDq7ch4Fjl=Uk!z}gnnL5y88sVl_iWuX'
    'VMfOJ8m4F*zmFN#`9*$*KDPOwBm|!KB1v?K`iw}SpLGNbW`m!&rOt|RF3m7Q|52N8k-*zITzEKE@|E@h>z&d+a%FMU#@I-)pnt(F'
    'y<NfamFQMBjAYUZ<Ai&vDD!DsU*+ZtonMz(hY<W!5T*F8hf!rKDMew0Mw5azw-5m`d<9&te=Ex+6?GNbbEKPDdRRyaIlSXB=U5!('
    'guS&$tQJBHEuwJd^k8CYZF;@BNoVdT3jykM4s|n2hy3XmPl@JCSOmR|MK}nR#Y{J1fd=Xc7uXWRYTAoY$H(2eo<n^*ARc?TP8L$Y'
    'u0mBfaTYmZ!IxTTLe!%wagLNyDBR5z7de>8#*TH4b{h^@@q)k&FLo_}fYPYeKl&Clw9{XLwsqm^Saoy?=99D==7IKy&dpaSk*53U'
    'OD)($#;u}Zk#<>PNKti}iPmvBo}k5CnDFQP7=uDC^u&)*yqV`<PZnZTq}6grk0443oK00vk9-uyi>1sSuXgO(Q?^?7%`KsC(JK8~'
    '>xXmwSHSOwA(rOWtgIhX$|NMvwtkXD(rB#Ou{x|DeVq)k<Nw`vo!M=KqR-(Twl$wjAHQF-U`{YR@1<v{0@;FgLIh||)7~D%jP)@W'
    '%~%3wlff(Z!!d>D&qoi#*IO+mj?k-qdynP!R54Bh3tbeW@3!)!Jp*?=>KQJUN*syaRnS6yZpr=(_3pr;HMu>a2@I0p&POFcct}-K'
    's0ZSx@*oJtiGlKPHVDH+(H;7pe^{2UXg3Fz-5CW?-rzE+1w`bT-axam2)B_e9j<*MrP?D1Ju&z#ly0?r<MW01XQ(#^7OgjB#1glX'
    'kroAtfiY`^XiFD{Vmh~zs-M$pn^a4GDw`x=bS;n`&cPlIMF3Syi>QS8K^sl=RPaKlLD04kD~!SdtKv>M{a#!j?_yA>RaUjffHwyg'
    'l#qR`TPsU>*;;(Lxs34)@?~@v^_*H6hEu1e-KNYx$I5y<$9(2F(!DEbX>n`YbY%a7Q&A}@;G(<eu~^JZvx*n;3ZirP8wvQS9vS2G'
    '-}d|^)ZMOHzde#+NCl7Gw2iq5ag);n)liWd#z_Sf^S~W@AdjosS2<lmc<&JEja7G!5-pj%XjhL?-S)y7Dv1^KH(^zJd-bn9Oa`9N'
    '>EF3Pc(okMJV&~_v5BqBl$+9ozETx8i^_bR^S-Gvj7h`fM$~B4i(RzE4YP0qx<zq459oe|y4_GCpG*4!YpG}jjOb|x^~$kI|9f0E'
    'X$qlIdbz`9wBv<c4fiq6CikC_Zpa&*nwGH@O}J8TB@aPQ98U@^Awvr!ScVA&2=uopg`~=afK`TcIk$7DcjT@2upR%*wAOC@#(P^N'
    'E(8M5Z#PJxh^z~tYu^b7Sa;2Mn?h$u|0UY}Ahi!1wj#d61G{iWeJ{%lj;ZLc$+V`KgbhnK%M^z`%4!}lkMYYAd_&$JGn)xFCZ-%v'
    'F=a+dwSF_?n1V;48O>i>4TK{TuBMTt!qE8ngFTh#2%3)!mDQ>*ZkoPYELppGXnoXSg+$^dvd)nXy%>m|y6W+d^3SvBA@Jv&aN<#;'
    'w^!o2sK3%VT{2oH5SKRSg^q||irr*-kwynk=^H0&n1VY;x@|BYHl_iB_2?#`HP!3r90P}hJUyLH*w@*Pvw~B_vQt|)a`PqPW6z<!'
    'ZZJKGRu-8~%L<X7ij*V=#u!B;lq;D<7Dz=(1Y-f*ud*K(0{h|k;}z+)!IBD8#1TYUhwcR>VHI1gK(1Yqk``LaqUsS-z9kID0A|LA'
    '81LTo%R_zJU{<*Z4=RQwu34p!7HXnn13GK~$g_nDN<#u`5VX;_F|^#0pQGJ2n6~7`s*y#H=|X1IAPP_q8ZKr-rnPnDi-kHY2R^t8'
    'sD3LyWA}It^|rxM%SrUP(Nfy+?bHHW5z`0N3{|IqEAkW*Z6bZwRb*EowZm)a3bW;7u%`{SFe<2NBXfIMFQC!AoO7y~3xnsVg-`3i'
    'te0-(>IpFeFLv0xv*%@hFP3^=!Z4c__2?N+jn!LiGYk`K)&@otkTC<HxLxQrgD`~%Z^GB+9O|K4B8prwmnzr`P}75MJP+~p5=LXl'
    'f6+{97>((ZexggzVzW^M?%Fxv$4KHI|M>TR{pZW&DEL;ha1>IrHEZ7`n$m37hZM`G++Yio3T&)R4+2e^E+RNxX=$$R95H^0_>xEy'
    '!xQe-t73Uylj1&Y&O$_?kzs6`b5Fe381Ap=IpJir;uQTXr`7p}Ks*gqi37L^?P};F7-N}L5gSG7Eve|lXtYG8)~QO4<vLzpnHy_!'
    'j&w_qBIj0%k7gFT%q-ZIR<E>a;1T!-w1xid(jKEhblPT6?khN<w?5CI?zlk2stjre^9vpI@6xlylYO{pH<Uh$Q*34`Y{Z%6(!_Oi'
    'O6Szhp}t87Xmgv*rP%1o#j#&nx+=v?e&Jj_^?zlfVtRSeW2WlRJlfp!mSoS-ZfPs@F;y;_?ON>v30AV~rYAd3QIn}!+Ah0IeW;<I'
    'T_QsW&TSgRpN)b)L%pj2F?*#Ir612^_}u6!u7Mt$05Bp=%KB5>cMHYtNc&S34nsDRlaqK1_L#PuP+8;Nkz*nTztdC&v)BhXyTyEs'
    '=jxFKYq&G9N-0J>5FyVv#yQ~A<bhKSQ_x^ySU#%+7**)OMZrMJC<vem*o&+P+KFJWZUmI7QPpEa_Z;vkmmpxrAox}yHh4DXtdgq#'
    'wHUP4Q`FXI+8tUOS7(430Xd8?43lWTtd+-HvVBB*%_}_xq?s+kaI~pH`T`2*cyZN)t#7x2E>!?hR9H-_)MTDtYUIy@E!Ge~a43Qc'
    'hO;VED}}m3N61yV)6jx$JaQDuHJ4^5z?o|mnvKt)!q=V#=4=9*UbUjGFNSpWv~T=99g|u%Z!W13f~$@@;DH5~u!De}+viBPTw?c}'
    'jdnv(z=S4qrok{HI;dQ=V7h|Esa8ba3`5o{qn59lI7F<{In;YDxm5d<W;g1@XyfHe=rNBzu7fL8@oBNT@2Enk%3fqA*<P}i&<~8}'
    '744o&CX+T=4!OAvoe%*;OAdj_D44IBl7xkXj}l6)VmX2c5iOv!Nn+<v@8cC=^cwUaLRuZ+Vsvm3V?ryOZu6)uwP<bbGYU{Hp=o_T'
    'VRX@r`~$T6E7;@d{<I9M(SVAO?`5+!FNYGuRkY4qOL+J;l>vQRF%G{+>1Y>npz6*6-M9H|%yRX&dk%po2BKAaEX6?&3U8N5Oy|aE'
    '>^p&lNQ-~g`&ieB{CS)GC4T<JM^zt#kvv4SyA7OGEI}deV6~N2OpfEzj?;xzxxhBl(&15ODcYUqRrz%6*j2AF0u9>N2+<ju!9!sh'
    'MtH#5#JG4~7%hZ!5t8hYU-GEosurCC#`n&KsZU3bxf2@T@Qi%hl2}JTNiSAgRM5Q>hGeLu(#)5xNe_qeUO6q!Hv}XYj(2vSb!nF|'
    'N9Xkzws@C%ybhJ}<tAA?c{%AdFw$pms!{@Y_E-9hbf0mqTU&Hi#s#&yGl%Tiv>{L|^nr(_a&cH(+iXiHZR%X;nL)$6?sKTG6!Dsw'
    '-c9+oTsCHrGg>9~j$@lLrJxb8M{wQxZI!D!s3kfS>B=_k9O;%H^A^`lmlUDhTL2_jam}T~Rnm1lhV==WO^b_-!bYRBu8ZiW5ymeM'
    '^`0O181eFg4cfCtOgN(nBpR$Fj7b?Xpj=BgZhlmDHvI+Bs{l07^B+!bU(xRQQ6Mg4RB;$i#Hl9lAu!$%oKj-Kki=k`jc#B^Dj9(#'
    '&W%Mm%Cn2dXQ+35@J7!QcEH-Vg#mTsZ-fr?0S7XftuF46@i!}8P_MR)IGVSJzZY{1_Nb<zb-cMgsFo>F)XSovtMZX)4K)|^V3!u?'
    'a{AaRG|Fg=-_oK*m(n@l_xz|NuaqbTC^XFaPOAKRJa18dWtQk_NpYPU^GcI;jEPB8eNFU|&)e*Kesq3dW{1uiCi3)?b5TuuPoReB'
    'QJwNKgTa%Q@fF(+BZ|}E>^I#x+(Uju5`1g_c7Mrvar+-vFceIB0x_%-pAnD3pvrfHXgLzb%VVEe#yQ}({HUeB^y`K_y-&DdMpIDg'
    'sY=P0Hzy}tg6l?$#!k%kBD;KDBE);2pw^oM*RGfH$G{CUI{@oQYt5_==o9nIT0BW>NI-o#;S;`a-?MP_E0VCzk?x&e{<@X!g7>jm'
    'kFAmxN*&@gj<?qGC6cg^_0UHRxkWA{g<F>k_J@PWSE$<=wW_t=y$W&Zy*g#75tX~N%^dn~7)8LYYNXvBg*F`0?a~^V+6CF2Bi*}0'
    'Y{(rAUtveer)n3PCo2fpV^XOfnxHmWoGl9#sqU<juddiFrZLZ<-t%K#G*+1mp*7nSgu-boz;A}0?~Lg*BE`b^UC9J9jcmok@ur){'
    'Jo4_N?Uq)V_Ekpoe8d{2!Jbn8+IrtK@f0-B8(J3IIux<I4VMlOx4ixw>McL&gIjGPR8d7RBFT%R5X8G9`f|PLgUxiwl5mPKJ@%sw'
    '$%(M-J_mcsk7fD~L!;~}!!d^4?9g^sU0!<dFvQQS)}{*WOjCd^B^7JYeV?@p&jBCsqgWwBu#SV`<(Xq?*Ki$^CAlQjq8JiTvIrTH'
    '#joHjl9h-xjB~ti`ElVzrGg!u)<`z1Z-mMMk_^u1WjZ6QT7ps5WV|(R+{l?T)!tUoJ+G6e{HQ$aHWo@&-%j;p7(az1v-MbRB&fX?'
    '2ks(U*nc4{#cg6<kb?a~H^nR9_xvdS!f>oXu#t`{aW))4s~0Dwy=@|HPaBDK+#*?F5)sy^FD~Bu?D!QDf8I3(RIrVYwPVp)I1p5h'
    'RSFwg|10Be$I1A}m`Z8`UVR;UsD>HW)e>-ybZb}bTzW1vLiUX02rHtd%n^<9gb%JL3yW<lkL93D20~WO8KXB$_I_v~dWCv#R~=iB'
    '&~mb<?ATStm<vy>3j{=znTn;cPFZ7KUFs!X-o{;QV=el@&e3jyB*s_$?hd~%`jK$Uqd~M5I_Nl5-dY%*^Z(c~3suP<@du+1C{o(b'
    'q22^Zu#&{}Mb)3CeL8G9YUdfjaBX3`xCqnV%bdSfPQ)W3bulYTv2o{M4}v5J014d;QIs5K=_(|qZo1e6gAMHfp2lhc{50t_70Y54'
    'Wr&ghZ^Jp@S3wed$S<*1q!0u&RE80`sFA!hlytX4+*Ei^iC<fy3E4R`Q?Yze1vo~!k3+cXm=hOI6NnLoh*y_B3eQb%%`#a{k2cbx'
    'dRBo)5n};~h3j04_WTy_R}2EW+DtA4qZ;2t;EgueU>3h6uJW`1uywr1K(fl8%!1%(rll*y^BgMk=V1yco8a`rJAg*;BQ5y4c(xFT'
    'TbBtrSN*DRN+GK%5v$fzZ<cVgaM2II>J{wU6p)}n6kkz}7k?KPQ8}JUSH>YnhLIl*C9ZN%jL=+ejAR&k_XWUyNW-sacRM{KpRgri'
    'a!Hku&w@|X9HK1ByxQJ%<F!67Ri2Qs1u|o7p)!@!ehzg<1~!TEQK%>Cma1M##<SIqk#U?>>^){tCY4qpRv~_0yBHg8fx<<7pF@3J'
    '@PpxcLH5{DwVKL6Q%@Ag@RiG5WRcg^tGyBQZK{-2-%aZ_um01l?q89fX8SJpP_4D)qJG}SG)=@)g@g$(;TnBPhAXrgyediB986Zm'
    '<n(1@`=L4e74S9%v<CNTty<wSl}y}mMAt3CJN$c8(bQT}?TNMKnYN%quEr^sCj5@hZ}GdG9=?1<<Y=4gP?+3@E(!ND%ISey)+zKR'
    'MlD3pD0VFt&bl1OJN}nf`EI9&yXJ_TtAZL!RQ?D#U7jEv%;q^0gxMB0he67#IFFN#<2Y%ZqdiRK*h+Jkpo~`AOg?brSVUGTzH{_t'
    'ZRDRe{g56<7SCWrLRbKw9skSQ{H6#lQY2)x=mHSU6Uy;go+9;=kqeGxv;~D7J=V9L6IWGKLyMcJhc&-!f$w&DqA;qDKD8x+EBI2O'
    'qDor6(7Zi`z(v}T2G_F93>8}aE|{%aZPEV2K<z7B`QG#h9tTX}<Rye*8W#x4yToE<p^Kj4Dy8?R9jFS<<y0#Pvi0oB914Fv8aTcX'
    'H57On_iD~_bLVhWSxel-YxODLifMF%^lsGuMgQY&)|7Y&Ec|rP|BB?^*^~G`^Kc!D8pP(XZ>-rMSFh4yJ-5hN&{FRYHFU@SiUx%i'
    ')#yKr9=)RZTN7?Z%PtgV{Q@au30?s?2F#+0)8L5ZIaZ>fLb<BAW_YaSloZN2)SLfv-(%Bjy9%~Ek(s+LBs!7gDTvLbp~A^^Y`z*x'
    'LLHtQZrAmDt#hyk9S^$&JqJBlJE4H%#F1DNnZ6p7{=?Gh5Y`u)Y3LzWm0B}Q=#k=7&jG(qw^n97MRf6b)?+aG;8@~rQZDsldlqx_'
    'ju|l}6U*^P+$sflA+4Fuk;+|Sz-NTRXlg{%4KdGN##9E=o{p1D%mRUca#fQe9VHe8>WZM$G1NWx4^OK!4#LcDpeMA*#~TX~2GoNf'
    'F^ctKEc#~=7O!oGE)*?zB#w9vbwgLZh9uO@;f*t~rp0q<KcfIOl>RSGE$v^SDdvwyR@$_^bgw6`J)RcgbyWQ21!jF8OkX+T2sn>d'
    'R5U!DwJi)At=Vh<WC>~BPj+Zy3#ljlU3IK^4wY^l07>8%$vABl!EP<$NRO1rYg!30y{wg|Medarwen&c`VWc2I&P&(JBNBdbxBNY'
    '>2=K*kw_IgYY}E*RnV@fsx%P!)-HFu?S<Vt($jQ23bTZGj&?tlR$dDqSaBGPtX1}lGKUzH2$+^0hcZf3g$D7;sb}W^)baeq>~#+H'
    'ervY}Jy%`t>_WZD=3=k5gBL}NCPV9ZgovfMjYpi@hUrYlbi!Kh80-mN4Q(sEo+3)J(Ussdbyj@uJ#Bgxs}sHG)DU)}y+@DP%H{93'
    'm;d2R=@sy+piE^B#nW&wm`uk=DMuzIF<hr-6Dcj>aSlF|#q`!i&T@f~HaqPT9JYpsvL7Yv@BjSwzy9``kC_YqL}4hw9l?-}dxt2k'
    'a1%nk!Z@PZT*?&O()5c&h)qs<vHh7ze~D%P=xzMhAN!yG{MT!!I|f>$HX8aBe^ji(^!6BC$*_1|IMHlai3QF)8Yi5peG&DmU*g>?'
    'Z`nc%r6#?;GPu4{v9wVMYgQ{hxG{v|t}`fMW!gg)K9xA!AY3`mq5MtwYJ2Ye^p=*ggdWFZT)<_d>Y+n{g~tP5b-#*Go2fotx1l}O'
    '-y+>)S2zILy@9b+tGsB-W`0_5$#M6cnYb`GfD6beZ}!cRt1nn1W9V+qp#)C<=b!)h*VhkLFs~TgkEP3#vLh>l38u(917UPvBK1|-'
    'eFICju*64Etc)B8odc#n{?C8@>vaxS^i~>3BHNXjm&y}$f35F0tiw83P)->)FPuFx7x${n(c*izA3KP?gvx)cfBau<>3{rv{o}8P'
    'iyU?se2W+qS0b?<e|Y9G8Dho0G$7Vg#F7@B8iAubXK4~q7VwV|9e+M{+Sfw~m0H?TlfO(WjJqtqV-%j7`f7BaEH+o|`d`D$Lidb}'
    '1=KywvuE~~P+w2|gi*YZTX*_lj1SHn1l0QC!UuzAu60GHy72c$f4%nTHD94@)9hon@0UpK&I7N*Z{-K4vWQ85olIY5VNSe;M5OY*'
    '0O+C*5O=*@;2LfU;k14Z<!_lv)u?SZw$_}<DKq&XWH`3)n-8=#RMF6iAtxSRS&u37i?TKCWi_21%f4qt?9_4=Pik2S5TisIx{N^1'
    'cI;!3bRm5N+39N6K8v}FW^f##{PBo@zr?!tW{b8CrCBFf(6j{UnXxLOAyo_8DtR`ijH_A#3r6d8>a&jIm1;`#=TNt=B{Heq88B9{'
    'sO9Y<92b}h#5Ywu*{hi8jdna;3YZvm;@CqiHMBGjq1^i$tVmWc+`DOr-k1O7!lKS@<Qahg3{+#bldr)~cg1fet3=yr&av*}Hv+mf'
    '(ZQo15rdNWxSWC*x~vml7*RVFXt7@F(4<C*Gf&m;o{{J~hq}E%zxB6@?+69J)zJ|YT@mUOaxxg=2*?Rn3xo^lwoKda5|%G0RGAi@'
    'tC#1`_sWbC`2ub@fhA=pGlZ@k9*V2bGhjt6r=D8BLgUmJciY))aF^zIo99@!N~!mrRkCtGxf3H3u_I@MIdJMyO5lLmF~Z-pCXm@G'
    'T8~4EF!$>>Jcsi4mNhs6x5CU@cHsc85-kpr^q5TWtL#r^XNRR>N01~UqIZeGr8Ltalzq#%RoRS78iNw9;8IJ*pueL};uF(Qg>y>V'
    't*;&1UOkKOTy;zTUAQfuL*2zX0vcVxE~a4w)i4|3kT#QrH>@=wDG<`uiWlfnu1A%M!8_-&f6f<yKktVQdYHCMMjeDCCxoQBu1KO@'
    'zQ@L%%Q;8XDY-A6GeD~SH48>wJV(0it0}@eGFp53=qZ$pn+SK&UjNyN(rK@8)7Q8`DoCJIBMyeq-%=K|=TILD@WO|GK|?Eo%7H7x'
    'h1$B1|KgSjUg?Rhq#Q2w1vFDDXYPJ?m&86RH<Eds<M}`SCSv`vVhzEmNG60D^%Ytd#PC~zEdxK*7;M!z&e+BxVA}iTo>g&R7?1Py'
    'UqaoygUWSr)Pfb9&JYlBT0DuiSi;0(O~`a%_)Q<XkerIZ3_v`Z8C#6!Q0b5VTL01h-)lUuLy)KaF!P442wu{}Zo3klRiw_nz(kC2'
    '3+4x$M`*iK2CaKM7n8`JZ+K=i8;Df7@|)K1LRd$e*^56cmIbr+u}>~;DT=h`*WGZ97S)K4^Oavh-IUQyh)OsZvK1e>mRNoYQwMas'
    'imHBb0X6;}tf(>veyDR~FF361vHCfZ`wDiQN9!~q5r<etN36)J3W{85?ZYWakkbfuSGpBMQo4cSsr2Mt(>c^_2~K5c?H`d~CDDb@'
    'lNj>|9EvJc(0s3Q3E5g9pima8wwy!d0^j@n%Tt9v{;^&g3&o&aFu@k%*e&FM2l4DXI+YHbeF6;(6M1UaP_Wq5kCg)Aef{yo>r1Hg'
    '$N&4!fBeU5!W~l?`lp53m6J^2hB+=_7c^usA*gO%{x{cI1R_U*Z6Xv~4E6_l@(Pu&P=EZ@K3*cOOANSlyp%(+3k5kAz~wyQKyf0K'
    '3#HE~(r;EkiB0u{d4PNlRz8CH7pleqLyXu&#$9QV$|4R1^+0$+Ey<&b&h^6_A&8j-?FM?fK#0Ets~^F_tM(hGRgCntH_0W?MdG}f'
    'Zt_;T7{mqI8j^UIi<Jt#pqntL=wNxS{fR%{3Ub~0$Cwx8=OQ@cNfi=mxCJo)%eAInENZe_7z+{SAyAkm${N<6Lxn&7>)-$S?8@mJ'
    'r5fx(Ocj2~TL`dS({g#MhG?f>-YjLXRx$MRUO5-N&AEO^8Lv?9Gy9fd@}|_3n2qkkAy(HDqc5Tn99~$lV=>I>IJ+^0L-Tz()D7`}'
    'bB=bK*=LHq;C2)$4FCe0CNET7vmksioTLX7Cb_^-^3Y2t;<4O(du@c?&!O_Sk=R-Ty~|3ZVp9Sd9c@+0=HiMwC^=%LivPqGhTB3@'
    'jRw(xN8B$T>|tg<(H1zH9;+fFD8zKx#tLmz{5+J0Llk7!k{<{`(Y`i{a%V?nZq#$Y+swWZu^yl`8^kNSR^L|gK&W&G?qn^2fMNkV'
    'F>~;7jmSh}AhK|ZbENw`2!g(JY12a@8m#oIpP0Na0Ye=nSg$PTwm2+9m<(2S+t3O1dpjG>p>C(x4v8pHRzY7!6TCi3tc63w>wHw1'
    'NmL01p_CHm+z2;f!y1Gg^=|he)P+MoE2Zb+!iszdPh9#d7z0LO-OiD$pp$B_-NOiksvgjfpO~~)4ilmZIh`Zj(ni35MBfIxG=Vhk'
    '>kMvYLM@`jboOVFN5Oi$L`u1?59y%HR`_ihe-8D&muI`&z8YYP83C;m1aQN$xnkKg8O#ebrNCNflN!?`icqT<`<$cQ_VUb8FW)A_'
    'hSBK8u0i-YP?3?}YS`;F@v)4bnCPuwq1X{FeyXsgoI}0u<$}Z)Q=$3~NQ8Qr)ha!3DQUQRLI7U>)YB;A_LA&iU`Ss=q~e!g<&S>}'
    '+PuzB7-vUzVB@GQG`%WEUuMwx)|HHho*OCLh&1J_){2sQW&BA$M*L-QJmd}W(U77QIL9FwwIVUH7+hnEMZIHj{@LiW+dc@FiaH0}'
    'ahr(XZnGZ)-tvYZC}+chQu;ph`*5-BkV>nIhe-x;H&Eh^LWxUBlk?@m{;<#foL?f{^9GNU5Q3R#04brPt^+9&&%zWlD<2D#Ty~wN'
    'jLfw}qON8nzn|Y?=FbQ0{d&}^njh&woRvW?bV;-lwl6}t9O7_^qGz;}fA3+;2mouvromKaKZo+~Ep;j=SccKoQLID$4T(m2=xVkU'
    'dwoGuF&$<?PjJB~AeSnwSU-P>cB4cTd54UHsB{(hEIqY!jm2#-mpo|IOQJ1ads*8|XhaLYMuk?{oIjkdy+XY;O<^rmiUpDtPfv;%'
    'k4SVG2rnW`G>1b{UK~X<Ls-hFge5J_%+XYf=V1BCJV!9Y;Ifh`E#fpQ<)RJ6v^U3K;%3Rt9M;ZsIxtB#lgI@|_RIbfu-w#>Ycq*6'
    '&?N|CM7Eq>sc?^APHafb=&QNDl>Qm<;xY#kQC2ZR9r>5FSnp1;Sj%{YFnWJ+W=^GpegVB*6|W+yx>Q6n!a*r@V|?UzKow0dUa9*j'
    'l%*z{KV>og=kG7?i`tZ7dq!%K;Q?g(gyW~GSW2GxnbjkgUnT>CL|iBG5BT`x=<_+!Z7+{eRf~!~3MNOrr!bVH7Sdi(fY^6#;(O*q'
    'n=vf<ZBSgZag(hc+lsz~`dXNAj?pVjqdA&=v<j?hMi5qy!f$aPzV0zt6dKMA`j-*#zT_q88b3$!ppE(R9uhNAk;jm)aa5xMl8A%H'
    '9LI*-0AyyR(=;judm36HRm+-a+T)<|mr&u4|6c#`60h%Q<<slMIR?kp==fFC#h6U8NMUL9J5#2uK@iJbb3-#hM^`yVinqg1F@Yqo'
    '*RcCZbQeU(Y;IGfqiT=&R1v_rJT>Mvc@8C$tarN@pni1f`w}bN3gu|zYO7b(#E7(YmRK!#I%L(1ZZHwE!H*bBGkWfXFqlZQ)sAps'
    '{IV?WI)19Ls!_$2P?%RAK2G}1bL7b^<~R<Ux8#@$-ShxyV=eJO(*+pKIaIkH4(U01&kivZRVU+(uuBuF;cQ-sLT?gFg-a=AUFXe-'
    '{uBg~5CLh=?~wXvza0+wb@8qQTvj>cqC_YfZ-JR$Ug)=jd>Q&vIq^+-7t6HV96M#4L)kyp{Eydxa&F`D-zJT!Kqk(Yl^D4;bkWfn'
    '?zsS-4qrn=^CR|Hj7l%zUV9F8JLPRbUmBg7i6~(gmJ%lOJ9AnX<JhQ~>RE+|^Jp8=W!%J-vvH90Oiw;TdA8Qq^UxLb)`vq2BBxz@'
    'b1Dz;eoGUFR-mA?C(begZI-r<;JlEJ5vVuMmkpocuATgG-TT*m78g>bomVS>P1y}vA8nx##B61yArd66w{ZeT$VY3J-Js;T($2rc'
    'yEWC*IxgPW7Bjmb8fYU8vH))V1}po<#DXBspp|uV+_%MDg!2%|J%>v7)KM`p(wmFB<|cIO13WHW1-itrub$&#F%C00CrpnQ_=>|c'
    'JDv|XK4axS{?-2TzhC^Tp|@|_l^2Vs<HfA33QI>2sA6a?+A1E-fS+9<bHK=LW<)6E9IAXNC;>Hy(Zp@^SnfJV(+)~5c(j6dDPk$O'
    'H94gz)GC!bcMM8ndh)#EK1Zte#KF~EqdOA~+%@&z#80gDnks;{YiN16gq~|$f^8xvF5^lO8^VlAlaIj|ZTjn${H;fX0}h5;y%+7#'
    '_fGW2i5n-UtdGwY$}72vz!V#>?BN`meyJiZ8_hV!yN^A40oX(bAo6u038G!4aM>z0hj@Y+TI2!6a1rv@GBP@YRz+2o{V44CCDbi@'
    'xT5{6U(*Q1uInGEZ~>v@Y8mu*S-j7t!Hh)4y*hCv2jU0XdwUM$zjtnE3HmXyUu7Cagtk|KfGi9(upJs3Guz$A<;bE1X>eu1wNw~r'
    'wI5dFD`5EJZ~y$Cf4uI?mB%>(Wd=r26xTz}#FYu_Hma6}?G>$<GAA4OhV+DWrCY;l`J6-DQb*iciUMpg*Q_OpuAFC_x`{yGbQiR{'
    '(=`vuN!~_UR3V$nbZm%9oI~AHM-~Ygo+k3u8R$ok*gAx$nEK~fJ>Y?<|AsbsY@uz1K$CZdT4p}Ss$Ww_Mz}9ql|Uhn-Sp<1nZcnu'
    '?VaEvP8~SHTGmORfvAVYylioL%*O^!y$}9;E6(~c%Z!YhkY(sGGs@aM=9_v~$ikX}Q=}e-DKT?-^@vsK_vvO<cMfI$7=K&;=dU$b'
    'ladWG>e|d$9txOoBwA2aNlLig3|!L$)EolBW@7>iWiZi-joNc8_Yv!B(F~m)WMzuN`DDUGNoBr7^vIdj)BnX-iQ~ppTSIKV2zX>#'
    '17?puz~5KETPv0c<fPh^c!X`ZI?rt<@kzb6Ue_!PGOAi*E5|?(b0tdK$m9=W>MzgshJW?<MJ0>OX_SKC%dnaMahL!JJ_dII{~S3x'
    '(qD|bVnezHVc+9peN*GSE_4NQ?9j7q4%K}3s*APv-kNh(Pa((?Y)7}C(l6_fVSxhv1Or~7+--T#BQG|dwpTKY800!SZKkM8)>0F|'
    '7w;5$Yy)PbZOC|&pbldmvp;r>eu?G3FAr5l=L2er(=TNn4APk_Qqstx$ria&y8l#6wF`t0EyrWxNM^X=?K}s(Ef40<8FW@=(#Ky|'
    '@decY*DD>~Kx^z}BPZOdXDXJs9B?6!r|{M?=TPyjH_9RFi8!^>B9F{5FFMv~?DAUO!r7rS7auxWV!4Pt3s`Zql1n}<MfaXPN^M#j'
    'dMS8?6m*0HJCj(JmIF4a73F_r`enJHNZu)n#jcIuoictnhq`Bv<Q(IwrB*zD5O}NXCUO00l|FDBMj~9BxSHj%5ZjyxO^f^jhUYof'
    'L-wfp+qA?72Tp?RQ;ZLl6?BLltU+j8sA?KSWiU62Zu==#q30E+8oxZ;?EqaESKoar+g2x<T#=Hj*tnowfM1B=tnWI}!;TAcs93T1'
    '?OHs~TG?Mhg?k<2>Om}lxr&ALbwTrW?V!qtUBKQrq!bY9bg9sX=px%$zg6h|ls)`=(+xK=J0X3Rl^eJ40C#)>^_~{FOWwRJbncpH'
    'wK(;}ir9!{s}cm4&!OIm%fuyGn3v8IBycK9D&oeXg2EpYs%8=wWDVsX?+`B$BCUoQni0>j9+ro1WqVPpgbTgNdTVnQl5Dd|R#p&M'
    '%QY)8Vhwj$H%;pn?W<@2xqc3KTOKJe$}b)^^EDjfqBa7S*Yu+5X*jMGDcjnAf(!xxiIMFjqPSu3{v0a2bvp_jDPF+_N3bk&%dNDm'
    'Y~|xpWy~9`24yQw!WeGGB6V(bFq&Pb>=E9Uhtf`ChSdbElQG=H3UUwSCOegunBpsfp28htm3{fNUJd(gJGzkaIn;f5bi4$dXr-?>'
    '@2OBty;F-kQVv>%&1g;1wADtUnZ@Hh7x;d{TCMwYtcT^nOv4)e!!SByMRoOCAhpaSbyd|;7LM294rX-1j@r-M!cFp7I|saH5A-;a'
    'NYN$1IrPICrU5Mp?s|)<w4*x#RpiRZebHa5<)Rm?ZyoDAhq^Bhg9#4=fmtOlZcsp^N*;y6EHJ-(@FR%OTvF$SULzr&in{fF7IyqA'
    'R(xL`TZ=-3WpZ~c-c`i2s4y8AoH-=YLs!(tc~lV=#V`8Z=qYZ3e&<m4<*|ivn<`VgngE3ol|V|u7S?O)ig87iG=q-z6cmaB|1G2S'
    'Um&7BjdQGr<$)tX6g}y-3T@*vBo2c~w9Dc#4uK&QGyG0V=>=c-g{YFCxrm@p@;Tsrd5~odKip3oRMKv$h_on)eCdJHLcCxy$~saJ'
    '=+d`jT-`LLTCF*Ux-X9@R-QyzQr3nt^sU<xS7|t32`L7X>jc8#wP>-x>e#*^jHB8Xe!w1yKi`?lWUg4-Odv<lLvTV|z3ggj<3Yk`'
    '*I0nL&OA&*mN4~FMo8BgoIi)MUmKYy!754lGOl2nG^4T~7B+mQAPasOdcu}5g)qU#roXIaOXJ=1rTu59Thm$dgElsy0ZX@a&i&G3'
    '72u~80N}$s{GbIp3yqhYa@2ZJX~X?|JXRG)6N33BIqr>P7)i_C>ytTVn1`~tt4LnavtbZ9qLTwOZp`I`MH^D%-p!pO!6N>#-0SwY'
    'GTDekDK3B4F@To*E~(XCoa(2t)YLCBUBBc>0#bvfYGEMj7|yZW73+0T8kZBUbqta^6dk-E^h`n_!Y~6Jjp#5P^!hD4m&6=-BMYHG'
    'as2XFVi5{8USBI$`g`?w%^?zyrU1bhT78igBZ0;|J##QAU=3BH5~uKK0P0US+c{YH+9GH~uLQ~(83LcYo<dDyU!9?gb5{X+N0Q<W'
    'M8$Jn*QvweysXq{&Y|KTfBWZuf7+=iN2JVkhqz;<H<>Kl@KNL#&e)FY1KR*~m1;4~STU%WOxo!mLWxrI=i4T3suA8;!IiFG9!0a#'
    'NkSWKAH<4UTuQ~vKI+LCmnzdR?toZjeH>)|66$N?sKqnaRFy8D1($5bk$po{g+D{m&q~_0S}elB^n53VXcJ?_jOmnLBHbHDwLKXc'
    ';i0rochn2jhnP@W%)L3t>|5-C`)7O<jkEL%E-uf);}r9kQ2y;aR&<!39+7@xa1C`=&v>j#y%R2r(Q6xPz0jtp*O)R|Yr?B4KKW74'
    '?Mtxm^;imd>rr~OQx(x64TP5B#MRZI0G8;dRB|Ov0Is>^LFUBRMBDE#&lNwq9{&nPex=Jc8}E9@!!IhfGg|J<YKw?y8wf06G*Mz-'
    'xOvcl%RQ&fKdcPLpO2S#>*t($`Km<-!CyT$onB4BB+;V~un1C)YC|Z8wv@?&(c_78?wAqew&!5s-l?iBIve+*wXKTOd=M?ybB<uJ'
    'U1RDj!`JQQo275qN9O`&WE+$^`#D(rTDXkT!WM`?&7Ol#zdXXZf*1N!yT-D$zX!ca2t5d-6?!6e#;U}+#~~kQJbyl$egF8MSB6rx'
    '$D=Oudn*L>SV+)|^Lxbm9Wnw{IB*H(Z;lWxM*~xTok&}J3>NtFKKEd!-j2XuwCEahajAO2fuu-;3cMhGOtB0lXM;fH<+&Y2pe-%v'
    'stM;vcY8*MH-N3810$I==|@VJsadL-@lY#jNo#%(CS@+cr%PqUGC`8YIEQj?9s3J$4AGum(DV$pDd};mOhbFcbxbR#XnjU50jeKL'
    'h&Z`bk;1vRIRvx!H~9Y-b}l`Z<;ao#NyGPJ+kgZu1g&PD;1e^O5zs9G(n9}z>|>!a<J@4L5)j?3%B=8v&mrB-NO!ZK)W>*+n4Y+O'
    'W6`U=2)$WcV}&yu{pNOzUNF9+Z@O)v!meDbG~?eRJts$&C>?T)Az=VO%P*D(6S+OIAuMZ6RjkDYy;!7bS!BpG;9m2ajr=pz=M&UB'
    '4#@sHdIVhbK^WAd&S-6(%pnN8Xo-vXFlwU*OEVn`c9^S#^%BfIpCCS?0r6|qj)`p$1E_AzsEV(o-c%sV8O!k_bsI$iwM4d%aTU#-'
    'S4{XN(sK<q#=n!;q-_G4If}nl=0XbwNQQnCBXm0wkX>MnYqBv%L(^Z&Grx!Wc!I826p&Qqr|J{xa819XBT}wHl^XIkM}&Zq4<bde'
    'rD$QGi!;i7Wki0yBX}R9I2Olt%^T%EfoNgBnqcI5cG^yYiz1HgkDCHY_0UQ}PO;v#p}&OsTKs9@Mpr?rEQu2<{Z{4EjeV742E14d'
    'hVfxoM(a*kx@o@&wAosEGxwL3`1wpt0_HvlE{jFQGP4%B;UakHYbI+J1F{tuEUXq#(X@sXn3>QOD|huh(qmZwV)fzlD3D*)a<p#J'
    'upgY3p}?Ouco0YoPUO#U%PmT%P0`OCQk~{K)C1AjO3}vvAX0)I&8<}cjgH?rv<A=ZnyMoXlvZ0%_)$+$@JHArdix&gp*MpsPl~XO'
    'C`vvBC+HYiV#Y#D`sk!pK)2fnfuY^0gf7nKiZFM)3gSAG`T65j{qvV&HT^=SmC*fJ96q5PPJhi}V#?bz*Mu1e*K4zFCKT4JVV)VW'
    'd(YCBQ1-{a{A$Fibdc+nCnY;()lJt%t!p*(53D!?Mw}v*UC&lfB#7_*;V2An3MIaWazFm{XCu}&7`1z4qqMeg<`_mfw{R>N^~`Kj'
    '67~y|rD&{(F*inOPQAs|++CpgOC<l}pW5I5@#m!mX69!mg?l<idGHYyl*KRA?J$A}U1qk?7||>dt;!Z&N%fmKs`pUg$KSpTm|<cg'
    'GVRVSXjy2492qRy$b{7tS;;CfOu`VNzNOa8LYxJgn{MAj<sX0h&;R&&kZiCmu4lYf+)l;FcW{)x<Q^8MVt+<d+;R05_g^;CLP~ca'
    '>Es%!@bhf}#%kQegbvBno-O8Z`fWX;seqI`Q@HE2xH~08(J!UJ1#~kaueHC2vOoUq-~aJbl2aT<d<s8LeP}v02Lh6~|Afs7u`|*Q'
    's~m-R&rtF`KCepaoa%-5Q2y(?!rvnJwP2vC`2lfth8itKVoFbfEuDKe=3|=D!+Cxq1p0i-{Hq5TSb;xf6p)4B6xt<9y~*_EbBH!U'
    '6GLDR508OTfHH*sNYS&%!rWc(bG%1NKmO%cQv*Y5%CfbVAfCI8$F->)6=de<#T$a{B7Pp7zXpyUf)^X@;iv`W-b3Xd|F+uSzl00O'
    '>$@%Jm6C9^AB|>iP7;(Y1V~*GuphW+=g!v@I@3Sq6k?&oZr;O{AOHK`f1Z~x-c0wC*E>)lkCkJYZpHso(P9uU(pMCPXh9&i;2}J5'
    '8><HY^E>sihM({Cepy;vT2BFeRH{UEg)Tp*R~JpA^E*XA=)|3fOv&U~>0)Bq74M<G)_c7khA4;9DpTKPBn*^tPpEE)*ePICRUY~y'
    ';Y<wgqVh)0f{nB(nfFNUD=F5$p!DWk9U>p2^7K$XCP^q8(g3Rzq`FAqH!IU@sh1b^vN*djfAOXKS2kC1FVfnrjHPm^3n;@pOsp5F'
    '6b^kv1~9%`E{|C~qi%Y>H3l>1wO(1v&%O1^&(Uk6wF(ryEq%gOiM*o$$V!OfBbl>T&^1!(%yfv>Ra9r<c#mhlHz`HDGxTw{V<l?6'
    '4~_y=Pg*;UHlB*uL?h=>C>DR_t?6H2uI@LP<5xg;j?+FG*|DKtXrsm4tmW`YY+MATsaPBAq|wh46eveI4bKM05vc%2`Kx$O#S%o6'
    'SZ5*&Dz+F?8KyOrF>1m7?u^cBy>M*8>B89A>wD@Sql$kA@xNk)uhKc_7wT(iEr?h#2DoVs#M^dv{Zd3E8B-Nw^<vDSEBY3DtaJlM'
    'xBlY2#mA9QS)p;ii$vy3J1Y^{O05x&6B>)0CIc4HZ*QIB!L8J>xy;ZrxTZzx__;61I6Z2xr34ak5<FCLbh}zdM%LCAme*2Ml3d-3'
    'Qrc+Szy)uJto??L|BCmiBoegEfXWfU2o)HoZ=mv}g-``V3|i7$I}ZgNJ_p1)naDkAtMxt9rA1FWC^RiOaOl7>Tlk_*yH)B@AUGo_'
    'OS@hPQe_6+U1N}x)gK6r{3dDr4EQ)q*4kYRLHS)dWyoF`e#V1s(k4S?VNxv&!4houVqlgtHSyQLxw(H26~E4#D*<K<VH0jsX*8QT'
    '%}}sxX4$9bcX1ccMO$byQsLA)F5<Qgp`E{2A^AyO2WV+fs(M9y9}H;p*)vm?8NnWgM{?h|mULxOt&`Z%iK(80<@aFa>&jn#<1x;#'
    'kh0>^#!d~%WrlJ0ILDG=#0#;-h(t%z-awctF+4rnJ(TC?8>LJMOVkLfgZM0~OwWEkt{O-Q7j}iVFYSUOVvc#tg$Bp+Ccj5|cEHXV'
    'wneILAukXNZ4{ZRiD=K>j6LqA|G$Y&my}l&e8g<)%v!Ga9?E?!X8MpxpkCQqkbMCIgy^-9rxv#GVsdmk2udybWVJKI)P}G}8w~3<'
    'cmGy_pYQ4vUS%B-s;12&POkOL^>jw37hQ0reLyaa1st&|tQC5grZXeh??*MiLVd*@s#RU6tP8Ji`fNmw1O#jlnjW=?fR$Zap3uk2'
    'sgM=)9+b5#F1@UIkMyAAu^|~QmJe^GAr93+<5W(nisQ<hyNXhV<1nEIsS*(Mp2VSs2QI#c`nY7EyDK4jotgHh+aQQ91mAF>oGBQe'
    '(lDUlOut@Yc)<EZ*U#2USueppg?jYRdo8$qXh{p2X-nyUcLZe+4bcWR>vUDR+Gh{BpS~gF+=WP*jqjnpzO0>46`BE6DzQ0sSJWeH'
    'jq_wZIV}#<DwHN#P$FCc8_HXjNhVzH{vy)jWoaQ~!KZWt>jbFjm88|K)1?%d2&XAkSz~p~K8@I5r3Y1%DM8NPLw&p~J#*~fm1Nz-'
    '!?$g6k;;k~+0ys5g}%b&&lo3Hz8y_MbTXQr>Aq*C$j=`;>u;*bzs?&3GhM4CVajJCckN0DjFRa+E;J5sDg)W*FA8D^`&b4Ax)lXL'
    'b@x4*{Yosk->STReKFCYDQaX*@;J*?i^irXR~`MxFGgpYMNC(VP@JjPc)yqY70P`*+UP>l%5{1gs>y>s47&6AT?1qtF&sbrh=OO>'
    '-c!Mr@PM~S0p3qRe}(d24*_tY6hc4tt9pER70o{cE>*zd@v#z#-NQ32AO@3E4hk=FYSU|RzK04w{u!L{>wV=VPF}<o?L3X}$UE=O'
    'yn#zNc;QN*E#VE#m1(s^pMwxiJ~(`t_i#}}_LtO5MIF>>p;wwFErJIIrxxR*bDjGd&jq2lSfL?0^*B^1&m0l+*zci4Vt-X*m0p`s'
    'jC3oV9tO^faAC&@X@<yQguXS-=0#Z&V|V4K$Tnp7-MxpZKmO^z*T1%Z{GauYpL4xhXQuljN!-!Obxb|(DdM`6ZjHr5KuB1tW~JOX'
    '2(T)h8K=?t8*rHT`BuGp6XM+T-`Ug#CP_&P+pdkfiREQ>#PVt!#sma)3)aedQ*<xi=ZL<9Qu$wh|IeQ%%6QK};xIREg+ZE1&n@@Z'
    'rJ16v*pB0J#s!Eui%5rTZzxRE@gB;3L-Rv#XeX89Za|^5`9%RwUz69jQT7sKY_)qq8Wpp_e2yttC+ctY@Ei8<Gv1>KDrSFt7iML~'
    '7kBokRBMdFa15Xv7?JFo`fjs`mMiZjR2|&Z(o&vz4;8+nd8f_1V3b0!_<xtRmGw~Fq>_y?TaHPesnh8zWSXY%ut<wPNMZiPYl~k8'
    'ZsN8=s1adMS7<clfWI${d3|H%3sEGYC=}VWHXRBK79s=P(4u?~^$^5hDp-`n2!ySw)wPw;he)(bivhOOwIus-$<9$^ND!#gI<LPO'
    'k#7HsH<rItXKW*w8`~b=No`-%M~kIw><zacB*0qB_*x_!qb>H&GzAO+EHnOMEk4F=#tJcDYH8BsTa1VxYKqkz0SB(qoT*1jEGuhh'
    'z0A!>dfjcMHsfn3YkvH?Tbne&rz2o<bm|yOuKD=dZ<N_6SkCq?*kN{!PDEPCi}p^{F>_xNnV)Z2BXnL7TQ`W=9~(M~bgqaE>J^HE'
    'Bbe2^vgXD?AkmY;Jy;F9)bt+eD~v)qHh2^C8<lAh!J1v4T#w8P0dDT<kX#Z68&TBG3J-SF^+FkizO461AGeb%gHU1#Sxeovo*ceD'
    'pg=4xh01n{22&8>n!<cisN9cn*OtoNKjP0|pFp%3<<g<t0A$C{pxFWXwMmfMSa2}uPaH2U7*gW;HAln9<xp~d5B0d6RLT{65<uE@'
    ')~;<M&WbE>phjDKgp~2y%3&l#^qU^+3?gS1AqO+xBYiwUZF~U>%T<a+c0D2{6Nh+$l3+Kq@2b*k>#bN-9T8d{7C9C4XVZEM_BkB_'
    'U_Rm`MgK1ScrELdA?LWYH~w%2g)FzCqAA`S924oti3JYB`g^Dc?<%W_{&c)j3?`=@XrV&3lsmR?h`t5aZKkUN2ml+$lqy}sG1)ln'
    'd!&yi7#)YY6>XeQ#87O<I_;RHB;m3lDp9R~%oMP4xK)W(Ai#9iOAc?rJ_jf$4nvtu72ODn2uawDw?pw2k7oL!3syQ>gcx-yH{mu|'
    'wG=s=e|>`fqdiWQ35Q2Kw)?T<b+c>{R^PEm%3E8CJ8U4T7zzKBsl6`hq>okhd!&yi*f15*JBUiBdR5s#6tn_7-UPXOtv8X80sf@j'
    'f%8mEvXU744DL5ytMKzFAQFaNl_;WT$iE14Zmn`X92E=k|4>v4OVI`}mAUVPsRUD3fquhKe}fBuMtb(S(4oOSz95=bTZ~5Jy!*~6'
    'xp<a#vMRe+o<)hivZ*j&-*~~m|HgZ$uL2^1T=?c_v8jv;o9(UD73zfWc)Un)Mx>El;e1QSouHV8^^#?l^gWXQ+6tPY0FjbIp-D3!'
    '_a`ni(@@!u2<i8z6(}66-IP%4(-%gje=b@Z=DfeD%FoX?^#Fv+>zUQ=R2o!t1rJ9!vXgp*hPl&*z!3U``nD#E<#sxk1%wMk$-jqt'
    'PBtoG7wofJWO9uugX~6AYEocTGR7*g0aYDsZ7!`$hr)@N9=+<nA(KBteSKYFAmr9O`$pi8AU2DM;7Ny9#3T`h$wbXYwwxCFypfk3'
    '(53Mn$@BdFJlEYwCoBZx8D<g66@cB-6oEqlXd!G=&@IY`S}1+igw*jAsM|SXgZm!p(G2QTi~Q0nLOEBcwTW?XxWsWh(yTTiIun4l'
    'y=$2>;nHy&#WPbS`WDI=em>7XMYY3>wAy1dpfsnNoV()%a=9Ty9|SKP8iRUy`bM25A%`@&*KYiaNKa#5aVf#Gp_LngO5@Vo;_%p6'
    'fp)9irmrJDmQ@y0bBMmF2Ites(Wh_gJ=8}Q6hGDeWNyb}7~+-)7P2v$hP*Po@MTpgtHA~>gIbTEo>K1=ljZ5Z2lHQFmS{%6^`5Ei'
    'K=WO1MsLSg)aIDM!(v^jA=*~rVwr5_&V{uW(?ab%RCruchS<2~(jIOMCRva_#)Dn?$O?@iCa$zdHbl@wv;;+D2WYQ%oAp0Kee^Km'
    '1}laklsCC@QJJtJhQX;k*8-3TI1SMW*Yz>9SX2Q_LS4_J>}cO3J@0~wmaUL@E33FEswO1l^w3lz>tr-kTw8T99{=@ZF)dr3A<h=z'
    'f&D$y$GTW`tLO<KQ9ZQ8lnoYg3bSh8>hVn_YJ=Km<T5xnRm*PD$lL6_XY=pD9_wQ40JT~ExT~Z0I>n)eJ~o3iuCB?D&eo?WIisq('
    '_2{rZ2<VE1@gC~2E+!*cqSA%#I}=nP5Z<rOXs<P_BQ|?)MZ6kVbs3SHf&~joFa2!^x{q&Vj^iiYI8juz(xPO{YDjCD2)dX^M`D!i'
    'R?-u#m?Y!9sI;7HyT2{V&$rZs{k%XDvKqdfc`1q^+E=Nt9&JK!6*ppp2GA(R_<9SUIU$Al9?5=6HbIH8V~q}bYPXfei#hAwLLZg!'
    'J)Ndn21z9*>{Ay{pK`l<Ui=yCb7u|V34t@G#Xv{D5CCRJJqy3nZm)Er?;)r`bD8Rw5>(X}T|xsz-*>!6`uJK1jW~Kq>xf+lY9P3o'
    '1Z=A3Moqt32w1h#RfZY_Kh98hp&79i7xGK6&z9YdJg7)$rhP$(NGPeIMxwMU9;{TX%9W#6F%gcl+z1$?8dBDWn5n!+`uJKLv{=Ef'
    '2!LJsf<;8ZYpVw3;ZaW0VZaSY405j~8n$TU)YcE!!CZrR!_POapF90-31?fqdu`^hvhm2U+O({mT0PDa#<nExB6e@ESX#Yi{rzyA'
    '9{&=`J}xpC!lX@cPGMN8f6?zpn|8N9tfDzNv{8h13FrFAw22o%5f#Eh_C1vQdepRe7Thi<xyPi0hxLf6iHfg^aba+$Rn^`$v!KWE'
    'h&QxhcUpOK$?u`QIyPx5h1?BIR(kn09*IQkLXGN3aU1^CN%k8<b58%UjgCkx=&xTV;=e=+7pozasFtW)N&Bp8n^i1q5m7qXuTG1I'
    'XRG+}VM1$CQI;MC_t~7U2H67W{CrnmqcbB~Bn=C@x9MRD*aQ`ksS>Y^gq?z=xoa}qXY_@H*b=t%qOJWs)K?1W7<QiZw45qwYrT0|'
    'T>638R=i*TVR3G^wAVtk7{pUD^SGN_HD&b+`1$sw&S<XSizo)7E6V4E>rXu*WL_fY#426gi8};wGUPPoQEL>$K~VBNlve!z{eM5l'
    'tE!Eq(M44XG%5v0Ph8?MO(<6dOi3|Mgc<~;B7>*ZuiY^b&a=Hoa^hM)Cl|#u#G{7A6`_k$JL|N;Xn01Y6ZuCQngLJ?QTgnVkm=S;'
    'ZSATrx!yzh^ZeXTA=DxUqFCN|izVJ}kdr!*)<hp1qbudFX)rkuZRE<oEUVn1P5zOc+8FD9S)*0)AM3x&c~?Ih#|0moww7fSoGuTG'
    ')dqu>K@dR5MyRw@;el9lR9*4Y2G60Ma#&g)Tk9FeevKpSuWhLvYE)dEqhDdIZS=nC@fQfn8$CtDGsc-VRvHsubaWA!@L{_4jN`t>'
    'Sv1$xAQqzEFUSzN!RlC^2EhrA$%^VRJ<$s>bfH6@n#&o}@lP+PXB_`E4!$W6?c&k6G$J*^%7S6E**7S^N!=FO$dvEPLaa$q(9+PO'
    'O&|Tv&p6?098OsBZbIv6G%ozGOR_$3p@iO5_CEOrI^#k{#U1y;B#0<rK#$)`ocJ})rj=xgt#h<QE0BI+-^Ga!cttJ_XBq9FVel;-'
    'WBYDhI0C=udAvQh^feB&gK?;4kDrSk2;%~D#U}lBSA@nHDqR+ab$kS4XieFV;qx5c)?5A>XZCZ`f+nr@$5<%O;n*dZhi{@lQP$VO'
    'j|VAB@z!XEHR7>!GPw2je#&FL8IDa6uS^`Y>|<br!eYYjmx-L(LJE@@7G>**UOeNobo&{1jpM%W(^!k?Gnf)F$t=p(xCc&=GrO1v'
    '<S4f>P_MPPl~lDZ4Tii*sQQBst(#|@$37MM!PCr$DCIqnGY5&2wgpy}X+n2>>S<Pe5rg%wt%4OQlA_7qBtM>Up8IqZWu2~7B`~J|'
    '7zyfqMLi|vrxaDI0$(+)E}<swY&#?i7^e5LUgA9Vson(rcma(jH2p0d6dTFoaT;b+)wR9w;8R}n*cQ9RY^-;p_5!mnaUT0rrOj`;'
    '%TDnmRSFj%1xF_i&q}`=U$(q93_%zdRwsCZw&ngH@Xt7peabllio<aWcn!la`4CykP|i5L$O{vSVpdf&bX$uqm}r$hqV4^oo8uWL'
    'eY~GEsLovS9`M%iL)Ht}k#=o79ksCG+e6E~VNx4alf*)|Hy^$g&p3~LTHQtv(CR}1jFWbfV+0Hr->p=@h>U0xt~XJ@+ajl=4Q*o7'
    '^IRjo#3|4G#+(>F!yFB$IGeFm5{%OZ5=)E9m;wpdQ&`?t8Vr~TRbb|p+P>#E|9zj*Ga)qXsupviF@WPD=n<lrJBW*(BVN($y&bj='
    'SOkrxv>O(y?j_D+pQ;RVr_}`Q7d=-V!|jT2nNa`f=}OJu--`#PQ2IjiOIV_FdGL7<`;7D0ry_8ALrVCgZq6};r*V@_f=*h#hI!Db'
    'RKr~|mjIYLs>He0a9uRRzQlR#(_KV|SD+<QAW>O!c$H@}=!&L^6QP`qKvbF`B|T+}56#A$P`u(pJ>ePWu}@bA2Zm<#OhRegAPWwN'
    '%i7)b42wQEHz=5148KqrHGcMP=z<WgdwXt=eTwR3L{(Y9qihb0nLSRf<CwSskiLvSA+=0#H2l$+CRVjr)y4Zd2;bM6RuNJ$1GKK3'
    '<CGxjKFzi#E_Zz&v^1a`IXR)q+(0eHM^Q%IF~7ultT#P0Z4Df93})oCd4O?h)0ZiyjfJvFhm|0M<wo8*{S|Fkl&@TSiSt-*6GZ|Q'
    'fI%{Kc&Z9KM=WK;4VdxkP0y$0Ivr!>hE}VnGBI#P{gmB##(Ata!E45+&vjZ;MH9q{+A!SMMq&9?Y^vPkVaT4j<nu~9;(pVsScDW`'
    ';ym%2SjmXEO|hzkL#C3cR)%f#q3K=g_t)c(w(P8IP%dK;4C9(Uua`KF^_C-+<6Gr<FdFO&f)d%-t`y!ZBT!3Br8({kO;sYI8GwnG'
    'oJaUHh5R#4{J!2)t@?p#+ViyRGu44jLBP;OtRKHs{0xTHnbSW(mz-&U+=}Or{w2<1y){o?jAGyuHfKKLzc~s+g-tW?*;{*A(JC6A'
    'J%=*WIfLVn(RO%=<DPX}*wU(yaPCb>vq;_w!_B3_Cl+_EvsOVivEmx37dCblghRXgH~B4oUvEddihCpsgbI^Q3B_=w6(j;`-pun)'
    'nmc^Xdc&oh>0Jagg^^l(iSt-*%q-U}kiD4YT%~eVP=vZq$<cQW$G6_-xoXp5ak0A5+f<1YymR9v&U3vL+;pl6OfNKjiOZi3T`m?I'
    '!w^bE9M^G_c65>&E{V#h6IN`)OPmJ|;mk_AK?}_6N;gM28ga`h!$qz?mL3-UpF+Y;FK1}i0IXD|DBW-G=ZQlKetNTN)B8}gYo|&K'
    '?XSie&LO*HoWnaj4eI1lX*DDCgV3%B%za&_@B0V7*||V6ObuAop_Xy?=u@DxC#}Jb0tbCQ0wFUw<u@dS76U^5H+(x?@PR{yOdBq7'
    '{TEB#3!P{$^f(=d=+@v$WRaC%WO47{0`keb_w37jiSyV$mhP|POg)6uofEZj0#!DU3j|ECFKmEp4zX5q-OxWR(o!}zdG0072aX@Y'
    'A!c&3Bc5Gj)63F($f=xZeXj*K27NzOzgor0Cj?Ec63-Gx?k{m3`v-k6eKM`k%pJE$xu%R*t`eF@S2~NB6l|TeC~M+IrzMJC;pnQo'
    't%Jw@QEd}^^ZKn$I0F<g>so@iO8gvGls*_HIUGxbnbGRVy+Q72NB0{%n!fL!QS>qweb_}AcpM33daj1Wa%)axHWXqb8?1lI))fZf'
    'zM$#T*z^+Tv44_4M_`f&y*N${MTWHs*e;wzCuIji$269h_6YbScbp`Z%u85r>-vG?Lv*vD*-bmX0PPfiQav5wZ%TT7cucuykLJ*O'
    '_hd!P>5|FHq&Op7<KzpjqF25)RXJ31I+8{sa!`?7U(C5+F{c#nQAb4!4P#<%MK+3&!@b0@ALmtzg~UjlaJ$lJKrY&|<7fA)vLClC'
    'Vv<phN%gNqD?&%R6nAwmaUS~=9GbEVeUF6IE0{;A8NZ5d+QeP9o~Kkh&Tt`wIGM+yS9<2wU*bG*m9o4+-!BS~GK7g=dcr?s4S}b='
    'P}SDc!w6Oj1POpC_GmDtnkMg;IFEgL+6<J|Fc|_(n`#PBXJaR$y|NN_DNO`rG2^q&(T=vOTYk7U(@UIZotr*z(yN40^opXk488pg'
    'VVbtVyn@(;mItqLt(~j&=|`FfQR+*-J-5d`?F9uR!3qYu5H7^2sR?3ay%}boMSxUb;iy|F9Hnshkbn?sv*zu&J@zSR57`B@OjW4Y'
    'jKOBdT)vn|4jlOOdJZUxugnET8os(}rop{0zr=a+ZKP&f--s_{l%G2Zz+s4&v^caS9Tp)fss%;p$@EJQCJ_f(Sj1oBlpEhhAIomR'
    'c^vC<(dMzk;;gduJA?BEO}VKL5x9g`7DRNH8K%bl<x8B$J`DlfF(&Ft-Y=xc^u8T$Yw-svs2igdy)bP}W+mx{A09QKI@)}R^Vp|J'
    '&%2_gCg@~pSD8bctGR|1&J_R1wT7OtH545xsv+7nGjT<)FL=ix)_i|%gFf)BZ_phgh)dN#s9>pJHvIO)3`F1(ZJ~xU#VD{Rlrs}{'
    'OJup1I8WZl#NNhk`pm~@QDLsycR+=qTYLl<p)x3}9>E<alBs;qu`ti~^LTr?#|X;*ElhgYJHn-g!X^%cM>At_bp_^hIcThTk(#st'
    'EEhr?FyC>ay_~}u6nU2xvS8T|QrH0#+JeZUIEYZ!R<P)j(_br=%H9|5^1H`{&fZI$$8$p%yJ2r4-j+LdY8X8`Iu|FdoZ2RvvAdPf'
    'k2F1)NbkC8pg2X$<|WQ!y@{;joZ<!4EB9q9PDFd?E1ih-C3I<$s4r(_mXfVc6a|A&y|8({#Cg;O+(iU&yiY1UX;TdtIao;;K)_z`'
    '(^lq}27;<aUx|ATHnnl$7CpbjdGc)oX4Xp=#t<V7%Lvj}1VPXRNQHUnZMdW{LL+5}>Q^VMBXF-Z+OE9BUe5VM{eq9m@eP%uZgHCC'
    'AQa~S27k4rGObx6E?u91nS^zYoIReu?!MkG=Q|ATH^czN;Z!n<P{065BmR>1=tx9!hB0?(J_3i(Q4`A=)u2i966dkrl9sMGR!KN0'
    'pb_cC3dST6m~DcJX;K=kh?f;b;VL&7Ef9T*+1#Da*~|HXSC%TrY+O7vgl)GFHr4>zBa0h2+dX&0Vxz*5Mhn_-u#KXA?<rsLj=k`#'
    'CN|?s2A27O8;s?us^E3&MIAHa4xz>#tDn;%sGpDSzBZ7tD~6XikLTu!kU1S2!7y9vxl3<?(AXX?4AS%rl}YstidI*n(^TwdXhqXq'
    '{F^*_!J}T_ns=c3Y>p-_f_2DhHYYk#u|yv9aVVWL@UDa_Bovrsx60tty~KHZpSYA{IFMMFLY7#|hyn-RBZexx?V3fsj$R|~6Pk-?'
    'C=VR(&}F~pw|c2R(1F0!l;s^`C8JX5P1|6ocmzGd*3ww?*Xc<yh^W+UF!BlZS{K}<&T%)%e8EuRMsBqsQr6v^qN-ThcmNJsW>F=g'
    'P4u+&Ut`f`B20J12kugTa5}?DU<vRD)e4m<4~VmBm9;@0pgV9yqwkDL4>k%mA$pJ;aQ>RF-L3viWKM+x^d0CG8FX=PRFw3lkZ9x-'
    'k><04stw4)V>Dl|h%&#qKXsS<CKMB<Qixs>Q}{qXak$b24p1vqY7=#fj(Zc%B@m`WPH`jriG1oc&LzJIJDITsvXyXZRb>@p=yT|$'
    'YtIHof*8<Kx*p{3yxc4d$YO<9k<`4#x#S(x7nokrdQw60ZlF7)9~8CP5*KYdA@nXvHw`&R<Sx-tB6Lp;zs5<ob->643gl50wGZqf'
    'D}ydw8A!<9#k!(iy>ceUznd0P(FY??%tih^&MhA-B`$q|)*^a^xFMYL1FwSKOE>Up#<}R~onl}CD;+(9p1Pw+^&020PZ5PbMPCcf'
    'r5IGGX}3};65Y~%@#Js4!M?ldxTs|gS<BATOEyQit^<GBr+P1Rk!R=pnQ&H`)Uy#cXlvm^hTxf&ij7k%tix1O?*nB}u2b%K$6xlT'
    'iX|=L^h9oS#=KzTqyyC#gqd^g%G%7(iUTobLwoBUs9hj~wyx{VU-l0|;(iMq(8|BD*AX1WtPNpA4!~$Y64fqFps^Pbd{dOD8amUe'
    'j@R>Ef7w5D!D&e)Y>=30Q)*5bIcz0`kW{htO|*bbV&E^MKe}+hQ5n{P`wf2cm;KX(F;F;L9(=g9?Wc)cwc2Rh6u>f#bH1q!6e_a&'
    '9T|R(8dM*ByyhK$**{3qRW09=l!Uc{21+<VB@c-#<-CC|k{BI!Dm52JTZItnM#77;t!tdi{)rnwL=LXWpmezlp&KsgA{jHP_R$TD'
    'cZw6@Uf4Zr3s~BO5dXi%x$PgO%ltqV$RA{5kiH$bXGYL<-v;t!(jTW7!gE`c?zH(t)uQYB377qY=E0mw@JA0!sY$?1&#cp}=ESu#'
    'GJXJdW#}X<FW{|IzFXoHcINAI3zz-F{oc~vYX}6+$feJi3FQN*zUaL2fG|ocbY5fUx)3}Ost_D&qhE1VxYRk$UGYfCOsXJs$0g>#'
    'A;$2Fhf<5ahyE<KfWoO#F51fo{VP4(@3+JCzFwP0Kzc_NVkNNDPh+kS<66ou$^hv2I}t}vSHK{g?wu_Dl8|tHiSs;<Pi`4eVbpZA'
    '^#y`y1d3%9w2AeQ@Cn4DPJCXV6pgyB*9iwt_#|E9T=IdKr@?SrPrD42m!Z|Bl`AG(=4Moju_l4mp?5+LriubsT$>E-JA2J<;gSz}'
    'R_^Md3N&-<ZiT8n_rS_=fs>>r)PY|rqjMa^B=pm92_K%qaF27z2Qa6EZNfkc!&_R*tvIRJN7@3638}@7|DB2WS2`xKz3_^H=2@@j'
    'Z{d;;@OMMAgV6?M`(#7f-DvA{eIYDKv`L$GjX<W}9E!vg3a30LN<P!IZijN~<FcpWK<n5-xqY3-s+vh0W*jki7S;u*A}XynuPwk>'
    'RvI*3T=P!2<ee=jg`>Puw(~~mOy5fT<Mg2!TK5Hgr_Dzm7(Z^+@JI)Vp}DKw&dJ@if0SWhg-HS&%?n&`IooFQuKSgTb**6~xs%sk'
    '(vtLzgKZpyl{66by2iQW117{(<+O5CdkoEdLREq_F*4jmpPws?LAa`SuT8Y0&2=arD#6B2YszPw=Q&>!v(bhdoXX>|iC&1orra{K'
    'l7-wtQ&rQ(5f4$~SOPjjn>q+vs+hdQd7QfhWHMCr_4v^=u4wW#a9fMCU>h3s4f7SkSf-(0H?<h!Q27;b9rYT=UvX6vZxYPFYH|p>'
    '*$DyyveCe!WQOA)W>;?Ji8-I}DawT0y7qL9b33PS=TNyi8W1KLTBr?~9ZF3&U+eSliE4br7<-fuGeZ4Z)yT`;&XwJ@|G@phvz9(3'
    '6D?WbY3R!onxAH9wnjvvr`V|z<EN8@c7=xAERN3iIG4Pmy0cYMOQZ9nh=_{C)0pEuynPqFA!T$<_-tpMYzvJFhn@*+msY&Sx#S&g'
    '6as^g%L$Ek%W5luX>!32v;$~Co5@fzy5&GCbw<k;Bd?zhsLwc$b&c1J5S&%j6o<lm5gGroy)ac4o`VU+NPCYeyf&CsZjD@=n$;*s'
    'FL9ptOeQl$DzsDR6}Ky3V%a$wQv!|3Zu<aZgBpH_i90T_Jj67x+X&Y<mppn-r8fr<T+rhB*g1$nhlvut^%_)y^h{0PbQ1PK&k8bO'
    's88PdN8R<@UnQOc%8)X0*@7T?=OIlIVX;(XNzlv{FxAUT0kGhr7;59pBnzJ2pW7v0lhT~4SUy@UVp?;AFI39(*i^rb@{K-61F~x!'
    '3gV}h@fFm^Xnej~oZGp-kI34_5Q>n25{{~Xqc0`khY=^&wlv|H?vG3X-Za@pc!^NGZPz?{JCEN%g;LN=FC-kR8|803Ia>RfEkW3n'
    'DfHE+$*1i`SrS>vXpkzh_c*t{Xc1ual!h4&Bd4N;eP-46@Wi3YGJ~GVnWs3dxl2z^xmSq()+gky=e^kGMrF1Ho<-2NrJ^@&l>Gy`'
    '^V<Fb1;!1m(?k=JAkh-;W_S@^bd7V#qo~bfi?Bn|@1-|HuyBmw3tq)&a&;VND`j11u|Qk`=6;>Y<lL@tE_pPFS&iYe7>@!c#!V2v'
    'q|F*>FjuK%FocrZNj$0{RWCZOG`!xRyT-ZfQ^XCdm`|YZusAx%^?tP_Mc%a7hr?1dFx{_&Dlj3OA_#{dZB^B~;Zc9ZA@THcI#D?s'
    ')8bY-TLSK7Y0nRA^)h;51_LB<ksVDKQFKMmtybm~U*gzjzRu>%S&GmJzf~Fm^dDGO?t~z!>UObhdbhIxZ~*V1snSprit{bbGmm!W'
    '5^b8N>#cHI5<E&NjOPfdJH~EDj+|!<)Y53`TW3^q3m>PKIFEZ7G|@srZA$=<hP1&!*b$gVvPW5V*uapzfnb|X{{}^UR>N6Reu?wE'
    'ml3p3UC<{>;*WW#Sk7H2JYG~qTT9p}V|&S=4>u)-Yi_1icXpp{QO`Kf`}z<$S83cWcg#U+M$pEfchz%jg6@JRTn7oaioPVJ4q;-1'
    'mXK?Cdv1^W`mGNtrqEl&$8&gnQpHO{foLCsNNS~f%-^kIYh5^zF+WPyx3jnT5`Udz5xM2aV7rQbw@O@g*qx5v1sL2qR*m$Jry3?A'
    'S$bp44Hi7;RbB7<=aNSSVuusdsf)DGl~u)Urbz~E7qLSn*639nEVmeVuf<v&20&|Ai0w<9=Y6oYU=B+9VmW$57@)ZzAW+4L#2{i3'
    've7P1gMrnND8C)oWsk1Oxb+42EAGX9c}7e?w3Lf50Noo+TvzOz2H4^c&k_w6q!$3<CYWZG>5!F<?Iq6R`xs$YETQov6%!PJYlB<#'
    'NTX#?0B%ZyGC0e{F7(p2>RrYKOPn~r#Ch_Cz{J(|h%a+%QoCpr_P+uniSw!8jz%9nQ23N+6RG5iU9_fkW8UIC@_}zX;!Hd-RteGM'
    'EfQSk7z_!zFkEy@&(!8?!1_&vVp+FmSAuY9zQuX=+2Ot<d_e05ErTjD#*5;r#5!^9)0S{7k`OiyQHcSC@;T0Zz3}i$oJT&uJzL~V'
    '@5V8jS$5S{SxdRU)g?Rt95DfpUoXrXJdNOrRrPgOy!IpgjFX=C3rb=bF*Aa%B``BmMzr-Qv+89i@!6p`3N8q@#Pjq4?C~9DHMo~J'
    '`H8PvLOZKayV1mn$eF1Uxfzb;RQAVi*JJ;qLQcQ7*0sJaYxMQGJ^Spm-?TyS7uj$P@t&}>qJv@z);D?~nWvdR2N8ec1bsWkYME|u'
    '`x2)<^Ny;4h+<<7U%Z{p(KE~DleS0GdeE9!Gcv0mmXeY%VphgMc|b(;{(UaED$rYLxcrUh7|92>QPHOLuHk{6MH}=u1-ta3m;@y`'
    'wIX<B$EWYupK)%uiatt}d{ig2IT)C1v}2<jxp$%$PRK{F+YA8$mGq=XJB#Hkjuz&ZIL|pfm7d}9;(gdP>gGJRBFa#xq$o<z*%864'
    '%0_fuRPEMy=<3etCC(%7Z1Hnu!M$nIWkYkVawr}kdPOz}U3=ke)h6FS*rF<!a;nxBVY%enOPnVTiQds6sHJPj^Lpi#4)uwSu1c!@'
    'TsS2LUudo9D4hglwk;-%0aJL1^Xwbc9#uA8<VIx@1e|&ndO~PgxorUqV$R6l_wENC3EEzhnLSLC`b(UTywd_lyL#N(hN===F?WY4'
    'jgU=fm7xWOxkprC<JdyM9RAr$-_n?uIO)lQMNCG3Nf{iS8C_ury)&L^qH!%Y?MtEThCo5JT$>@^-Xl(a^CeDx-v1;fP*s^lw;Xnr'
    'ZJN%lM#XhYEb$DV2w-Kw(_jQ57l>+Z%+zo9B|qal@=n1$WyU1hlyQ|6C`#Ia94J~;Pm(Y%Mi~OXSbnQe863Derl926Yn<CX(?Szd'
    '?_NB#P(xK^YBQd>XTcNI%q%=*Ir0;E=>@BkTybGa4z1#sIL~vJ9VpIu4k3Xe#5+q&)XqRFkhY{kiNyPj=ErVU&v>-TD3glmaPcM1'
    '6CbFK365Kw6(Tyb3`rVjzH?5SR~z4Gxfj%xs-PPt>gl{i;Z!ArmpIQky&0T!ZB~Z$EV|KpSjQA_HtkphbweJ?f&wN{xuIycG3;tG'
    'L;kD0#QEssI@gTCgN_cCMVFvR12a@p@x{6H4d@zE42&>}K2~RkqEX}B+xvO!(-M^Gm2<i_qMemWsim<nD&sf@+Y1$;rn=KRGBg6G'
    'BI8YIw;|C|U*bIWX~1I&lOZi%&q8qNG(HM#RUvL6#LnciD+t(gOUM+LpuHf7zTw_4aq_d@5>JW5U@%XqhO7$2YjVJXy3vOcsXAla'
    'LOUv|*v~p)ByB0z`%9ei?61<tJtu^E@(j)dy?;;VS<vgzQa)PZ3ta~<9GAGkrRNq)PeewpaW3bhVxfBeG}UPt@qYrI0*6iyYT|iL'
    'i@@v{VhN=-FOV$ahYOtIS>cmwoXa`IMk`N&ntn^es#yQ6MSx&!4W$5g7zZC`n65Et>9oogqx=cXb&Yd5=j#j(6=sY&nwJLiRwZK;'
    's`S9L_Rw5yF>86LZZC1kqTOYbh3Ld-@g>f)FHOau2q$V0V;q)gSv6?3+c~&$T8vXhH_e<3uKzK<>lh6lR+S;V#Cguo;T5C&8_ykL'
    '7QJe%6~qM75`zoOtSqk3s&YUS(LxBVU|im?uD#-r+qq>!oAFpbDI?_M0-?$_1FcI_xW`Jgp7@IQb1a+!przE6lzRA0oXa^9kZ%V+'
    'N&CqA(`~e?YxwJ^>IqD942bgxing1XY7xn!`6UE-KR>vgTMlz18a7l{B(4aI2p6Ifx`L_$mdgoQ&p8F@Togc|Z;3Om8t?N={(f#L'
    '7B%(URQ)rO`*CAGCc-GF#@%|`f<D~}@ah51AOu#8N=4I_X2SoPuW#p;Rq$}pW3my?*2<z0U^*-MFvRPQ&SVq!Z8SBzW4p@a`e{s4'
    '-n*{1+qtDuq*Bk~<^nARZfZ*o+(R>?qfE3p@!{(T7<&-VLeyFmOT;XdD?YgOj}BUY81}5%mA%>388L9QL(y--aWjWjSsw-`ax;n$'
    'O2YOm;!<<XJGZ{h?Nb!qL6l3cIIJ2&52Tx38sa7TRht#a_}5%kz=|W(v_pY?-OodAeVwQgI{2s9+7u_5OW!F8{A4s|G2yZu0ikoJ'
    ';Y+Uc5PQz%9Y#;>CC(!sh)8dx5$*G+h{IatIHs(%=JXW3Ud`C11fv(SXt@+C)iM#p68APOT=Sc~-lNAN#9UK7@*#RhVW6buRiBwZ'
    '_TpUVaxLall@88Fzz#Vl4omOrpx(}rmL4+#W6ISk`O`IFdK5G<1Jz;{#M-SY+gVU)!UNpkRIK%aD%CB{txwhL)^SWJhI<7LuaKpr'
    'Gsy#KJX7~{RN%!NPeu~$BE8~pUGDk%+NT<6`LU<+glcfu87<QaC*&=DH&HzvTxY5(iDBYw!5w9)Az*8Ljq@$P{m=ggFW!}H'
)))


def image_digest(im):
    return hashlib.sha256(struct.pack("<II", *im.size) + im.tobytes()).hexdigest()


class TextureStore:

    def __init__(self, root, source_paths):
        self.root = root
        self.source_paths = source_paths
        self.used = {}
        self.paths = {}
        self.images = {}  # digest -> image, only kept for KEEP_DUPLICATES

    def add(self, img):
        im = normalized_image(img)
        digest = image_digest(im)
        relative = self.paths.get(digest) or _catalog_textures.get(digest) or self.source_paths.get(digest)
        if relative is None:
            raise ValueError('Texture has no source path')
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open('xb') as f:
                im.save(f, format='PNG')
        self.used[digest] = im.size
        self.paths[digest] = relative
        if KEEP_DUPLICATES:
            self.images[digest] = im
        return digest

    def save_duplicates(self, all_paths):
        """Every other original path an exported texture also appears under (KEEP_DUPLICATES)."""
        n = 0
        for digest, im in self.images.items():
            for relative in all_paths.get(digest, ()):
                path = self.root / relative
                if relative == self.paths[digest] or path.exists():
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as f:
                    im.save(f, format='PNG')
                n += 1
        return n


class ModelGlb(map_Glb):

    def __init__(self, store):
        super().__init__()
        self.js['asset']['generator'] = 'Dog Island assetTool direct Python exporter'
        self.store, self.references, self.image_cache = (store, {}, {})

    def material(self, name, img, mode='auto', mask=None, fades=False):
        if img is None:
            self.references[name] = None
            return super().material(name, None)
        digest = self.store.add(img)
        self.references[name] = self.store.paths[digest]
        key = (digest, mode, self.store.add(mask) if mask is not None else None, fades)
        if key in self.image_cache:
            original = self.js['materials'][self.image_cache[key]]
            material = {**original, 'name': name}
            self.js['materials'].append(material)
            return len(self.js['materials']) - 1
        index = super().material(name, img, mode, mask, fades)
        self.image_cache[key] = index
        return index

    def acc(self, arr, tipo, alvo=None, minmax=False):
        if arr.dtype != np.uint16:
            index = super().acc(arr, tipo, alvo, minmax)
            if minmax and tipo == 'SCALAR':
                a = self.js['accessors'][index]
                a['min'], a['max'] = ([a['min']], [a['max']])
            return index
        a = {'bufferView': self._view(np.ascontiguousarray(arr).tobytes(), alvo), 'componentType': 5123, 'count': len(arr), 'type': tipo}
        self.js['accessors'].append(a)
        return len(self.js['accessors']) - 1

    def save_new(self, path):
        for k in list(self.js):
            if isinstance(self.js[k], list) and (not self.js[k]):
                del self.js[k]
        while len(self.bin) % 4:
            self.bin.append(0)
        self.js['buffers'][0]['byteLength'] = len(self.bin)
        raw = json.dumps(self.js, separators=(',', ':'), allow_nan=False).encode()
        raw += b' ' * (-len(raw) % 4)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as f:
            f.write(b'glTF' + struct.pack('<II', 2, 28 + len(raw) + len(self.bin)))
            f.write(struct.pack('<II', len(raw), 1313821514) + raw)
            f.write(struct.pack('<II', len(self.bin), 5130562) + self.bin)


class Sources(banks_Bancos):

    def __init__(self, ctx):
        super().__init__(ctx)
        self.files = ctx.vfs_files()
        self.bank_by_path = {cam: i for i, (cam, k, _, _, _) in enumerate(self.bancos) if k == -1}
        self.image_paths = {}
        self.all_image_paths = {}  # digest -> every original path it appears under (KEEP_DUPLICATES)
        self.images = lru_cache(maxsize=32)(self.load_images)

    def load_images(self, index):
        images = banks_imagens_do_banco(self, index)
        source, entry, kind, offset, size = self.bancos[index]
        folder = Path(source.removeprefix('root/')).with_suffix('').as_posix()
        if entry >= 0:
            off, length, _ = next(a for a in self.arqs if a[2] == source)
            name = pac_entries(self.dip[off:off + length])[entry][0]
            folder += '/' + name
        for number, (name, pixels) in enumerate(images.items()):
            # Catalog paths take precedence; other textures retain their archive hierarchy.
            safe_name = ''.join(c if c.isalnum() or c in '_-' else '_' for c in name)
            digest = image_digest(normalized_image(pixels))
            path = 'originals/' + folder + '/%02d_%s.png' % (number, safe_name)
            self.image_paths.setdefault(digest, path)
            paths = self.all_image_paths.setdefault(digest, [])
            if path not in paths:
                paths.append(path)
        return images

    def textures(self, data, source, entry=-1, enabled=True):
        if not enabled:
            return {}
        names = sorted(set(banks_nomes_da_malha(data).values()))
        selected = self.escolher(names, source, entry)
        sibling = str(Path(source).with_suffix('.mt3')).replace('\\', '/')
        bank = self.bank_by_path.get(sibling)
        if bank is not None:
            for n in names:
                if n.lower() in self.images(bank):
                    selected[n] = bank
        return {n.lower(): self.images(i)[n.lower()] for n, i in selected.items() if n.lower() in self.images(i)}

    @lru_cache(maxsize=4)
    def motion(self, name):
        off, size = self.files['motion/' + name]
        data = self.dip[off:off + size]
        return (data, mpc_read_physical_resources(data))


def matrix(t, q):
    x, y, z, w = q
    m = np.eye(4)
    m[:3, :3] = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)], [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)], [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    m[:3, 3] = t
    return m


def add_rig(glb, bones):
    nodes = glb.js['nodes']
    start = len(nodes)
    worlds, visiting = ({}, set())

    def world(i):
        if i in visiting:
            raise ValueError('Cycle in skeleton')
        if i not in worlds:
            visiting.add(i)
            b = bones[i]
            local = matrix(b['t'], anim_euler_to_quat(*b['r']))
            parent = b['parent']
            worlds[i] = world(parent) @ local if 0 <= parent < len(bones) and parent != i else local
            visiting.remove(i)
        return worlds[i]
    for i, b in enumerate(bones):
        nodes.append({'name': b['name'] or 'bone_%03d' % i, 'translation': list(b['t']), 'rotation': list(anim_euler_to_quat(*b['r']))})
    roots = []
    for i, b in enumerate(bones):
        p = b['parent']
        if 0 <= p < len(bones) and p != i:
            nodes[start + p].setdefault('children', []).append(start + i)
        else:
            roots.append(start + i)
    inv = np.array([np.linalg.inv(world(i)).T.reshape(16) for i in range(len(bones))], dtype=np.float32)
    glb.js.setdefault('skins', []).append({'joints': list(range(start, start + len(bones))), 'inverseBindMatrices': glb.acc(inv, 'MAT4')})
    return (roots, start, len(glb.js['skins']) - 1)


def add_model(glb, name, data, textures):
    parsed = yobj_parse_yobj_full(data, data.find(b'YOBJ'))
    bones = parsed['bones']
    roots, bone_start, skin = add_rig(glb, bones) if bones else ([], 0, None)
    full_names = banks_nomes_da_malha(data)
    mats = {}
    mesh_nodes = []
    for mesh in parsed['meshes']:
        groups = {}
        for strip in mesh['strips']:
            groups.setdefault(strip.get('material_index', 0), []).append(strip)
        prims = []
        for mi, strips in groups.items():
            pos, normals, uv, joints, weights, indices = ([], [], [], [], [], [])
            for s in strips:
                base = len(pos)
                for v in s['vertices']:
                    vi = v['position_index']
                    pos.append(mesh['positions'][vi][:3])
                    normals.append(mesh['normals'][vi][:3])
                    uv.append((v['u'], v['v']))
                    if bones:
                        pairs = sorted([(b, w) for b, w in mesh['weights'][vi] if 0 <= b < len(bones) and w > 0], key=lambda x: -x[1])[:4] or [(0, 1.0)]
                        total = sum((w for _, w in pairs))
                        joints.append([b for b, _ in pairs] + [0] * (4 - len(pairs)))
                        weights.append([w / total for _, w in pairs] + [0.0] * (4 - len(pairs)))
                indices.extend(((base + a, base + b, base + c) for a, b, c in yobj_triangles_for_strip(s)))
            if not indices:
                continue
            matname = full_names.get(mi, strips[0].get('material_name', '')).lower()
            if matname not in mats:
                mats[matname] = glb.material(matname, textures.get(matname))
            n = np.asarray(normals, dtype=np.float32)
            lengths = np.linalg.norm(n, axis=1)
            n[lengths < 1e-08] = (0, 1, 0)
            n /= np.maximum(np.linalg.norm(n, axis=1)[:, None], 1e-08)
            attr = {'POSITION': glb.acc(np.array(pos, np.float32), 'VEC3', 34962, True), 'NORMAL': glb.acc(n, 'VEC3', 34962), 'TEXCOORD_0': glb.acc(np.array(uv, np.float32), 'VEC2', 34962)}
            if bones:
                attr['JOINTS_0'] = glb.acc(np.array(joints, np.uint16), 'VEC4', 34962)
                attr['WEIGHTS_0'] = glb.acc(np.array(weights, np.float32), 'VEC4', 34962)
            prims.append({'attributes': attr, 'indices': glb.acc(np.array(indices, np.uint32).ravel(), 'SCALAR', 34963), 'material': mats[matname]})
        if prims:
            glb.js['meshes'].append({'name': name + '_%03d' % mesh['index'], 'primitives': prims})
            node = {'mesh': len(glb.js['meshes']) - 1}
            if skin is not None:
                node['skin'] = skin
            glb.js['nodes'].append(node)
            mesh_nodes.append(len(glb.js['nodes']) - 1)
    if not mesh_nodes:
        raise ValueError('No supported triangles found')
    glb.js['nodes'].append({'name': name, 'rotation': [1, 0, 0, 0], 'children': roots + mesh_nodes})
    glb.js['scenes'][0]['nodes'].append(len(glb.js['nodes']) - 1)
    return (bones, bone_start)


def clips_for(record, sources):
    if record.get('dog'):
        for filename in ('common.mpc', 'title.mpc', 'move.mpc'):
            data, resources = sources.motion(filename)
            for i, r in enumerate(resources):
                a, b = r['yanm_payload']
                if len(bone_entry_hashes(data[a:b])) == 92:
                    yield ('%s_%03d' % (Path(filename).stem, i), data[a:b], anim_clip_duration(data, r), catalog_DOG_BONE_MAP)
    for filename, i in record.get('clips', []):
        data, resources = sources.motion(filename)
        r = resources[i]
        a, b = r['yanm_payload']
        yield ('%s_%03d' % (Path(filename).stem, i), data[a:b], anim_clip_duration(data, r), 'hash')
    for name, off, size in record.get('raw_clips', []):
        if sources.dip[off:off + 4] != b'YANM':
            raise ValueError('Animation source signature mismatch')
        payload = sources.dip[off + 8:off + 8 + size]
        yield (name, payload, max(2, anim_duracao_pelos_canais(payload)), 'hash')


def add_animations(glb, bones, start, record, sources, limit):
    skeleton = {'bones': [dict(index=i, name=b['name'], local_translation=b['t'], local_rotation_euler_xyz_radians=b['r']) for i, b in enumerate(bones)]}
    count = 0
    if not bones or limit == 0:
        return count
    for name, payload, duration, mapping in clips_for(record, sources):
        if limit is not None and count >= limit:
            break
        samples = anim_decode(payload, duration, skeleton, mapping, None, 30, name)
        times = np.array([t for t, _ in samples], np.float32)
        raw = np.frombuffer(b''.join((r for _, r in samples)), '<f4').reshape(len(samples), len(bones), 16)
        anim = {'name': name, 'samplers': [], 'channels': []}
        time_acc = glb.acc(times, 'SCALAR', minmax=True)
        for i in range(len(bones)):
            for path, sl, typ in [('rotation', slice(0, 4), 'VEC4'), ('translation', slice(4, 7), 'VEC3'), ('scale', slice(8, 11), 'VEC3')]:
                values = raw[:, i, sl].copy()
                if path == 'rotation':
                    values /= np.maximum(np.linalg.norm(values, axis=1)[:, None], 1e-08)
                    for k in range(1, len(values)):
                        if np.dot(values[k - 1], values[k]) < 0:
                            values[k] *= -1
                anim['samplers'].append({'input': time_acc, 'output': glb.acc(values, typ), 'interpolation': 'LINEAR'})
                anim['channels'].append({'sampler': len(anim['samplers']) - 1, 'target': {'node': start + i, 'path': path}})
        glb.js.setdefault('animations', []).append(anim)
        count += 1
    return count


class Maps:

    def __init__(self, sources):
        self.sources, self.props = (sources, {})
        ydp_IST_GLOBAL.clear()
        for path, (off, size) in sorted(sources.files.items()):
            if not path.startswith('stage/') or not path.endswith('.pac'):
                continue
            data = sources.dip[off:off + size]
            ydp_IST_GLOBAL.update(ydp_tabela_ist(data, ydp_entradas_pac(data)))
            for name, ext, o, t in pac_entries(data):
                if ext == 'ymp':
                    self.props.setdefault(name, (off + o, t, path))

    @staticmethod
    def outdoors(stage, entries, data):
        """A stage under the sky: its table of sky colors (NNNN.dat, 8 moments of 4 colors) has a day; houses and
        caves have gray or black there."""
        dat = next((data[o:o + t] for n, ext, o, t in entries if ext == 'dat' and n == stage), b'')
        return len(dat) >= 0x90 and any(struct.unpack_from('<3f', dat, 0x80))

    def sea(self, glb, stage, mats):
        """The game only ADDS its water to what is behind it, and behind the sea there is nothing but the lower half
        of the sky, a dark blue-green. The sky is not part of a map's file: a plane of that color goes under the
        water, below the lowest ground, as wide as the water."""
        water = {i for k, i in mats.items() if k[1]}
        lo = hi = floor = None
        for mesh in glb.js['meshes']:
            for prim in mesh['primitives']:
                a = glb.js['accessors'][prim['attributes']['POSITION']]
                floor = a['min'][1] if floor is None else min(floor, a['min'][1])
                if prim['material'] in water:
                    lo = a['min'] if lo is None else [min(x, y) for x, y in zip(lo, a['min'])]
                    hi = a['max'] if hi is None else [max(x, y) for x, y in zip(hi, a['max'])]
        if lo is None:
            return
        # ponytail: one color, measured in the game looking down through the sea by day (stage 1800); the sky's
        # own lower colors, per stage and hour, if a sea ever looks off
        color = [float(c) for c in srgb_to_linear(np.array([40, 72, 92], np.float32) / 255)] + [1.0]
        glb.js['materials'].append({'name': 'sea', 'doubleSided': True, 'pbrMetallicRoughness': {'baseColorFactor': color, 'metallicFactor': 0.0, 'roughnessFactor': 1.0}})
        y = floor - 50
        quad = np.array([(lo[0], y, lo[2]), (hi[0], y, lo[2]), (hi[0], y, hi[2]), (lo[0], y, hi[2])], dtype=np.float32)
        glb.js['meshes'].append({'name': stage + '_sea', 'primitives': [{'attributes': {'POSITION': glb.acc(quad, 'VEC3', 34962, True)}, 'indices': glb.acc(np.array([0, 1, 2, 0, 2, 3], dtype=np.uint32), 'SCALAR', 34963), 'material': len(glb.js['materials']) - 1}]})
        glb.js['nodes'].append({'name': stage + '_sea', 'mesh': len(glb.js['meshes']) - 1})
        glb.js['scenes'][0]['nodes'].append(len(glb.js['nodes']) - 1)

    def export(self, glb, record, textures, textures_only=False, night=False):
        source = record['source']
        off, size = self.sources.files[source]
        data = self.sources.dip[off:off + size]
        entries = pac_entries(data)
        layers = [(k, e) for k, e in enumerate(entries) if e[1] == 'ymp' and e[0].split('_')[0] == record['name']]
        mats = {}
        outdoors = self.outdoors(record['name'], entries, data)
        for k, (name, _, o, t) in layers:
            ymp = data[o:o + t]
            tex = self.sources.textures(ymp, 'root/' + source, k, textures)
            if textures_only:
                for material in used_materials(ymp):
                    glb.material(material.lower(), tex.get(material.lower()))
            else:
                suffix = name[len(record['name']):]
                # what marks the glow draws nothing. The lights (_y) are on at night under the sky, and indoors
                # by day too (the windows); the day's own layer (_h) leaves when they come
                if suffix.startswith('_hd') or suffix == ('_h' if night else '_y' if outdoors else None):
                    continue
                map_camada(glb, name, ymp, tex, mats, mode=MAP_LAYERS.get(suffix, 'solid'))
        if not textures_only and outdoors:
            self.sea(glb, record['name'], mats)
        placed = ydp_ler(data)
        instances = placed['instancias'] if placed else []
        meshes, missing = ({}, set())
        for x in instances:
            name = x['modelo']
            if name not in meshes:
                local = next(((k, e) for k, e in enumerate(entries) if e[0] == name and e[1] == 'ymp'), None)
                if local:
                    k, (_, _, o, t) = local
                    ymp, origin = (data[o:o + t], 'root/' + source)
                elif name in self.props:
                    o, t, origin = self.props[name]
                    ymp, k = (self.sources.dip[o:o + t], -1)
                    origin = 'root/' + origin
                else:
                    missing.add(name or x['tipo'])
                    continue
                tex = self.sources.textures(ymp, origin, k, textures)
                if textures_only:
                    for material in used_materials(ymp):
                        glb.material(material.lower(), tex.get(material.lower()))
                    meshes[name] = 0
                else:
                    meshes[name] = map_camada(glb, name, ymp, tex, mats, so_malha=True)
            if textures_only:
                continue
            if meshes[name] is None:
                missing.add(name)
                continue
            px, py, pz = x['pos']
            qx, qy, qz, qw = anim_euler_to_quat(*x['rot'])
            glb.js['nodes'].append({'name': '%s_%d' % (name, x['i']), 'mesh': meshes[name], 'translation': [px, -py, -pz], 'rotation': [qx, -qy, -qz, qw], 'scale': list(x['escala'])})
            glb.js['scenes'][0]['nodes'].append(len(glb.js['nodes']) - 1)
        if not textures_only and (not glb.js['meshes']):
            raise ValueError('Map has no supported geometry')
        return sorted(missing)


def catalog(ctx, groups, match):
    records = [dict(r) for r in catalog_MODELS if r['category'] in groups]
    if 'maps' in groups:
        for path, (off, size) in sorted(ctx.vfs_files().items()):
            if path.startswith('stage/') and path.endswith('.pac'):
                data = ctx.dip()[off:off + size]
                if any((e == 'ymp' and n.split('_')[0] == Path(path).stem for n, e, _, _ in pac_entries(data))):
                    records.append(dict(category='maps', name=Path(path).stem, source=path))
    return [r for r in records if not match or match.lower() in (r['category'] + '/' + r['name']).lower() or match.lower() in r['source'].lower()]


def extract_models(ctx, out, groups=GROUPS, match=None, limit=None, animation_limit=None, textures=True, textures_only=False, list_only=False, night=False):
    records = catalog(ctx, groups, match)
    if limit is not None:
        records = records[:limit]
    if list_only:
        for r in records:
            print(r['category'] + '/' + r['name'])
        print('%d selected models/maps' % len(records))
        return Counter()
    root = out
    root.mkdir(parents=True, exist_ok=True)
    sources = Sources(ctx)
    store = TextureStore(root, sources.image_paths)
    maps = None
    stats = Counter()
    for number, r in enumerate(records, 1):
        rel = r['category'] + '/' + r['name'] + '.glb'
        dest = root / rel
        if dest.exists() and (not textures_only):
            stats['existing (skipped)'] += 1
            continue
        print('[%d/%d] %s' % (number, len(records), rel), flush=True)
        leftover = r.get('source') in catalog_LEFTOVER
        try:
            glb = ModelGlb(store)
            if r['category'] == 'maps':
                if maps is None:
                    maps = Maps(sources)
                stats['missing props'] += len(maps.export(glb, r, textures, textures_only, night))
            else:
                loc = banks_localizar(sources, r['offset'])
                if loc is None:
                    raise ValueError('Source model not found in VFS')
                origin, k, data = loc
                tex = sources.textures(data, origin, k, textures and not leftover)
                if textures_only:
                    for material in used_materials(data):
                        glb.material(material.lower(), tex.get(material.lower()))
                else:
                    bones, start = add_model(glb, r['name'], data, tex)
                    add_animations(glb, bones, start, r, sources, animation_limit)
            missing_textures = [n for n, v in glb.references.items() if v is None] if textures and not leftover else []
            if not textures_only:
                glb.save_new(dest)
            stats['models' if not textures_only else 'textured models'] += 1
            stats['missing textures'] += len(missing_textures)
        except Exception as exc:
            stats['errors'] += 1
            print('  ERROR: %s: %s' % (type(exc).__name__, exc), flush=True)
    stats['unique textures used'] = len(store.used)
    if KEEP_DUPLICATES:
        stats['duplicate textures'] = store.save_duplicates(sources.all_image_paths)
    return stats


def main():
    parser = argparse.ArgumentParser(description="The Dog Island ISO asset extractor", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Model examples (no Blender needed):
  python extract_assets.py --models --list-models
  python extract_assets.py --models --model-group breeds --limit 1 --animation-limit 1
  python extract_assets.py --models --model-group maps --model 0000 --no-animations
  python extract_assets.py --models --textures-only

Models are GLB files in extracted/{accessories,breeds,characters,creatures,maps,unnamed}.
PNGs use extracted/originals/... paths from the catalog original field.
SHA-256 is used internally to deduplicate textures, never as a filename.
Existing models are skipped. All output goes to extracted next to this script.
--limit caps total models/maps; --animation-limit caps clips PER model.
Without limits an explicitly requested export processes the entire selection.
""")
    parser.add_argument('iso', nargs='?', help='USA SLUS-21551 disc image')
    parser.add_argument('--images', action='store_true', help='Extract images (icons, interface, particles) without questions')
    parser.add_argument('--sounds', action='store_true', help='Extract sounds and music without questions')
    parser.add_argument('--videos', action='store_true', help='Extract videos without questions')
    parser.add_argument('--all', action='store_true', help='Extract everything without questions: images, sounds, videos and 3D models')
    parser.add_argument('--models', action='store_true', help='Extract 3D models without questions')
    parser.add_argument('--model-group', action='append', choices=['accessories','breeds','characters','creatures','maps','unnamed'], help='Repeat to select multiple groups')
    parser.add_argument('--model', help='Filter by part of model name, source name or map number')
    parser.add_argument('--limit', type=int, help='Maximum total models/maps to process')
    parser.add_argument('--animation-limit', type=int, help='Maximum clips per model (0 = none)')
    parser.add_argument('--no-animations', action='store_true')
    parser.add_argument('--no-textures', action='store_true')
    parser.add_argument('--textures-only', action='store_true', help='Export separate deduplicated model textures, no GLBs or animations')
    parser.add_argument('--night', action='store_true', help='Maps as at night: their night lights (the _y layer) in place of the day ones')
    parser.add_argument('--list-models', action='store_true', help='List selection without converting or writing files')
    parser.add_argument('--out', help='Output folder (default: extracted next to this script)')
    parser.add_argument('--duplicates', action='store_true', help='Keep duplicate sounds/textures: a copy under every name the game uses them with')
    args=parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be positive')
    if args.animation_limit is not None and args.animation_limit < 0:
        parser.error('--animation-limit cannot be negative')
    if args.textures_only and args.no_textures:
        parser.error('--textures-only cannot be combined with --no-textures')
    print("The Dog Island - asset extractor\n")
    iso = find_iso(args.iso)
    try:
        ctx = Context(iso)
    except (OSError, ValueError) as e:
        print("Could not open %s: %s" % (iso, e))
        return 1
    if not check_iso(ctx):
        print("%s is not The Dog Island (USA) (SLUS-21551)." % iso)
        return 1
    out = Path(args.out) if args.out else HERE / 'extracted'
    model_mode = args.models or args.list_models or args.textures_only or args.model_group or args.model or args.limit is not None or args.animation_limit is not None or args.no_animations or args.no_textures or args.night
    # a category named on the command line: no questions, only what was named
    named = [c for c, on in zip(CATEGORIES, (args.images, args.sounds, args.videos)) if on or args.all]
    quiet = bool(model_mode or named)
    chosen = named if quiet else [c for c in CATEGORIES if ask("Extract %s? [%s]" % (c[0], c[1]))]
    want_models = bool(model_mode or args.all) if quiet else ask('Extract 3D models (GLB, rigs, animations and deduplicated textures)? [~6.4 GiB + 37 MiB textures, ~20 minutes, 18 of them the breeds: --model-group picks what to export, --limit makes a small test]')
    global KEEP_DUPLICATES
    sounds = any(fn is extract_sounds for _, _, fn in chosen)
    if args.duplicates:
        KEEP_DUPLICATES = True
    elif not quiet and (sounds or want_models):
        KEEP_DUPLICATES = ask('Keep duplicate files? (the same sound or texture saved again under every name the game uses it with; '
                              'no = one copy each, listed in Sounds/index.tsv) [more disk space]')
    for name, _, fn in chosen:
        print("\nExtracting %s..." % name)
        stats = fn(ctx, out)
        for k, v in stats.items():
            print("  %-16s %d" % (k, v))
    errors = 0
    if want_models:
        stats = extract_models(ctx, out, groups=args.model_group or GROUPS, match=args.model,
                               limit=args.limit, animation_limit=0 if args.no_animations else args.animation_limit,
                               textures=not args.no_textures, textures_only=args.textures_only, list_only=args.list_models, night=args.night)
        for k,v in stats.items():
            print('  %-24s %d' % (k,v))
        errors = stats['errors']
    ctx.iso.f.close()
    print("\nDone. Files are in %s" % out)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
