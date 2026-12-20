#!/usr/bin/env python3
"""Recover an MP4 whose recorder was stopped before it wrote its index.

    python3 repair_mp4.py partie.mp4                  # repair in place
    python3 repair_mp4.py partie.mp4 --dry-run        # only analyse, change nothing
    python3 repair_mp4.py partie.mp4 -o repaired.mp4  # copy, leave the original alone
    python3 repair_mp4.py partie.mp4 --fps 30         # constant frame rate
    python3 repair_mp4.py partie.mp4 --duration 2792  # spread over this many seconds
    python3 repair_mp4.py partie.mp4 --size 2560x1600 # skip the resolution probing
    python3 repair_mp4.py partie.mp4 --headers-from good.mp4   # SPS/PPS of a good file
    python3 repair_mp4.py partie.mp4 --undo           # put the file back as it was

Symptom: "moov atom not found" when the video is opened. Versions of
record_game.py before the fragmented MP4 recorded with "+faststart" and
killed ffmpeg 20 s after the stop: for a long game ffmpeg was still
rewriting the file, and the index (the moov box: where each frame is and
when it is shown) was never written. The pictures are all there; this
tool rebuilds the index from them. Current recordings are fragmented MP4
and do not need it.

Only H.264 video written by ffmpeg (libx264 or any encoder with
--headers-from) is recovered. Sound, if any, is left out.

HOW

1. The mdat is walked as a chain of length-prefixed NAL units. Where the
   chain breaks (sound chunks, or the seam left by the interrupted
   "+faststart" pass, which had already moved the start of the file
   forward by the size of the moov), the next place where a valid chain
   starts is searched for and the walk resumes there. A stale copy of
   the beginning, also left by that pass, is recognised and dropped.
2. Across a real seam (frame_num not continuing) the frames that lost
   their references are dropped: up to the next keyframe after it, and
   the last two before it, which may straddle it.
3. The SPS/PPS headers are not in an MP4's mdat (they live in the lost
   moov). They are taken from the stream if present, from --headers-from,
   or regenerated: x264 writes all its options in the first frame, so
   encoding one frame with the same options gives the same headers. The
   resolution, which these options do not contain, is found by decoding
   the first frames with each common screen size: the right one decodes
   without errors.
4. Presentation order comes from the picture order counts (B-frames);
   times from --fps, --duration, or the "duration" of the .json of the
   same name (the recorder's sequence, which knows the real length), or
   --times for a list of the real time of each frame, for a capture with
   a varying frame rate.
5. A new moov, with 64-bit offsets, is appended at the end of the file
   and the mdat header right after ftyp is rewritten to cover the data
   (an old, useless moov, with --force, becomes a free box). Nothing else
   is changed: --undo restores those bytes and truncates the file to its
   former size, both kept in <file>.undo.json.
"""

import argparse
import json
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys

COMMON_SIZES = [
    "1920x1080", "2560x1440", "2560x1600", "1920x1200", "3840x2160", "1280x720",
    "1366x768", "1600x900", "1680x1050", "1440x900", "1536x864", "1280x800",
    "1280x1024", "1360x768", "2880x1800", "3440x1440", "2560x1080", "2256x1504",
    "2736x1824", "3000x2000", "2160x1440", "1600x1200", "1280x960", "1024x768",
    "800x600", "720x576", "720x480", "640x480", "3200x1800", "5120x1440",
]
X264_UUID = bytes.fromhex("dc45e9bde6d948b7962cd820d923eeef")
# x264 options that shape the SPS/PPS or the slice headers.
X264_KEEP = ["cabac", "ref", "deblock", "8x8dct", "chroma_qp_offset", "constrained_intra",
             "bframes", "b_pyramid", "weightb", "weightp", "open_gop", "keyint",
             "keyint_min", "interlaced", "bluray_compat", "intra_refresh", "crf", "qp"]
TIMESCALE = 90000
MAX_NAL = 64 << 20
SLICE, IDR, SEI, SPS, PPS, AUD, FILLER = 1, 5, 6, 7, 8, 9, 12
NAL_OK = (SLICE, IDR, SEI, SPS, PPS, AUD, FILLER)
# Start of a NAL as a regex: 4-byte length < 64 MiB, then a NAL header byte
# of an allowed type (forbidden bit clear).
CANDIDATE = re.compile(rb"(?=\x00[\x00-\x03]..[\x01\x21\x41\x61\x25\x45\x65\x06\x67\x68\x09\x0c])",
                       re.S)


