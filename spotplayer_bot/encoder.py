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
            if frames and duration:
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
    # MP4 needs ctts >= 0: shift video dts by the largest pts deficit.
    min_ctts = 0
    if pres:
        min_ctts = min((pres[i] - i) * frame_step for i in range(len(pres)))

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
            pkt.pts = p_idx * frame_step
            pkt.dts = i * frame_step + min_ctts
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


if __name__ == "__main__":
    raise SystemExit(main())
