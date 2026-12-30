"""Encoder child process for the SpotPlayer JS decoder.

Protocol on stdin (from the decoder):
  repeated frames: uint32le length + JSON header
    {"kind":"coded_setup","streams":[...],"verification":...}
    {"kind":"coded","index":N,"length":L,"key":bool}  followed by L raw bytes
    {"kind":"end"}

Packets are already compressed (video: AVCC NAL units, audio: raw AAC).
This encoder stream-copies them into MP4 (no re-encoding):

  * video AVCC -> Annex B temp file (SPS/PPS from extradata prepended),
    demuxed back with PyAV; a decode pass assigns presentation timestamps
    from frame POCs (B-frames!), then packets are muxed as-is.
  * audio raw AAC -> ADTS temp file, demuxed and muxed as-is.

Usage: python encoder.py <output.mp4>   (protocol on stdin)
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
from fractions import Fraction
from pathlib import Path


def _read_exact(f, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = f.read(n - len(data))
        if not chunk:
            raise EOFError("encoder stdin ended early")
        data += chunk
    return data


def read_protocol(f):
    """Yield ('setup', obj) | ('packet', index, data, key) | ('end', obj)."""
    while True:
        hdr = f.read(4)
        if len(hdr) < 4:
            return
        (ln,) = struct.unpack("<I", hdr)
        payload = _read_exact(f, ln)
        obj = json.loads(payload.decode("utf-8"))
        kind = obj.get("kind")
        if kind == "coded":
            data = _read_exact(f, int(obj["length"]))
            yield ("packet", obj["index"], data, bool(obj.get("key")))
        elif kind == "coded_setup":
            yield ("setup", obj)
        elif kind == "end":
            yield ("end", obj)
            return
        else:
            yield (str(kind), obj)


def avcc_to_annexb(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    while pos + 4 <= len(data):
        (nl,) = struct.unpack_from(">I", data, pos)
        if nl == 0 or pos + 4 + nl > len(data):
            break
        out += b"\x00\x00\x00\x01"
        out += data[pos + 4:pos + 4 + nl]
        pos += 4 + nl
    return bytes(out)


def parse_avcc_extradata(extra: bytes) -> tuple[list[bytes], list[bytes]]:
    if len(extra) < 7:
        return [], []
    num_sps = extra[5] & 0x1F
    pos = 6
    sps = []
    for _ in range(num_sps):
        (ln,) = struct.unpack_from(">H", extra, pos)
        pos += 2
        sps.append(extra[pos:pos + ln])
        pos += ln
    if pos >= len(extra):
        return sps, []
    num_pps = extra[pos]
    pos += 1
    pps = []
    for _ in range(num_pps):
        (ln,) = struct.unpack_from(">H", extra, pos)
        pos += 2
        pps.append(extra[pos:pos + ln])
        pos += ln
    return sps, pps


def adts_header(frame_len: int, sample_rate: int, channels: int) -> bytes:
    sf_index = {96000: 0, 88200: 1, 64000: 2, 48000: 3, 44100: 4, 32000: 5,
                24000: 6, 22050: 7, 16000: 8, 12000: 9, 11025: 10, 8000: 11}.get(sample_rate, 4)
    profile = 1  # AAC LC
    full_len = frame_len + 7
    return bytes([
        0xFF, 0xF1,
        (profile << 6) | (sf_index << 2) | (channels >> 2),
        ((channels & 3) << 6) | (full_len >> 11),
        (full_len >> 3) & 0xFF,
        ((full_len & 0x7) << 5) | 0x1F,
        0xFC,
    ])


def process_protocol(inp, out_path: Path) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    setup = None
    tmp_files: dict[int, object] = {}
    tmp_paths: dict[int, Path] = {}
    try:
        for item in read_protocol(inp):
            if item[0] == "setup":
                setup = item[1]
                break
        if setup is None:
            print("encoder: no coded_setup received", file=sys.stderr)
            return 1
        streams = {s["index"]: s for s in setup["streams"]}
        for idx, spec in streams.items():
            tf = tempfile.NamedTemporaryFile(
                suffix=".h264" if spec.get("type") == 0 else ".aac", delete=False
            )
            tmp_files[idx] = tf
            tmp_paths[idx] = Path(tf.name)
            if spec.get("type") == 0 and spec.get("extra"):
                sps, pps = parse_avcc_extradata(bytes.fromhex(spec["extra"]))
                for nal in sps + pps:
                    tf.write(b"\x00\x00\x00\x01" + nal)

        first_audio = True
        for item in read_protocol(inp):
            if item[0] == "end":
                break
            if item[0] != "packet":
                continue
            _, idx, data, _key = item
            spec = streams[idx]
            tf = tmp_files[idx]
            if spec.get("type") == 0:
                tf.write(avcc_to_annexb(data))
            else:
                if first_audio:
                    first_audio = False
                    if len(data) == 23 and b"Lavc" in data:
                        continue  # decoder metadata pseudo-packet, not a frame
                tf.write(adts_header(len(data), int(spec.get("sampleRate") or 48000), 2))
                tf.write(data)
        for tf in tmp_files.values():
            tf.close()

        mux(tmp_paths, streams, out_path)
        return 0
    finally:
        for p in tmp_paths.values():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def main() -> int:
    if len(sys.argv) >= 4 and sys.argv[1] == "--listen":
        # Used under Wine: the Windows decoder spawns a JS shim that
        # forwards its stdin over TCP to this listener.
        import socket

        port = int(sys.argv[2])
        out_path = Path(sys.argv[3])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", port))
            srv.listen(1)
            conn, _addr = srv.accept()
            with conn:
                with conn.makefile("rb") as inp:
                    return process_protocol(inp, out_path)
    if len(sys.argv) < 2:
        print("usage: encoder.py [--listen PORT] <output.mp4>", file=sys.stderr)
        return 2
    return process_protocol(sys.stdin.buffer, Path(sys.argv[1]))


def _sps_fps(extra: bytes) -> float | None:
    """Nominal fps from the SPS VUI timing_info (None if absent/unparsable).

    The container/DB duration is NOT frames/fps (audio runs longer),
    so deriving the frame step from duration drifts A/V sync badly.
    SPS timing_info gives the true constant frame rate.
    """
    try:
        sps_list, _pps = parse_avcc_extradata(extra)
        if not sps_list or len(sps_list[0]) < 2:
            return None
        data = sps_list[0][1:]  # skip NAL header byte
        # strip emulation-prevention bytes
        out = bytearray()
        i = 0
        while i < len(data):
            if i + 2 < len(data) and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 3:
                out += b"\x00\x00"
                i += 3
            else:
                out.append(data[i])
                i += 1
        pos = [0]

        def bit() -> int:
            b = (out[pos[0] // 8] >> (7 - pos[0] % 8)) & 1
            pos[0] += 1
            return b

        def bits(n: int) -> int:
            v = 0
            for _ in range(n):
                v = (v << 1) | bit()
            return v

        def ue() -> int:
            z = 0
            while bit() == 0:
                z += 1
            return (1 << z) - 1 + bits(z) if z else 0

        def se() -> int:
            v = ue()
            return (v + 1) // 2 if v % 2 else -(v // 2)

        profile = bits(8)
        bits(8)
        bits(8)
        ue()  # sps_id
        if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = ue()
            if chroma == 3:
                bit()
            ue()
            ue()
            bit()
            if bit():  # seq_scaling_matrix_present -> bail out (fallback)
                return None
        ue()  # log2_max_frame_num_minus4
        poc_type = ue()
        if poc_type == 0:
            ue()
        elif poc_type == 1:
            bit()
            se()
            se()
            for _ in range(ue()):
                se()
        ue()  # max_num_ref_frames
        bit()  # gaps_in_frame_num_value_allowed
        ue()
        ue()  # pic size
        if not bit():  # frame_mbs_only_flag == 0
            bit()
        bit()  # direct_8x8_inference_flag
        if bit():  # frame_cropping
            ue()
            ue()
            ue()
            ue()
        if not bit():  # vui_parameters_present_flag
            return None
        if bit():  # aspect_ratio_info_present
            if bits(8) == 255:
                bits(16)
                bits(16)
        if bit():
            bit()
        if bit():  # video_signal_type_present
            bits(3)
            bit()
            if bit():
                bits(8)
                bits(8)
                bits(8)
        if bit():  # chroma_loc_info_present
            ue()
            ue()
        if not bit():  # timing_info_present
            return None
        num_units = bits(32)
        time_scale = bits(32)
        if not num_units or not time_scale:
            return None
        fps = time_scale / (2 * num_units)
        # x264 VFR streams write a 90kHz timestamp clock here
        # (time_scale=180000, num_units=1) — not a frame rate. Only
        # accept plausible CFR rates (e.g. 48/2=24 from timing_info).
        if time_scale > 10000 or not (10.0 <= fps <= 120.0):
            return None
        return fps
    except Exception:
        return None


def _poc_presentation_indices(video_path: Path) -> list[int]:
    """Decode pass: map each demuxed packet (decode order) to its
    presentation index.

    Packets are fed with pts = decode_index * STEP.  The decoder emits
    frames in presentation order; each emitted frame keeps the pts of its
    source packet, so the emitted pts sequence is a permutation P where
    P[j] = decode index of presentation frame j.  The presentation index
    of packet k is therefore the inverse permutation: pres[k] = j where
    P[j] == k.
    """
    import av

    STEP = 1000
    container = av.open(str(video_path))
    dec = av.codec.context.CodecContext.create("h264", "r")
    emitted: list[int] = []  # P[j] values in emergence (presentation) order
    idx = 0
    try:
        for pkt in container.demux():
            pkt.pts = idx * STEP
            pkt.dts = idx * STEP
            pkt.duration = STEP
            idx += 1
            try:
                frames = dec.decode(pkt)
            except Exception:
                continue
            for fr in frames:
                if fr.pts is not None:
                    emitted.append(fr.pts // STEP)
        try:
            for fr in dec.decode(None):
                if fr.pts is not None:
                    emitted.append(fr.pts // STEP)
        except Exception:
            pass
    finally:
        container.close()
    pres = list(range(idx))
    for j, src in enumerate(emitted):
        if 0 <= src < len(pres):
            pres[src] = j
    return pres


def _patch_elst(path: Path) -> None:
    """Replace a movenc two-entry video edit list [empty, media] with a
    single media entry. movenc writes an empty entry for the initial
    PTS shift, which makes players present video shifted by the B-frame
    reorder delay vs audio. A single media_time entry presents frames
    at stored_pts - media_time == original presentation times."""
    import struct

    data = bytearray(path.read_bytes())

    def boxes(buf, start, end):
        i = start
        while i + 8 <= end:
            size, typ = struct.unpack_from(">I4s", buf, i)
            if size == 0:
                size = end - i
            yield i, size, typ.decode("latin1")
            if size <= 0:
                break
            i += size

    moov = next(((o, s) for o, s, t in boxes(data, 0, len(data)) if t == "moov"), None)
    if not moov:
        return
    moov_off, moov_size = moov
    stco_positions = []
    target = None
    for trak_off, trak_size, _ in [(o, s, t) for o, s, t in boxes(data, moov_off + 8, moov_off + moov_size) if t == "trak"]:
        for mdia_off, mdia_size, _ in [(o, s, t) for o, s, t in boxes(data, trak_off + 8, trak_off + trak_size) if t == "mdia"]:
            for minf_off, minf_size, _ in [(o, s, t) for o, s, t in boxes(data, mdia_off + 8, mdia_off + mdia_size) if t == "minf"]:
                for stbl_off, stbl_size, _ in [(o, s, t) for o, s, t in boxes(data, minf_off + 8, minf_off + minf_size) if t == "stbl"]:
                    for off, _sz, typ in boxes(data, stbl_off + 8, stbl_off + stbl_size):
                        if typ == "stco":
                            cnt = struct.unpack_from(">I", data, off + 12)[0]
                            stco_positions.append((off + 16, cnt, 4))
                        elif typ == "co64":
                            cnt = struct.unpack_from(">I", data, off + 12)[0]
                            stco_positions.append((off + 16, cnt, 8))
        if target is not None:
            continue
        edts = next(((o, s) for o, s, t in boxes(data, trak_off + 8, trak_off + trak_size) if t == "edts"), None)
        if not edts:
            continue
        e_off, e_size = edts
        elst = next(((o, s) for o, s, t in boxes(data, e_off + 8, e_off + e_size) if t == "elst"), None)
        if not elst:
            continue
        el_off, el_size = elst
        ver = data[el_off + 8]
        count = struct.unpack_from(">I", data, el_off + 12)[0]
        if count < 2:
            continue
        entries = []
        p = el_off + 16
        for _n in range(count):
            if ver == 1:
                dur, mt = struct.unpack_from(">Qq", data, p); rate = struct.unpack_from(">h", data, p + 16)[0]; p += 20
            else:
                dur, mt = struct.unpack_from(">Ii", data, p); rate = struct.unpack_from(">h", data, p + 8)[0]; p += 12
            entries.append((dur, mt, rate))
        if not entries or entries[0][1] != -1:
            continue
        media = [e for e in entries if e[1] >= 0]
        if media:
            target = (el_off, el_size, ver, media[0], e_off, trak_off)
    if target is None:
        return
    el_off, el_size, ver, media, e_off, trak_off = target
    if ver == 1:
        new_entry = struct.pack(">Qqhh", media[0], media[1], media[2], 0)
    else:
        new_entry = struct.pack(">Iihh", media[0] & 0xFFFFFFFF, media[1], media[2], 0)
    new_elst = struct.pack(">I4s", 16 + len(new_entry), b"elst") + bytes([ver, 0, 0, 0]) + struct.pack(">I", 1) + new_entry
    delta = len(new_elst) - el_size
    data[el_off:el_off + el_size] = new_elst
    for box_off in (e_off, trak_off, moov_off):
        old_size = struct.unpack_from(">I", data, box_off)[0]
        struct.pack_into(">I", data, box_off, old_size + delta)
    for entries_off, cnt, esz in stco_positions:
        base = entries_off + delta if entries_off > el_off else entries_off
        for k in range(cnt):
            pos = base + k * esz
            if esz == 4:
                val = struct.unpack_from(">I", data, pos)[0]
                struct.pack_into(">I", data, pos, val + delta)
            else:
                val = struct.unpack_from(">Q", data, pos)[0]
                struct.pack_into(">Q", data, pos, val + delta)
    path.write_bytes(bytes(data))


def mux(tmp_paths: dict[int, Path], streams: dict, out_path: Path) -> None:
    import av

    video_idx = next((i for i, s in streams.items() if s.get("type") == 0), None)
    audio_idx = next((i for i, s in streams.items() if s.get("type") == 1), None)

    pres: list[int] = []
    frame_step = 1
    video_tb = Fraction(1, 1200000)
    if video_idx is not None:
        pres = _poc_presentation_indices(tmp_paths[video_idx])
        vspec = streams[video_idx]
        frames = int(vspec.get("frames") or 0)
        duration = float(vspec.get("duration") or 0)
        if frames and duration:
            frame_step = max(1, round(duration / frames * 1200000))

    out = av.open(str(out_path), mode="w", format="mp4",
                  options={"movflags": "+faststart"})

    inputs: dict[int, object] = {}
    demuxers: dict[int, object] = {}
    out_streams: dict[int, object] = {}

    # Video: mux demuxed packets with POC presentation timestamps.
    if video_idx is not None:
        spec = streams[video_idx]
        container = av.open(str(tmp_paths[video_idx]))
        inputs[video_idx] = container
        src = container.streams.video[0]
        video_tb = src.time_base or video_tb
        if pres:
            frames = int(spec.get("frames") or 0)
            duration = float(spec.get("duration") or 0)
            fps = _sps_fps(bytes.fromhex(spec["extra"])) if spec.get("extra") else None
            avg_fps = (frames / duration) if (frames and duration) else None
            if fps and avg_fps and abs(fps - avg_fps) / avg_fps < 0.01:
                # SPS timing_info agrees with the container average:
                # use it as the exact constant rate. (When it disagrees
                # by >1% it is only the recorder's nominal setting and
                # using it would drift A/V sync linearly.)
                frame_step = max(1, round(1.0 / fps / float(video_tb)))
            elif frames and duration:
                frame_step = max(1, round(duration / frames / float(video_tb)))
        st = out.add_stream("h264")
        st.codec_context.width = int(spec.get("width") or src.codec_context.width)
        st.codec_context.height = int(spec.get("height") or src.codec_context.height)
        if spec.get("extra"):
            st.codec_context.extradata = bytes.fromhex(spec["extra"])
        try:
            st.time_base = video_tb
        except Exception:
            pass
        out_streams[video_idx] = st
        demuxers[video_idx] = container.demux()

    # Audio: mux demuxed ADTS packets as-is (correct timestamps from demuxer).
    if audio_idx is not None:
        spec = streams[audio_idx]
        container = av.open(str(tmp_paths[audio_idx]))
        inputs[audio_idx] = container
        src = container.streams.audio[0]
        st = out.add_stream("aac")
        try:
            st.codec_context.sample_rate = int(spec.get("sampleRate") or src.codec_context.sample_rate)
        except Exception:
            pass
        extra = spec.get("extra") or ""
        if len(extra) >= 4:
            try:
                st.codec_context.extradata = bytes.fromhex(extra[:4])
            except Exception:
                pass
        try:
            st.time_base = src.time_base
        except Exception:
            pass
        out_streams[audio_idx] = st
        demuxers[audio_idx] = container.demux()

    def take(idx):
        try:
            return next(demuxers[idx])
        except (StopIteration, av.FFmpegError):
            return None

    pending = {idx: take(idx) for idx in demuxers}
    pkt_index = {idx: 0 for idx in demuxers}  # per-stream decode-order counter
    # MP4 needs ctts >= 0. Shift PTS (not DTS) by the largest deficit:
    # movenc then writes an edit list with media_time == shift, so
    # presentation starts at 0 in sync with audio. (Shifting DTS
    # instead made the edit list present video ~2 frames early.)
    pts_shift = 0
    if pres:
        pts_shift = -min((pres[i] - i) * frame_step for i in range(len(pres)))

    src_tbs = {}
    for i, st_ in out_streams.items():
        try:
            src_tbs[i] = st_.time_base or Fraction(1, 90000)
        except Exception:
            src_tbs[i] = Fraction(1, 90000)

    def dts_seconds(idx, pkt):
        base = pkt.dts if pkt.dts is not None else pkt.pts or 0
        return base * float(src_tbs.get(idx, Fraction(1, 90000)))

    while any(p is not None for p in pending.values()):
        idx = min(
            (i for i, p in pending.items() if p is not None),
            key=lambda i: dts_seconds(i, pending[i]),
        )
        pkt = pending[idx]
        pending[idx] = take(idx)
        dst = out_streams[idx]
        if idx == video_idx:
            i = pkt_index[idx]
            pkt_index[idx] += 1
            p_idx = pres[i] if i < len(pres) else i
            pkt.stream = dst
            pkt.pts = p_idx * frame_step + pts_shift
            pkt.dts = i * frame_step
            pkt.duration = frame_step
        else:
            pkt.stream = dst
            # keep demuxer timestamps; rescale to dst tb if it differs
            try:
                if pkt.time_base != dst.time_base:
                    pkt.rescale_ts(dst.time_base, pkt.time_base)
            except Exception:
                pass
        try:
            out.mux_one(pkt)
        except av.FFmpegError:
            continue
    out.close()
    for c in inputs.values():
        c.close()
    try:
        _patch_elst(out_path)
    except Exception:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