# ---------------------------------------------------------------------
# Bit reading
# ---------------------------------------------------------------------
def unescape(b):
    """Remove the emulation-prevention bytes (00 00 03 -> 00 00)."""
    return re.sub(rb"\x00\x00\x03", b"\x00\x00", b)


class Bits:
    def __init__(self, data):
        self.b, self.p = unescape(data), 0

    def u(self, n):
        v = 0
        for _ in range(n):
            if self.p >> 3 >= len(self.b):
                raise ValueError("past the end")
            v = (v << 1) | ((self.b[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("bad exp-golomb")
        return (1 << z) - 1 + self.u(z)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def parse_sps(nal):
    r = Bits(nal[1:])
    d = {"profile": r.u(8)}
    r.u(8)
    d["level"] = r.u(8)
    r.ue()
    d["chroma"], d["separate_planes"] = 1, 0
    if d["profile"] in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        d["chroma"] = r.ue()
        if d["chroma"] == 3:
            d["separate_planes"] = r.u(1)
        r.ue(); r.ue(); r.u(1)
        if r.u(1):                                    # scaling matrices
            for i in range(8 if d["chroma"] != 3 else 12):
                if r.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + r.se() + 256) % 256
                        last = nxt or last
    d["log2_max_fn"] = r.ue() + 4
    d["poc_type"] = r.ue()
    if d["poc_type"] == 0:
        d["log2_max_poc_lsb"] = r.ue() + 4
    elif d["poc_type"] == 1:
        raise ValueError("POC type 1 is not supported")
    r.ue(); r.u(1)
    wmb, hmu = r.ue() + 1, r.ue() + 1
    d["frame_mbs_only"] = r.u(1)
    if not d["frame_mbs_only"]:
        r.u(1)
    r.u(1)
    w, h = wmb * 16, hmu * 16 * (2 - d["frame_mbs_only"])
    if r.u(1):                                        # cropping
        cl, cr, ct, cb = (r.ue() for _ in range(4))
        cx = 2 if d["chroma"] in (1, 2) else 1
        cy = (2 if d["chroma"] == 1 else 1) * (2 - d["frame_mbs_only"])
        w, h = w - cx * (cl + cr), h - cy * (ct + cb)
    d["width"], d["height"] = w, h
    return d


# ---------------------------------------------------------------------
# Walking the NAL units
# ---------------------------------------------------------------------
class Stream:
    def __init__(self, m, sps=None):
        self.m, self.size = m, len(m)
        self.set_sps(sps)

    def set_sps(self, sps):
        # Until the SPS is known, frame_num and POC are read with x264's
        # usual sizes; samples are re-read once it is.
        d = parse_sps(sps) if sps else {"log2_max_fn": 8, "poc_type": 0,
                                        "log2_max_poc_lsb": 8, "frame_mbs_only": 1,
                                        "separate_planes": 0}
        self.sps_info = d

    def nal_at(self, pos):
        """(length, header) of a plausible NAL at pos, else None."""
        if pos + 5 > self.size:
            return None
        m = self.m
        L = int.from_bytes(m[pos:pos + 4], "big")
        h = m[pos + 4]
        t, ref = h & 0x1F, (h >> 5) & 3
        if not 1 < L < MAX_NAL or h & 0x80 or t not in NAL_OK or pos + 4 + L > self.size:
            return None
        if (t == IDR and not ref) or (t in (SEI, AUD, FILLER) and ref) \
                or (t in (SPS, PPS) and not ref):
            return None
        if t in (SLICE, IDR):
            try:
                first_mb, st, pps_id = self.slice_head(pos)[:3]
            except ValueError:
                return None
            if st > 9 or pps_id > 3 or first_mb > 1 << 20 or (t == IDR and st % 5 not in (2, 4)):
                return None
        return L, h

    def slice_head(self, pos):
        """first_mb, slice_type, pps_id, frame_num, idr_pic_id, poc_lsb."""
        d = self.sps_info
        r = Bits(self.m[pos + 5:pos + 5 + 48])
        first_mb, st, pps_id = r.ue(), r.ue(), r.ue()
        if d["separate_planes"]:
            r.u(2)
        fn = r.u(d["log2_max_fn"])
        if not d["frame_mbs_only"] and r.u(1):
            r.u(1)
        idr = r.ue() if self.m[pos + 4] & 0x1F == IDR else None
        lsb = r.u(d["log2_max_poc_lsb"]) if d["poc_type"] == 0 else 0
        return first_mb, st, pps_id, fn, idr, lsb

    def walk(self, pos):
        out = []
        while True:
            n = self.nal_at(pos)
            if not n:
                return out, pos
            out.append((pos, n[0], n[1]))
            pos += 4 + n[0]

    def chains(self, start, end=None, min_len=4, progress=None):
        """Every run of valid NAL units from start on: [[(pos, len, hdr)…]…]."""
        end = end or self.size
        pos, found, window = start, [], 64 << 20
        while pos < end:
            if progress:
                progress(pos)
            chunk = self.m[pos:min(end, pos + window + 8)]
            hit = None
            for c in CANDIDATE.finditer(chunk):
                p = pos + c.start()
                if p >= end:
                    break
                nals, stop = self.walk(p)
                if len(nals) >= min_len or (nals and stop >= self.size - 4):
                    hit = (nals, stop)
                    break
            if hit:
                found.append(hit[0])
                pos = hit[1]
            else:
                pos += window
        return found


def samples_of(stream, nals):
    """Group NAL units into frames. Prefix units (SEI, AUD) go with the
    frame they precede; a slice with first_mb > 0 continues the frame."""
    out, pend = [], None
    for pos, L, h in nals:
        t = h & 0x1F
        if t not in (SLICE, IDR):
            pend = pos if pend is None else pend
            continue
        first_mb, st, _, fn, _, lsb = stream.slice_head(pos)
        if first_mb > 0 and out and pend is None:
            s = out[-1]
            s["size"] = pos + 4 + L - s["off"]
            continue
        start = pos if pend is None else pend
        pend = None
        out.append({"off": start, "size": pos + 4 + L - start, "idr": t == IDR,
                    "ref": (h >> 5) & 3, "fn": fn, "lsb": lsb, "type": st % 5})
    return out


def nal_units(m, s):
    """The NAL units (bytes) of a sample."""
    pos, end, out = s["off"], s["off"] + s["size"], []
    while pos < end:
        L = int.from_bytes(m[pos:pos + 4], "big")
        out.append(m[pos + 4:pos + 4 + L])
        pos += 4 + L
    return out


# ---------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------
def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def annexb_units(data):
    return [x.rstrip(b"\x00") for x in re.split(rb"\x00\x00\x01", data) if x.strip(b"\x00")]


def first_headers(units):
    sps = next((u for u in units if u[0] & 0x1F == SPS), None)
    pps = next((u for u in units if u[0] & 0x1F == PPS), None)
    return sps, pps


def headers_from_file(ffmpeg, path):
    out = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-map", "0:v:0", "-c", "copy",
                          "-frames:v", "1", "-bsf:v", "h264_mp4toannexb", "-f", "h264", "-"],
                         capture_output=True).stdout
    sps, pps = first_headers(annexb_units(out))
    if not (sps and pps):
        sys.exit("no H.264 headers found in %s" % path)
    return sps, pps


