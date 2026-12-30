"""Fast-mode SpotPlayer (.spot) -> MP4 converter.

Reimplementation of the desktop app's conversion pipeline (its *behaviour*
and wire protocol), simplified as requested:

* ``inspect_inputs`` -- parse the 25-byte spot header (kind byte + 12-byte
  lid + 12-byte mid), look the file up in the user's SpotPlayer database
  (``licenses`` / ``downloads`` tables).
* Build the decoder envelope: decrypt ``runtime.bin`` (``SKY1`` magic +
  12-byte nonce + AES-256-GCM with the app's resource key, AAD = b\"SKY1\"),
  zlib-decompress, JSON assets.
* Spawn the bundled Node.js engine (SpotPlayer web decoder assets) with the
  loader script; it decrypts the .spot file and streams compressed packets
  into the encoder child process.
* The encoder child is the desktop app's own ``--encode`` mode
  (``SpotPlayerToMP4.exe --encode <tmp.mp4>``), which stream-copies packets
  into MP4 (mode ``fast`` -- no re-encoding, no playback verification).

Only files the user owns / is authorised to process should be converted.
The decoder assets (runtime.bin) are SpotPlayer's; they are not shipped in
this repository -- point the bot at your existing desktop-app folder.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Resource key + loader script: copied from the desktop app (same project).
RESOURCE_KEY = bytes.fromhex(
    "3ff8534b2ac7550ef680ef4db6075b5d20cf6134788b845301591c1b412a4a96"
)

LOADER = """
const vm=require('vm'),v8=require('v8');
v8.setFlagsFromString('--no-lazy --no-flush-bytecode');
(async()=>{
 let parts=[],size=0;
 for await(const chunk of process.stdin){size+=chunk.length;if(size>32*1024*1024)throw Error('Resource limit');parts.push(chunk);}
 const envelope=JSON.parse(Buffer.concat(parts).toString('utf8')),a=envelope.assets;
 if(a.tag!==v8.cachedDataVersionTag())throw Error('Runtime mismatch');
 globalThis.require=require;
 globalThis.__engineConfig=envelope.config;
 globalThis.__wasm=Buffer.from(a.wasm,'base64');
 const run=b=>{const s=new vm.Script(' '.repeat(b.n),{cachedData:Buffer.from(b.b,'base64')});if(s.cachedDataRejected)throw Error('Invalid runtime data');s.runInThisContext();};
 globalThis.__runWorker=copy=>run(copy?a.workerCopy:a.workerNative);
 run(a.reader);run(a.decoder);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""

# Wine variant: stdin pipes from Linux are unreliable under Wine
# (EBADF on process.stdin), so the envelope is read from a file whose
# path is passed as argv[1] (Windows Z: path).
LOADER_WINE = """
const vm=require('vm'),v8=require('v8'),fs=require('fs');
v8.setFlagsFromString('--no-lazy --no-flush-bytecode');
try{
 const envelope=JSON.parse(fs.readFileSync(process.argv[1],'utf8')),a=envelope.assets;
 if(a.tag!==v8.cachedDataVersionTag())throw Error('Runtime mismatch');
 globalThis.require=require;
 globalThis.__engineConfig=envelope.config;
 globalThis.__wasm=Buffer.from(a.wasm,'base64');
 const run=b=>{const s=new vm.Script(' '.repeat(b.n),{cachedData:Buffer.from(b.b,'base64')});if(s.cachedDataRejected)throw Error('Invalid runtime data');s.runInThisContext();};
 globalThis.__runWorker=copy=>run(copy?a.workerCopy:a.workerNative);
 run(a.reader);run(a.decoder);
}catch(e){console.error(e);process.exitCode=1;}
"""

HIDDEN = 134217728  # CREATE_NO_WINDOW on Windows


class ConversionError(RuntimeError):
    pass


def _hex(value) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def validate_database(db_path: Path) -> None:
    """Light structural check of a SpotPlayer database."""
    try:
        conn = _connect_ro(db_path)
        try:
            expected = {
                "licenses": {"lid", "did", "enc"},
                "downloads": {"lid", "mid", "cid", "low", "size", "name"},
                "courses": {"lid", "cid", "data"},
            }
            for table, cols in expected.items():
                rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
                actual = {r[1] for r in rows}
                if not cols.issubset(actual):
                    raise ConversionError("دیتابیس معتبر نیست یا ساختار آن پشتیبانی نمی‌شود.")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ConversionError("دیتابیس معتبر نیست یا ساختار آن پشتیبانی نمی‌شود.") from exc


def parse_spot_header(spot_path: Path) -> dict:
    with open(spot_path, "rb") as fh:
        head = fh.read(25)
    if len(head) < 25 or head[0] > 3:
        raise ConversionError("ساختار فایل انتخاب‌شده پشتیبانی نمی‌شود.")
    return {"kind": head[0], "lid": head[1:13], "mid": head[13:25]}


def _find_lesson_node(raw_data, mid_hex: str) -> dict | None:
    """Search parsed courses.data (flat or nested) for the lesson node."""
    try:
        data = json.loads(
            raw_data.decode("utf-8") if isinstance(raw_data, (bytes, bytearray)) else raw_data
        )
    except (ValueError, UnicodeDecodeError):
        return None

    def walk(node):
        if isinstance(node, dict):
            for key in ("_id", "id", "mid", "media_id"):
                val = node.get(key)
                if isinstance(val, str) and val.lower() == mid_hex:
                    return node
            for val in node.values():
                found = walk(val)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = walk(item)
                if found is not None:
                    return found
        return None

    return walk(data)


def inspect_inputs(db_path: Path, spot_path: Path) -> dict:
    """Build the decoder config for one .spot file from the user's database."""
    header = parse_spot_header(spot_path)
    lid, mid = header["lid"], header["mid"]
    try:
        conn = _connect_ro(db_path)
        try:
            lic = conn.execute(
                "SELECT did, enc FROM licenses WHERE lid=?", (lid,)
            ).fetchone()
            if lic is None:
                raise ConversionError("اطلاعات لایسنس در دیتابیس کامل نیست.")
            rows = conn.execute(
                "SELECT cid, low, size, name FROM downloads "
                "WHERE lid=? AND mid=?",
                (lid, mid),
            ).fetchall()
            if rows:
                cid, low, size, name = rows[0]
            else:
                # No downloads row (SpotPlayer DBs often have an empty
                # downloads table): take metadata from the courses tree,
                # like the desktop app -- size is stored as [low32, high32].
                crow = conn.execute(
                    "SELECT cid, data FROM courses WHERE lid=?", (lid,)
                ).fetchone()
                if crow is None:
                    raise ConversionError(
                        "این دیتابیس با فایل ویدیوی انتخاب‌شده تطابق ندارد."
                    )
                cid = crow[0]
                node = _find_lesson_node(crow[1], mid.hex())
                if node is None:
                    raise ConversionError(
                        "این دیتابیس با فایل ویدیوی انتخاب‌شده تطابق ندارد."
                    )
                name = node.get("name") or node.get("title") or "lesson"
                raw_size = node.get("size", 0)
                if isinstance(raw_size, (list, tuple)):
                    low = int(raw_size[0]) if raw_size else 0
                    high = int(raw_size[1]) if len(raw_size) > 1 else 0
                    size = low + (high << 32)
                else:
                    size = int(raw_size or 0)
                    low = size & 0xFFFFFFFF
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ConversionError(
            "دیتابیس معتبر نیست یا ساختار آن پشتیبانی نمی‌شود."
        ) from exc

    did_hex, enc_hex = _hex(lic[0]), _hex(lic[1])
    # The desktop app's inspect_inputs returns a FLAT dict; the JS decoder
    # reads config.size / config.duration / config.title at the root.
    duration = 0.0
    title = name
    try:
        _conn = _connect_ro(db_path)
        try:
            crow2 = _conn.execute(
                "SELECT data FROM courses WHERE lid=?", (lid,)
            ).fetchone()
        finally:
            _conn.close()
        if crow2 is not None:
            node2 = _find_lesson_node(crow2[0], mid.hex())
            if node2 is not None:
                if node2.get("name"):
                    title = node2["name"]
                if node2.get("time") is not None:
                    duration = float(node2["time"]) / 1000.0
    except Exception:
        pass
    return {
        "media": str(spot_path.resolve()),
        "did": did_hex,
        "enc": enc_hex,
        "size": int(size or 0),
        "duration": duration,
        "title": str(title or ""),
    }


def build_envelope(config: dict, runtime_bin: Path, node_exe: Path) -> tuple[list[str], bytes]:
    data = runtime_bin.read_bytes()
    if not data.startswith(b"SKY1"):
        raise ConversionError("runtime.bin معتبر نیست (magic نامطابق).")
    plain = AESGCM(RESOURCE_KEY).decrypt(data[4:16], data[16:], b"SKY1")
    assets = json.loads(zlib.decompress(plain))
    envelope = json.dumps(
        {"config": config, "assets": assets}, ensure_ascii=False
    ).encode("utf-8")
    return [str(node_exe), "-e", LOADER], envelope


class SpotConverter:
    def __init__(self, runtime_bin: Path, node_exe: Path, encoder_exe: Path):
        self.runtime_bin = runtime_bin
        self.node_exe = node_exe
        self.encoder_exe = encoder_exe
        self._procs: dict[int, subprocess.Popen] = {}

    def convert_fast(
        self,
        db_path: Path,
        spot_path: Path,
        output_path: Path,
        key: int = 0,
        status: Callable[[str], None] | None = None,
    ) -> None:
        """Convert one .spot file to MP4 (stream copy, mode='fast')."""
        encoder_py = Path(__file__).with_name("encoder.py")
        for label, p in [
            ("runtime.bin", self.runtime_bin),
            ("node.exe", self.node_exe),
            ("encoder.py", encoder_py),
        ]:
            if not p.exists():
                raise ConversionError(f"فایل مورد نیاز پیدا نشد: {label}: {p}")

        config = inspect_inputs(db_path, spot_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(
            prefix=".spot-convert-", dir=str(output_path.parent)
        ) as td:
            tmp_mp4 = Path(td) / "video.mp4"
            config["mode"] = "fast"
            # On Linux the decoder's V8 bytecode only runs under the
            # Windows Node binary (via Wine); the encoder child is then a
            # JS shim forwarding packets over TCP to our Python encoder.
            import shutil as _shutil

            use_wine = (
                sys.platform != "win32"
                and self.node_exe.suffix.lower() == ".exe"
                and _shutil.which("wine") is not None
            )
            enc_proc = None
            enc_log = None
            if use_wine:
                import socket as _socket

                shim_js = Path(__file__).with_name("decoder_shim.js")
                with _socket.socket() as _s:
                    _s.bind(("127.0.0.1", 0))
                    free_port = _s.getsockname()[1]

                def _win_path(p: Path) -> str:
                    return "Z:" + str(p.resolve()).replace("/", "\\")

                config["encoder"] = [_win_path(self.node_exe), _win_path(shim_js), str(free_port)]
                config["media"] = _win_path(Path(config["media"]))
            else:
                config["encoder"] = [sys.executable, str(encoder_py), str(tmp_mp4)]
            _cmd_from_envelope, envelope = build_envelope(config, self.runtime_bin, self.node_exe)
            if use_wine:
                env_file = Path(td) / "envelope.json"
                env_file.write_bytes(envelope)
                cmd = ["wine", str(self.node_exe), "-e", LOADER_WINE, _win_path(env_file)]
            else:
                cmd = _cmd_from_envelope
            log_path = Path(td) / "engine.log"
            if status:
                status("در حال تبدیل با حالت سریع…")
            out_log_path = Path(td) / "engine.out.log"
            with open(log_path, "wb") as log, open(out_log_path, "wb") as out_log:
                if use_wine:
                    enc_log = open(Path(td) / "encoder.log", "wb")
                    enc_proc = subprocess.Popen(
                        [sys.executable, str(encoder_py), "--listen", str(free_port), str(tmp_mp4)],
                        stdin=subprocess.DEVNULL,
                        stdout=enc_log,
                        stderr=enc_log,
                    )
                popen_kwargs: dict = {}
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = HIDDEN
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=out_log,
                    stderr=log,
                    **popen_kwargs,
                )
                self._procs[key] = proc
                try:
                    import threading

                    def _writer():
                        try:
                            proc.stdin.write(envelope)
                            proc.stdin.close()
                        except (BrokenPipeError, OSError):
                            pass

                    def _reader():
                        # Tail engine.out.log: under Wine, stdout pipes are
                        # buffered by the console layer, so progress lines
                        # only arrive reliably via a redirected file.
                        try:
                            with open(out_log_path, "rb") as fh:
                                while True:
                                    raw = fh.readline()
                                    if raw:
                                        line = raw.decode("utf-8", errors="ignore").strip()
                                        if line and status:
                                            status(line)
                                        continue
                                    if proc.poll() is not None:
                                        rest = fh.read()
                                        if rest:
                                            for raw2 in rest.splitlines():
                                                line = raw2.decode("utf-8", errors="ignore").strip()
                                                if line and status:
                                                    status(line)
                                        break
                                    time.sleep(0.3)
                        except (OSError, ValueError):
                            pass

                    wt = threading.Thread(target=_writer, daemon=True)
                    rt = threading.Thread(target=_reader, daemon=True)
                    writer_started = False
                    if use_wine:
                        # Envelope comes from a file; do not feed stdin
                        # (unreliable under Wine). Close it immediately.
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass
                    else:
                        wt.start()
                        writer_started = True
                    rt.start()
                    proc.wait()
                    if writer_started:
                        wt.join(timeout=10)
                    rt.join(timeout=10)
                    if enc_proc is not None:
                        try:
                            enc_proc.wait(timeout=300)
                        except subprocess.TimeoutExpired:
                            enc_proc.terminate()
                finally:
                    self._procs.pop(key, None)
                    if enc_log is not None:
                        try:
                            enc_log.close()
                        except OSError:
                            pass
            if proc.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size == 0:
                tail = ""
                try:
                    tail = log_path.read_text(encoding="utf-8", errors="ignore")[-500:]
                except OSError:
                    pass
                if use_wine:
                    try:
                        enc_tail = (Path(td) / "encoder.log").read_text(
                            encoding="utf-8", errors="ignore"
                        )[-500:]
                        if enc_tail.strip():
                            tail += "\n[encoder]\n" + enc_tail
                    except OSError:
                        pass
                if "Invalid runtime data" in tail or "Runtime mismatch" in tail:
                    raise ConversionError(
                        "نسخه/معماری Node سرور با بایت‌کد دیکدر سازگار نیست (Invalid runtime data). "
                        "باید دقیقاً Node v24.21.0 روی معماری x86_64 اجرا شود؛ "
                        f"فعلی: {self.node_exe} — با ./install.sh دوباره نصب کن و خروجی node --version و uname -m را چک کن."
                        + (f"\n{tail}" if tail.strip() else "")
                    )
                raise ConversionError(
                    "تبدیل انجام نشد. این جفت فایل ممکن است پشتیبانی نشود."
                    + (f"\n{tail}" if tail.strip() else "")
                )
            tmp_mp4.replace(output_path)

    def cancel(self, key: int) -> None:
        proc = self._procs.get(key)
        if proc is not None and proc.poll() is None:
            proc.terminate()
