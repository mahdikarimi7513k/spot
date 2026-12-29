from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


def _path(env: str, default: Path) -> Path:
    raw = os.getenv(env)
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (BASE_DIR / p)
    return default


# Defaults baked in so the server installer only asks for BOT_TOKEN + ADMIN_ID.
DEFAULT_API_ID = 20293679
DEFAULT_API_HASH = "e79617d740ae6defd2bb3e1d6d9d77d0"


def _first_existing(env: str, candidates: list[Path]) -> Path:
    raw = os.getenv(env)
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (BASE_DIR / p)
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]



@dataclass(frozen=True)
class Config:
    token: str
    admin_id: int
    data_dir: Path
    runtime_bin: Path
    node_exe: Path
    encoder_exe: Path
    bot_api_base_url: str | None
    max_concurrent: int
    api_id: int | None
    api_hash: str | None

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("BOT_TOKEN is not set. Copy .env.example to .env and fill it.")
        upstream = _path("UPSTREAM_DIR", BASE_DIR / "upstream")
        internal = upstream / "_internal"
        runtime_bin = _first_existing(
            "SPOT_RUNTIME_BIN",
            [BASE_DIR / "runtime.bin", internal / "runtime.bin"],
        )
        node_exe = _first_existing(
            "SPOT_NODE_EXE",
            [
                BASE_DIR / "node" / "bin" / "node",
                BASE_DIR / "node.exe",
                BASE_DIR / "node" / "node.exe",
                internal / "runtime" / "node.exe",
                internal / "runtime" / "node",
            ],
        )
        raw_api_id = os.getenv("API_ID", "").strip()
        return cls(
            token=token,
            admin_id=int(os.getenv("ADMIN_ID", "6075131517")),
            data_dir=_path("DATA_DIR", BASE_DIR / "data"),
            runtime_bin=runtime_bin,
            node_exe=node_exe,
            encoder_exe=_path("SPOT_ENCODER_EXE", upstream / "SpotPlayerToMP4.exe"),
            bot_api_base_url=os.getenv("BOT_API_BASE_URL") or None,
            max_concurrent=max(1, int(os.getenv("MAX_CONCURRENT_CONVERSIONS", "2"))),
            api_id=int(raw_api_id) if raw_api_id.isdigit() else DEFAULT_API_ID,
            api_hash=os.getenv("API_HASH") or DEFAULT_API_HASH,
        )

    def check_runtime(self) -> list[str]:
        missing = []
        for label, p in [
            ("runtime.bin", self.runtime_bin),
            ("node (bin)", self.node_exe),
            ("encoder.py", BASE_DIR / "spotplayer_bot" / "encoder.py"),
        ]:
            if not p.exists():
                missing.append(f"{label}: {p}")
        return missing

    def user_dir(self, user_id: int) -> Path:
        d = self.data_dir / "users" / str(user_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def user_db_path(self, user_id: int) -> Path | None:
        dbdir = self.data_dir / "users" / str(user_id) / "db"
        if not dbdir.exists():
            return None
        for p in sorted(dbdir.glob("*.db*")):
            return p
        for p in sorted(dbdir.glob("*.sqlite*")):
            return p
        return None