def x264_options(m, samples):
    """The options string x264 writes in a SEI of its first frame."""
    for s in samples[:50]:
        for u in nal_units(m, s):
            if u[0] & 0x1F == SEI:
                raw = unescape(u)
                i = raw.find(X264_UUID)
                if i >= 0:
                    text = raw[i + 16:].split(b"\x00")[0].decode("ascii", "replace")
                    if "options:" in text:
                        return text, dict(kv.split("=", 1) for kv in
                                          text.split("options:", 1)[1].split() if "=" in kv)
    return None, None


def headers_x264(ffmpeg, opts, w, h):
    if opts.get("cqm", "0") != "0":
        sys.exit("custom quantisation matrices: use --headers-from a good file")
    params = ["psy=0"] + ["%s=%s" % (k, opts[k]) for k in X264_KEEP if k in opts]
    if opts.get("rc") not in ("crf", "cqp") or "crf" not in opts and "qp" not in opts:
        params.append("bitrate=1000")
    cmd = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=%dx%d:rate=30" % (w, h),
           "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-x264-params", ":".join(params), "-bsf:v", "h264_mp4toannexb", "-f", "h264", "-"]
    r = subprocess.run(cmd, capture_output=True)
    sps, pps = first_headers(annexb_units(r.stdout))
    if not (sps and pps):
        sys.exit("could not regenerate the headers (ffmpeg with libx264 needed):\n"
                 + r.stderr.decode(errors="replace")[-800:])
    return sps, pps


def decode_errors(ffmpeg, m, sps, pps, samples):
    es = b"".join(b"\x00\x00\x00\x01" + u for u in [sps, pps])
    es += b"".join(b"\x00\x00\x00\x01" + u for s in samples for u in nal_units(m, s))
    r = subprocess.run([ffmpeg, "-v", "error", "-f", "h264", "-i", "-", "-f", "null", "-"],
                       input=es, capture_output=True)
    return len([x for x in r.stderr.splitlines() if x.strip()]) + (r.returncode != 0) * 100


# ---------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------
def box(kind, *content):
    body = b"".join(content)
    return struct.pack(">I", 8 + len(body)) + kind + body


def full(kind, version, flags, *content):
    return box(kind, struct.pack(">I", (version << 24) | flags), *content)


def runs(values):
    out = []
    for v in values:
        if out and out[-1][1] == v:
            out[-1][0] += 1
        else:
            out.append([1, v])
    return out


def compute_poc(seq, log2_max_poc_lsb, poc_type):
    if poc_type == 2:
        for i, s in enumerate(seq):
            s["poc"] = i
        return
    M, pm, pl = 1 << log2_max_poc_lsb, 0, 0
    for s in seq:
        if s["idr"]:
            pm = pl = 0
        lsb = s["lsb"]
        if lsb < pl and pl - lsb >= M // 2:
            msb = pm + M
        elif lsb > pl and lsb - pl > M // 2:
            msb = pm - M
        else:
            msb = pm
        s["poc"] = msb + lsb
        if s["ref"]:
            pm, pl = msb, lsb


def presentation_order(seq):
    """Decode indices in display order: by POC within each closed GOP."""
    order, gop = [], []
    for i, s in enumerate(seq):
        if s["idr"] and gop:
            order += sorted(gop, key=lambda k: seq[k]["poc"])
            gop = []
        gop.append(i)
    return order + sorted(gop, key=lambda k: seq[k]["poc"])


def build_moov(seq, order, times, sps, pps, width, height):
    n = len(seq)
    tick = [round((t - times[0]) * TIMESCALE) for t in times]
    for i in range(1, n):
        tick[i] = max(tick[i], tick[i - 1] + 1)
    pts = [0] * n
    for rank, i in enumerate(order):
        pts[i] = tick[rank]
    rank_of = {i: r for r, i in enumerate(order)}
    k = max(0, max(i - rank_of[i] for i in range(n)))   # reordering depth
    step = tick[1] - tick[0] if n > 1 else 3000
    dts = [tick[i - k] if i >= k else tick[0] - (k - i) * step for i in range(n)]
    base = dts[0]
    dts = [d - base for d in dts]
    pts = [p - base for p in pts]
    gaps = sorted(tick[i + 1] - tick[i] for i in range(n - 1)) or [3000]
    last_delta = gaps[len(gaps) // 2]
    deltas = [dts[i + 1] - dts[i] for i in range(n - 1)] + [last_delta]

    r = runs(deltas)
    stts = full(b"stts", 0, 0, struct.pack(">I", len(r)), *[struct.pack(">II", c, v) for c, v in r])
    r = runs([p - d for p, d in zip(pts, dts)])
    ctts = full(b"ctts", 0, 0, struct.pack(">I", len(r)), *[struct.pack(">II", c, v) for c, v in r])
    keys = [i + 1 for i, s in enumerate(seq) if s["idr"]]
    stss = full(b"stss", 0, 0, struct.pack(">I", len(keys)), *[struct.pack(">I", x) for x in keys])
    stsc = full(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, 1, 1))
    stsz = full(b"stsz", 0, 0, struct.pack(">II", 0, n), *[struct.pack(">I", s["size"]) for s in seq])
    co64 = full(b"co64", 0, 0, struct.pack(">I", n), *[struct.pack(">Q", s["off"]) for s in seq])
    avcc = box(b"avcC", bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]), struct.pack(">H", len(sps)),
               sps, b"\x01", struct.pack(">H", len(pps)), pps)
    avc1 = box(b"avc1", b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16
               + struct.pack(">HH", width, height) + struct.pack(">II", 0x480000, 0x480000)
               + b"\0" * 4 + struct.pack(">H", 1) + b"\0" * 32 + struct.pack(">Hh", 0x18, -1), avcc)
    stsd = full(b"stsd", 0, 0, struct.pack(">I", 1), avc1)
    stbl = box(b"stbl", stsd, stts, ctts, stss, stsc, stsz, co64)
    dinf = box(b"dinf", full(b"dref", 0, 0, struct.pack(">I", 1), full(b"url ", 0, 1)))
    minf = box(b"minf", full(b"vmhd", 0, 1, b"\0" * 8), dinf, stbl)
    first = min(pts)
    end = max(max(pts) + last_delta, dts[-1] + last_delta)
    mdhd = full(b"mdhd", 1, 0, struct.pack(">QQIQHH", 0, 0, TIMESCALE, end, 0x55C4, 0))
    hdlr = full(b"hdlr", 0, 0, b"\0" * 4 + b"vide" + b"\0" * 12 + b"VideoHandler\0")
    mdia = box(b"mdia", mdhd, hdlr, minf)
    mv = 1000
    shown = round((end - first) / TIMESCALE * mv)
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    tkhd = full(b"tkhd", 1, 3, struct.pack(">QQIIQ", 0, 0, 1, 0, shown) + b"\0" * 8
                + struct.pack(">hhHH", 0, 0, 0, 0) + matrix + struct.pack(">II", width << 16, height << 16))
    elst = full(b"elst", 1, 0, struct.pack(">IQqhh", 1, shown, first, 1, 0))
    trak = box(b"trak", tkhd, box(b"edts", elst), mdia)
    mvhd = full(b"mvhd", 1, 0, struct.pack(">QQIQ", 0, 0, mv, shown) + struct.pack(">IH", 0x10000, 0x100)
                + b"\0" * 10 + matrix + b"\0" * 24 + struct.pack(">I", 2))
    return box(b"moov", mvhd, trak), shown / mv


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------
def top_boxes(m):
    """[(pos, kind, size)] of the top-level boxes, as far as they chain."""
    out, pos, S = [], 0, len(m)
    while pos + 8 <= S:
        size, kind = struct.unpack(">I4s", m[pos:pos + 8])
        if size == 1 and pos + 16 <= S:
            size = struct.unpack(">Q", m[pos + 8:pos + 16])[0]
        elif size == 0:
            size = S - pos
        if size < 8 or not kind.isalnum() and kind not in (b"url ",):
            break
        out.append((pos, kind, size))
        pos += size
    return out


def undo(path):
    info_path = path + ".undo.json"
    if not os.path.exists(info_path):
        sys.exit("nothing to undo: %s not found" % info_path)
    info = json.load(open(info_path))
    with open(path, "r+b") as f:
        f.truncate(info["size"])
        for pos, old in info["patches"]:
            f.seek(pos)
            f.write(bytes.fromhex(old))
    os.remove(info_path)
    print("%s restored (%d bytes)" % (path, info["size"]))


def main():
    ap = argparse.ArgumentParser(description="Rebuild the index (moov) of an MP4 whose "
                                 "recorder was stopped too early.")
    ap.add_argument("video")
    ap.add_argument("-o", "--output", help="write a repaired copy here instead of in place")
    ap.add_argument("--fps", type=float, help="constant frame rate")
    ap.add_argument("--duration", type=float, help="spread the frames over this many seconds")
    ap.add_argument("--times", help="JSON list: real time in s of every frame, display order")
    ap.add_argument("--size", help="picture size WxH (default: probed)")
    ap.add_argument("--headers-from", help="a good MP4 made with the same settings: its SPS/PPS")
    ap.add_argument("--dry-run", action="store_true", help="analyse only, write nothing")
    ap.add_argument("--force", action="store_true", help="even if the file has a moov")
    ap.add_argument("--undo", action="store_true", help="undo an in-place repair")
    a = ap.parse_args()

    if a.undo:
        undo(a.video)
        return
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        sys.exit("ffmpeg not found: install it, or pip install imageio-ffmpeg")

    f = open(a.video, "rb")
    m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    S = len(m)
    boxes = top_boxes(m)
    if any(k == b"moov" for _, k, _ in boxes) and not a.force:
        sys.exit("%s already has an index (moov): nothing to repair. "
                 "If it still does not play, try --force." % a.video)
    data_start = boxes[0][2] if boxes and boxes[0][1] == b"ftyp" else 0
    data_end = next((p for p, k, _ in boxes if k == b"moov"), S)
    print("%s: %.2f GB, data from byte %d" % (a.video, S / 1e9, data_start))

    # 1. NAL chains
    stream = Stream(m)
    last = [0]

    def progress(pos):
        if pos - last[0] > 1 << 30:
            last[0] = pos
            print("\r  scanning… %d %%" % (100 * pos // S), end="", flush=True)

    chains = stream.chains(data_start + 8, data_end, progress=progress)
    print("\r  %d run(s) of NAL units" % len(chains) + " " * 20)
    if not chains:
        sys.exit("no H.264 data found")

    # 2. headers: in the stream, from a good file, or regenerated
    in_band = first_headers([m[p + 4:p + 4 + L] for c in chains for p, L, h in c
                             if h & 0x1F in (SPS, PPS)][:64])
    segs = [samples_of(stream, c) for c in chains]
    flat = [s for seg in segs for s in seg]
    first_idr = next((i for i, s in enumerate(flat) if s["idr"]), None)
    if first_idr is None:
        sys.exit("no keyframe found")
    probe = flat[first_idr:first_idr + 12]
    if all(in_band):
        sps, pps = in_band
        print("  headers: found in the stream")
    elif a.headers_from:
        sps, pps = headers_from_file(ffmpeg, a.headers_from)
        print("  headers: from %s" % a.headers_from)
    else:
        text, opts = x264_options(m, flat[first_idr:])
        if not opts:
            sys.exit("no x264 options in the stream: pass --headers-from a good MP4 "
                     "recorded with the same settings")
        print("  encoder: %s" % (text.split(" - ")[1] if " - " in text else text[:60]))
        sizes = [a.size] if a.size else COMMON_SIZES
        best = None
        for wh in sizes:
            w, h = map(int, wh.lower().split("x"))
            # A height too small also decodes cleanly (the rest of each
            # frame is ignored): once a size fits, try only taller ones
            # of the same width, and keep the tallest that fits.
            if best and best[0] == 0:
                bw, bh = map(int, best[1].split("x"))
                if w != bw or h <= bh:
                    continue
            cand = headers_x264(ffmpeg, opts, w, h)
            stream.set_sps(cand[0])
            try:
                errs = decode_errors(ffmpeg, m, cand[0], cand[1], probe)
            except ValueError:
                errs = 10 ** 6
            if best is None or errs < best[0] or errs == 0:
                best = (errs, wh, cand)
        errs, wh, (sps, pps) = best
        print("  size: %s%s" % (wh, "" if errs == 0 else
                                "  (! %d decoding errors: give --size or --headers-from)" % errs))
    info = parse_sps(sps)
    stream.set_sps(sps)
    width, height = info["width"], info["height"]
    errs = decode_errors(ffmpeg, m, sps, pps, probe)
    if errs:
        print("  ! the first frames decode with errors (%d): the picture may be damaged" % errs)

    # 3. frames, with the right frame_num / POC sizes now
    segs = [samples_of(stream, c) for c in chains]
    segs = [s for s in segs if s]
    # Stale copy of the beginning (left by an interrupted +faststart):
    # two runs starting with the same frame, keep the longer.
    by_head = {}
    for i, seg in enumerate(segs):
        s0 = seg[0]
        key = (s0["size"], bytes(m[s0["off"]:s0["off"] + min(s0["size"], 4096)]))
        by_head.setdefault(key, []).append(i)
    stale = set()
    for idx in by_head.values():
        keep = max(idx, key=lambda i: len(segs[i]))
        for i in idx:
            if i != keep:
                stale.add(i)
                print("  dropped a stale copy of %d frames at byte %d"
                      % (len(segs[i]), segs[i][0]["off"]))
    segs = [seg for i, seg in enumerate(segs) if i not in stale]

    max_fn = 1 << info["log2_max_fn"]
    # Few breaks (no sound in the file): each one is checked by decoding
    # across it. Many (sound chunks between the frames): frame_num only.
    check = len(segs) <= 30

    def clean_join(seq, seg):
        g = max(i for i, s in enumerate(seq) if s["idr"])
        before = seq[g:]
        # The last frames before a seam are the damaged ones: compare
        # with the run without them (what a seam would keep).
        return (decode_errors(ffmpeg, m, sps, pps, before + seg[:8])
                <= decode_errors(ffmpeg, m, sps, pps, before[:-2]))

    seq, last_ref_fn, lost = [], None, 0
    for seg in segs:
        follows = seg[0]["idr"] or (seq and last_ref_fn is not None and seg[0]["fn"] in (
            (last_ref_fn + 1) % max_fn, last_ref_fn))
        if follows and seq and check and not clean_join(seq, seg):
            follows = False
        k0 = 0
        if not follows:
            # A real seam (or the start): frames before the next keyframe
            # lost their references; the last two before it may straddle it.
            cut = min(2, len(seq))
            if cut:
                del seq[-cut:]
            k0 = next((k for k, s in enumerate(seg) if s["idr"]), len(seg))
            lost += cut + k0
            if cut + k0:
                print("  seam at byte %d: %d frame(s) dropped" % (seg[0]["off"], cut + k0))
        for s in seg[k0:]:
            seq.append(s)
            if s["ref"]:
                last_ref_fn = s["fn"]
    n = len(seq)
    if n < 2:
        sys.exit("not enough frames to rebuild")
    if any(s["off"] < data_start + 16 for s in seq):
        sys.exit("frames overlap the file header: cannot rebuild in place")
    compute_poc(seq, info.get("log2_max_poc_lsb", 4), info["poc_type"])
    order = presentation_order(seq)

    # 4. times
    if a.times:
        times = json.load(open(a.times))
        if len(times) != n:
            sys.exit("--times has %d entries for %d frames" % (len(times), n))
        how = "times from %s" % a.times
    else:
        duration, how = a.duration, "--duration"
        if a.fps:
            duration, how = n / a.fps, "--fps %g" % a.fps
        if not duration:
            seq_json = os.path.splitext(a.video)[0] + ".json"
            try:
                duration = float(json.load(open(seq_json))["duration"])
                how = "duration of %s" % os.path.basename(seq_json)
            except (OSError, ValueError, KeyError, TypeError):
                duration, how = n / 30.0, "30 fps (no .json beside it: give --fps or --duration)"
        times = [i * duration / n for i in range(n)]
    print("  %d frames, %d lost, %dx%d, timing: %s" % (n, lost, width, height, how))
    if not a.times:
        print("  ! the real time of each frame was in the lost index: frames are spread"
              " evenly.\n    If the capture dropped frames, the controls drift from the"
              " picture in places.")

    moov, length = build_moov(seq, order, times, sps, pps, width, height)
    print("  new index: %d bytes, video %.1f s (%.2f fps)" % (len(moov), length, n / length))
    if a.dry_run:
        print("dry run: nothing written")
        return

    # 5. write: mdat header over the data, what follows it (an old moov)
    # turned into a free box, the new moov appended.
    patches = [(data_start, struct.pack(">I4sQ", 1, b"mdat", data_end - data_start))]
    if data_end < S:
        if S - data_end >= 1 << 32:
            sys.exit("%d bytes after the data: cannot keep them" % (S - data_end))
        patches.append((data_end, struct.pack(">I4s", S - data_end, b"free")))
    target = a.video
    if a.output:
        print("copying to %s…" % a.output)
        m.close()
        f.close()
        shutil.copyfile(a.video, a.output)
        target = a.output
    else:
        m.close()
        f.close()
        info_path = target + ".undo.json"
        if os.path.exists(info_path):
            sys.exit("%s exists: a repair was already made (--undo first)" % info_path)
        old = []
        with open(target, "rb") as g:
            for pos, new in patches:
                g.seek(pos)
                old.append((pos, g.read(len(new)).hex()))
        with open(info_path, "w") as g:
            json.dump({"size": S, "patches": old}, g)
    with open(target, "r+b") as g:
        for pos, new in patches:
            g.seek(pos)
            g.write(new)
        g.seek(S)
        g.write(moov)
    errs = subprocess.run([ffmpeg, "-v", "error", "-i", target, "-t", "5", "-f", "null", "-"],
                          capture_output=True).stderr.decode(errors="replace").strip()
    print("repaired: %s%s" % (target, "" if not errs else "\n  ffmpeg says: " + errs[:400]))
    if not a.output:
        print("to undo: python3 %s %s --undo" % (os.path.basename(sys.argv[0]), target))


if __name__ == "__main__":
    main()
