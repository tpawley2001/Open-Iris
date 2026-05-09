from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles


APP_ROOT = Path(__file__).resolve().parent
STATIC_DIR = APP_ROOT / "static"

CAMERA_CONFIG_PATH = Path(os.getenv("CAMERA_CONFIG_PATH", "/data/cameras.yaml"))
MEDIAMTX_CONFIG_PATH = Path(os.getenv("MEDIAMTX_CONFIG_PATH", "/data/mediamtx.generated.yml"))
MEDIAMTX_PUBLIC_BASE_URL = os.getenv("MEDIAMTX_PUBLIC_BASE_URL", "").rstrip("/")
MEDIAMTX_RTSP_ADDRESS = os.getenv("MEDIAMTX_RTSP_ADDRESS", ":19554")
MEDIAMTX_HLS_ADDRESS = os.getenv("MEDIAMTX_HLS_ADDRESS", ":18991")
MEDIAMTX_API_ADDRESS = os.getenv("MEDIAMTX_API_ADDRESS", ":19997")
CODEPROJECTAI_URL = os.getenv("CODEPROJECTAI_URL", "http://localhost:32168").rstrip("/")
RECORDING_STATE_PATH = Path(os.getenv("RECORDING_STATE_PATH", "/data/recording-state.json"))
RECORDINGS_DIR = Path(os.getenv("RECORDINGS_DIR", "/data/recordings/hd"))
SUB_RECORDINGS_DIR = Path(os.getenv("SUB_RECORDINGS_DIR", "/data/recordings/sub"))
PREROLL_DIR = Path(os.getenv("PREROLL_DIR", "/data/preroll"))
EVENTS_INDEX_PATH = Path(os.getenv("EVENTS_INDEX_PATH", "/data/recordings-index.json"))
SUB_EVENTS_INDEX_PATH = Path(os.getenv("SUB_EVENTS_INDEX_PATH", "/data/sub-recordings-index.json"))
DEFAULT_SCAN_CIDR = os.getenv("DEFAULT_SCAN_CIDR", "192.168.1.0/24")
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
BLUE_NVR_USERNAME = os.getenv("BLUE_NVR_USERNAME", "").strip()
BLUE_NVR_PASSWORD = os.getenv("BLUE_NVR_PASSWORD", "").strip()
RETENTION_CHECK_INTERVAL = int(os.getenv("RETENTION_CHECK_INTERVAL", "3600"))
HEALTH_CHECK_INTERVAL = int(os.getenv("HEALTH_CHECK_INTERVAL", "30"))

PREROLL_SEGMENT_SECONDS = 5
SNAPSHOT_CACHE: dict[str, tuple[float, bytes]] = {}
SNAPSHOT_CACHE_TTL = 10.0

DEFAULT_DETECTION: dict[str, Any] = {
    "enabled": False,
    "labels": ["person"],
    "min_confidence": 0.5,
    "cooldown_seconds": 20,
    "poll_interval_seconds": 3,
    "webhook_url": None,
}

DEFAULT_RECORDING: dict[str, Any] = {
    "enabled": True,
    "segment_seconds": 60,
    "mode": "motion",
    "retention_days": 30,
    "pre_roll_seconds": 0,
}

DEFAULT_PTZ: dict[str, Any] = {
    "enabled": False,
    "type": "hikvision",
    "base_url": None,
    "username": None,
    "password": None,
}

CAMERA_PORT_HINTS = {
    80: "http",
    443: "https",
    554: "rtsp",
    8000: "camera-http",
    8080: "camera-http-alt",
    8554: "rtsp-alt",
    8899: "onvif-alt",
}

_cameras_cache: list[dict[str, Any]] | None = None
_cameras_config_mtime: float = 0.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def slugify(value: str) -> str:
    lowered = value.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return slug or "camera"


def infer_camera_brand(server_hint: str) -> str | None:
    hint = server_hint.lower()
    for brand in ("hikvision", "dahua", "reolink", "amcrest", "axis", "uniview", "ubiquiti"):
        if brand in hint:
            return brand.title()
    return None


def infer_ptz_base_url(rtsp_url: str) -> str | None:
    match = re.match(r"rtsp://(?:[^@]+@)?([^:/]+)", rtsp_url)
    if match:
        return f"http://{match.group(1)}"
    return None


def default_snapshot_url(ip: str, open_ports: list[int]) -> str | None:
    if 80 in open_ports:
        return f"http://{ip}/cgi-bin/snapshot.cgi"
    if 8080 in open_ports:
        return f"http://{ip}:8080/cgi-bin/snapshot.cgi"
    return None


def auth_enabled() -> bool:
    return bool(BLUE_NVR_USERNAME and BLUE_NVR_PASSWORD)


def unauthorized() -> Response:
    return Response(
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="OpenIris"'},
    )


async def rtsp_snapshot_ffmpeg(rtsp_url: str) -> bytes | None:
    cmd = [
        FFMPEG_BIN,
        "-hide_banner", "-loglevel", "warning",
        "-rtsp_transport", "tcp",
        "-i", rtsp_url,
        "-frames:v", "1",
        "-f", "image2",
        "-vcodec", "mjpeg",
        "pipe:1",
    ]
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        if proc.returncode == 0 and stdout:
            return stdout
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
    except Exception:
        pass
    return None


async def send_webhook(webhook_url: str, camera: dict[str, Any], detection: dict[str, Any]) -> None:
    payload = {
        "camera_id": camera["id"],
        "camera_name": camera["name"],
        "event": "motion_detected",
        "detection": detection,
        "timestamp": utc_now().isoformat(),
    }
    try:
        async with httpx.AsyncClient() as client:
            await client.post(webhook_url, json=payload, timeout=10.0)
    except Exception:
        pass


class MotionRecorder:
    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.state: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            self.state = {}
            return
        with self.state_path.open("r", encoding="utf-8") as handle:
            self.state = json.load(handle)

    async def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            with self.state_path.open("w", encoding="utf-8") as handle:
                json.dump(self.state, handle, indent=2)

    async def ensure_camera(self, camera_id: str) -> None:
        if camera_id not in self.state:
            self.state[camera_id] = {
                "recording": False,
                "last_motion_at": None,
                "last_stop_at": None,
                "last_detection": None,
                "last_error": None,
                "last_error_at": None,
            }
            await self.save()

    async def mark_motion(self, camera_id: str, detection: dict[str, Any], recording: bool) -> None:
        await self.ensure_camera(camera_id)
        entry = self.state[camera_id]
        entry["recording"] = recording
        entry["last_motion_at"] = utc_now().isoformat()
        entry["last_detection"] = detection
        entry["last_error"] = None
        entry["last_error_at"] = None
        await self.save()

    async def stop_recording(self, camera_id: str) -> None:
        await self.ensure_camera(camera_id)
        entry = self.state[camera_id]
        entry["recording"] = False
        entry["last_stop_at"] = utc_now().isoformat()
        await self.save()

    async def note_error(self, camera_id: str, error: str) -> None:
        await self.ensure_camera(camera_id)
        entry = self.state[camera_id]
        entry["last_error"] = error
        entry["last_error_at"] = utc_now().isoformat()
        await self.save()

    async def clear_error(self, camera_id: str) -> None:
        await self.ensure_camera(camera_id)
        entry = self.state[camera_id]
        entry["last_error"] = None
        entry["last_error_at"] = None
        await self.save()

    async def snapshot(self) -> dict[str, dict[str, Any]]:
        return self.state


class RecordingCatalog:
    def __init__(self, index_path: Path, recordings_dir: Path) -> None:
        self.index_path = index_path
        self.recordings_dir = recordings_dir
        self.events: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self.load()

    def load(self) -> None:
        if not self.index_path.exists():
            self.events = []
            return
        with self.index_path.open("r", encoding="utf-8") as handle:
            self.events = json.load(handle)

    async def save(self) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            with self.index_path.open("w", encoding="utf-8") as handle:
                json.dump(self.events, handle, indent=2)

    async def start_event(self, camera: dict[str, Any], event_id: str, event_dir: Path, trigger: str = "") -> None:
        relative_dir = event_dir.relative_to(self.recordings_dir).as_posix()
        event = {
            "event_id": event_id,
            "camera_id": camera["id"],
            "camera_name": camera["name"],
            "status": "recording",
            "trigger": trigger,
            "started_at": utc_now().isoformat(),
            "stopped_at": None,
            "event_dir": relative_dir,
            "files": [],
        }
        self.events.insert(0, event)
        await self.save()

    async def finalize_event(self, event_id: str, status: str) -> None:
        for event in self.events:
            if event["event_id"] != event_id:
                continue
            event["status"] = status
            event["stopped_at"] = utc_now().isoformat()
            event["files"] = self._event_files(event["event_dir"])
            await self.save()
            return

    def _event_files(self, event_dir: str) -> list[str]:
        directory = self.recordings_dir / Path(event_dir)
        if not directory.exists():
            return []
        files = sorted(directory.glob("*.mp4"))
        return [path.relative_to(self.recordings_dir).as_posix() for path in files]

    def list_events(
        self,
        limit: int = 50,
        camera_id: str | None = None,
        date: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        filtered = self.events
        if camera_id:
            filtered = [e for e in filtered if e.get("camera_id") == camera_id]
        if date:
            filtered = [e for e in filtered if (e.get("started_at") or "").startswith(date)]
        if status:
            filtered = [e for e in filtered if e.get("status") == status]
        events = filtered[: max(limit, 1)]
        enriched: list[dict[str, Any]] = []
        for event in events:
            entry = dict(event)
            entry["clips"] = [
                {
                    "name": Path(rp).name,
                    "path": rp,
                    "url": f"/recordings/{rp}",
                }
                for rp in event.get("files", [])
            ]
            enriched.append(entry)
        return enriched


@dataclass
class RecordingSession:
    camera_id: str
    event_id: str
    event_dir: Path
    process: asyncio.subprocess.Process


class RecordingManager:
    def __init__(self, recordings_dir: Path, catalog: RecordingCatalog) -> None:
        self.recordings_dir = recordings_dir
        self.catalog = catalog
        self.active: dict[str, RecordingSession] = {}

    async def ensure_recording(self, camera: dict[str, Any], rtsp_url_override: str | None = None, trigger: str = "") -> tuple[bool, str | None]:
        existing = self.active.get(camera["id"])
        if existing and existing.process.returncode is None:
            return True, None

        event_id = f"{utc_now().strftime('%Y%m%dT%H%M%S%fZ')}-{camera['id']}"
        event_dir = self.recordings_dir / camera["id"] / event_id
        event_dir.mkdir(parents=True, exist_ok=True)

        output_pattern = event_dir / "clip-%Y%m%d-%H%M%S.mp4"
        segment_seconds = max(int(camera["record"]["segment_seconds"]), 10)
        rtsp_src = rtsp_url_override or camera["rtsp_url"]
        command = [
            FFMPEG_BIN,
            "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", rtsp_src,
            "-map", "0:v", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac", "-b:a", "64k",
            "-f", "segment",
            "-segment_time", str(segment_seconds),
            "-segment_format", "mp4",
            "-segment_format_options", "movflags=+faststart",
            "-strftime", "1",
            str(output_pattern),
        ]

        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        session = RecordingSession(
            camera_id=camera["id"],
            event_id=event_id,
            event_dir=event_dir,
            process=process,
        )
        self.active[camera["id"]] = session
        await self.catalog.start_event(camera, event_id, event_dir, trigger=trigger)

        await asyncio.sleep(0.5)
        if process.returncode is not None:
            self.active.pop(camera["id"], None)
            await self.catalog.finalize_event(event_id, "failed")
            return False, "ffmpeg exited immediately while starting the recorder."

        return True, None

    async def stop_recording(self, camera_id: str) -> None:
        session = self.active.pop(camera_id, None)
        if session is None:
            return

        if session.process.returncode is None and session.process.stdin is not None:
            session.process.stdin.write(b"q\n")
            await session.process.stdin.drain()

        try:
            await asyncio.wait_for(session.process.wait(), timeout=10)
        except asyncio.TimeoutError:
            session.process.terminate()
            try:
                await asyncio.wait_for(session.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                session.process.kill()
                await session.process.wait()

        status = "completed" if session.process.returncode == 0 else "failed"
        await self.catalog.finalize_event(session.event_id, status)

    async def refresh(self) -> None:
        for camera_id, session in list(self.active.items()):
            if session.process.returncode is None:
                continue
            self.active.pop(camera_id, None)
            status = "completed" if session.process.returncode == 0 else "failed"
            await self.catalog.finalize_event(session.event_id, status)

    def is_recording(self, camera_id: str) -> bool:
        session = self.active.get(camera_id)
        return bool(session and session.process.returncode is None)

    async def stop_all(self) -> None:
        for camera_id in list(self.active):
            await self.stop_recording(camera_id)


@dataclass
class PreRollSession:
    camera_id: str
    preroll_dir: Path
    process: asyncio.subprocess.Process


class PreRollManager:
    def __init__(self) -> None:
        self.active: dict[str, PreRollSession] = {}
        PREROLL_DIR.mkdir(parents=True, exist_ok=True)

    async def ensure_running(self, camera: dict[str, Any]) -> None:
        camera_id = camera["id"]
        pre_roll = int(camera["record"].get("pre_roll_seconds", 0))
        if pre_roll <= 0:
            return

        session = self.active.get(camera_id)
        if session and session.process.returncode is None:
            return

        preroll_dir = PREROLL_DIR / camera_id
        preroll_dir.mkdir(parents=True, exist_ok=True)

        num_slots = max(2, -(-pre_roll // PREROLL_SEGMENT_SECONDS) + 1)

        cmd = [
            FFMPEG_BIN,
            "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", camera["rtsp_url"],
            "-map", "0", "-c", "copy",
            "-f", "segment",
            "-segment_time", str(PREROLL_SEGMENT_SECONDS),
            "-segment_format", "mp4",
            "-segment_wrap", str(num_slots),
            "-reset_timestamps", "1",
            str(preroll_dir / "%d.mp4"),
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        self.active[camera_id] = PreRollSession(
            camera_id=camera_id,
            preroll_dir=preroll_dir,
            process=proc,
        )

    async def copy_preroll_to_event(
        self,
        camera_id: str,
        event_dir: Path,
        pre_roll_seconds: int,
    ) -> None:
        preroll_dir = PREROLL_DIR / camera_id
        if not preroll_dir.exists():
            return
        clips = sorted(preroll_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if not clips:
            return
        cutoff = utc_now().timestamp() - pre_roll_seconds - 2
        relevant = [c for c in clips if c.stat().st_mtime >= cutoff]
        for i, clip in enumerate(relevant):
            dest = event_dir / f"preroll-{i:03d}.mp4"
            with suppress(OSError):
                shutil.copy2(clip, dest)

    async def stop_camera(self, camera_id: str) -> None:
        session = self.active.pop(camera_id, None)
        if not session:
            return
        if session.process.returncode is None:
            if session.process.stdin:
                session.process.stdin.write(b"q\n")
                await session.process.stdin.drain()
            try:
                await asyncio.wait_for(session.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                session.process.kill()
                await session.process.wait()

    async def refresh(self) -> None:
        for camera_id, session in list(self.active.items()):
            if session.process.returncode is not None:
                self.active.pop(camera_id, None)

    async def stop_all(self) -> None:
        for camera_id in list(self.active):
            await self.stop_camera(camera_id)


class RetentionManager:
    def __init__(self, recordings_dir: Path, catalog: RecordingCatalog) -> None:
        self.recordings_dir = recordings_dir
        self.catalog = catalog

    async def prune(self, cameras: list[dict[str, Any]]) -> int:
        deleted_files = 0
        camera_retention = {
            c["id"]: max(int(c["record"].get("retention_days", 30)), 1)
            for c in cameras
        }

        for camera_id, retention_days in camera_retention.items():
            cutoff = utc_now() - timedelta(days=retention_days)
            camera_dir = self.recordings_dir / camera_id
            if not camera_dir.exists():
                continue
            for event_dir in list(camera_dir.iterdir()):
                if not event_dir.is_dir():
                    continue
                dir_mtime = datetime.fromtimestamp(event_dir.stat().st_mtime, tz=timezone.utc)
                if dir_mtime >= cutoff:
                    continue
                for f in event_dir.glob("*.mp4"):
                    with suppress(OSError):
                        f.unlink()
                        deleted_files += 1
                with suppress(OSError):
                    event_dir.rmdir()

        if deleted_files > 0:
            self.catalog.load()

        return deleted_files

    async def run_loop(self) -> None:
        while True:
            await asyncio.sleep(RETENTION_CHECK_INTERVAL)
            try:
                cameras = get_cameras_cached()
                deleted = await self.prune(cameras)
                if deleted:
                    print(f"[retention] pruned {deleted} clips", flush=True)
            except Exception as exc:
                print(f"[retention] error: {exc}", flush=True)


class HealthMonitor:
    def __init__(self) -> None:
        self.status: dict[str, dict[str, Any]] = {}

    async def probe_camera(self, camera: dict[str, Any]) -> bool:
        match = re.match(r"rtsp://(?:[^@]*@)?([^:/]+):?(\d+)?/", camera["rtsp_url"])
        if not match:
            return False
        ip = match.group(1)
        port = int(match.group(2) or 554)
        is_reachable = await probe_tcp_port(ip, port, timeout=3.0)

        entry = self.status.setdefault(camera["id"], {
            "online": False,
            "last_seen": None,
            "consecutive_failures": 0,
        })

        if is_reachable:
            entry["online"] = True
            entry["last_seen"] = utc_now().isoformat()
            entry["consecutive_failures"] = 0
        else:
            entry["online"] = False
            entry["consecutive_failures"] = entry.get("consecutive_failures", 0) + 1

        return is_reachable

    def get_status(self) -> dict[str, dict[str, Any]]:
        return self.status

    async def run_loop(self) -> None:
        while True:
            cameras = get_cameras_cached()
            enabled = [c for c in cameras if c["enabled"]]
            if enabled:
                await asyncio.gather(*(self.probe_camera(c) for c in enabled))
            await asyncio.sleep(HEALTH_CHECK_INTERVAL)


def get_cameras_cached() -> list[dict[str, Any]]:
    global _cameras_cache, _cameras_config_mtime
    if not CAMERA_CONFIG_PATH.exists():
        _cameras_cache = []
        return []
    mtime = CAMERA_CONFIG_PATH.stat().st_mtime
    if _cameras_cache is None or mtime != _cameras_config_mtime:
        payload = read_camera_config()
        _cameras_cache = [normalize_camera(c) for c in payload["cameras"]]
        _cameras_config_mtime = mtime
        _flush_mediamtx_config(_cameras_cache)
    return _cameras_cache


def invalidate_cameras_cache() -> None:
    global _cameras_cache
    _cameras_cache = None


def read_camera_config() -> dict[str, Any]:
    if not CAMERA_CONFIG_PATH.exists():
        return {"cameras": []}
    with CAMERA_CONFIG_PATH.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    cameras = payload.get("cameras")
    if not isinstance(cameras, list):
        raise HTTPException(status_code=500, detail="Camera config must contain a 'cameras' list.")
    return {"cameras": cameras}


def save_camera_config(cameras: list[dict[str, Any]]) -> None:
    CAMERA_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CAMERA_CONFIG_PATH.open("w", encoding="utf-8") as handle:
        yaml.safe_dump({"cameras": cameras}, handle, sort_keys=False, allow_unicode=True)


def normalize_camera(camera: dict[str, Any]) -> dict[str, Any]:
    if "id" not in camera or "name" not in camera or "rtsp_url" not in camera:
        raise HTTPException(status_code=500, detail="Each camera needs id, name, and rtsp_url.")

    camera_id = slugify(str(camera["id"]))
    detect_config = {**DEFAULT_DETECTION, **(camera.get("detect") or {})}
    record_config = {**DEFAULT_RECORDING, **(camera.get("record") or {})}
    ptz_raw = camera.get("ptz") or {}
    ptz_config = {**DEFAULT_PTZ, **ptz_raw}

    ptz_base = ptz_config.get("base_url") or infer_ptz_base_url(str(camera["rtsp_url"]))

    rtsp_url_sub = camera.get("rtsp_url_sub")

    return {
        "id": camera_id,
        "name": str(camera["name"]),
        "rtsp_url": str(camera["rtsp_url"]),
        "rtsp_url_sub": str(rtsp_url_sub) if rtsp_url_sub else None,
        "source_fingerprint": camera.get("source_fingerprint"),
        "snapshot_url": camera.get("snapshot_url"),
        "enabled": bool(camera.get("enabled", True)),
        "hls_url": f"/hls/{camera_id}/index.m3u8",
        "hls_url_sub": f"/hls/{camera_id}-sub/index.m3u8" if rtsp_url_sub else None,
        "hls_url_web": f"/hls/{camera_id}-web/index.m3u8",
        "hls_url_web_hd": f"/hls/{camera_id}-web-hd/index.m3u8",
        "detect": {
            "enabled": bool(detect_config["enabled"]),
            "labels": [str(label).lower() for label in detect_config["labels"]],
            "min_confidence": float(detect_config["min_confidence"]),
            "cooldown_seconds": int(detect_config["cooldown_seconds"]),
            "poll_interval_seconds": int(detect_config["poll_interval_seconds"]),
            "webhook_url": detect_config.get("webhook_url"),
        },
        "record": {
            "enabled": bool(record_config["enabled"]),
            "segment_seconds": int(record_config["segment_seconds"]),
            "mode": str(record_config.get("mode", "motion")),
            "retention_days": int(record_config.get("retention_days", 30)),
            "pre_roll_seconds": int(record_config.get("pre_roll_seconds", 0)),
        },
        "ptz": {
            "enabled": bool(ptz_config["enabled"]),
            "type": str(ptz_config.get("type", "hikvision")),
            "base_url": ptz_base,
            "username": ptz_config.get("username"),
            "password": ptz_config.get("password"),
        },
    }


def _flush_mediamtx_config(cameras: list[dict[str, Any]]) -> None:
    config = generate_mediamtx_config(cameras)
    MEDIAMTX_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with MEDIAMTX_CONFIG_PATH.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle, sort_keys=False)


def generate_mediamtx_config(cameras: list[dict[str, Any]]) -> dict[str, Any]:
    paths: dict[str, dict[str, Any]] = {}
    for camera in cameras:
        if not camera["enabled"]:
            continue
        camera_id = camera["id"]

        # Raw camera streams (for recording)
        path_config: dict[str, Any] = {
            "source": camera["rtsp_url"],
            "sourceOnDemand": True,
            "rtspTransport": "tcp",
        }
        if camera.get("source_fingerprint"):
            path_config["sourceFingerprint"] = camera["source_fingerprint"]
        paths[camera_id] = path_config

        if camera.get("rtsp_url_sub"):
            paths[f"{camera_id}-sub"] = {
                "source": camera["rtsp_url_sub"],
                "sourceOnDemand": True,
                "rtspTransport": "tcp",
            }

        # Receiver slots for H.264 transcodes pushed by TranscodeManager
        paths[f"{camera_id}-web"] = {}       # sub-stream 720p (grid view)
        paths[f"{camera_id}-web-hd"] = {}    # main stream 1080p (single-camera view)

    return {
        "logLevel": "info",
        "rtsp": True,
        "rtspTransports": ["tcp"],
        "rtspAddress": MEDIAMTX_RTSP_ADDRESS,
        "rtmp": False,
        "srt": False,
        "hls": True,
        "hlsAddress": MEDIAMTX_HLS_ADDRESS,
        "hlsAllowOrigins": ["*"],
        "hlsAlwaysRemux": True,
        "hlsVariant": "mpegts",
        "hlsSegmentCount": 6,
        "hlsSegmentDuration": "2s",
        "webrtc": False,
        "api": True,
        "apiAddress": MEDIAMTX_API_ADDRESS,
        "paths": paths,
    }


def write_mediamtx_config() -> list[dict[str, Any]]:
    cameras = get_cameras_cached()
    _flush_mediamtx_config(cameras)
    return cameras


async def fetch_snapshot(client: httpx.AsyncClient, camera: dict[str, Any]) -> bytes | None:
    snapshot_url = camera.get("snapshot_url")
    if snapshot_url:
        try:
            response = await client.get(snapshot_url, timeout=10.0)
            response.raise_for_status()
            return response.content
        except Exception:
            pass
    return await rtsp_snapshot_ffmpeg(camera["rtsp_url"])


async def detect_motion(
    client: httpx.AsyncClient,
    camera: dict[str, Any],
    image_bytes: bytes,
) -> dict[str, Any]:
    detect_config = camera["detect"]
    files = {"image": ("snapshot.jpg", image_bytes, "image/jpeg")}
    data = {"min_confidence": str(detect_config["min_confidence"])}
    response = await client.post(
        f"{CODEPROJECTAI_URL}/v1/vision/detection",
        data=data,
        files=files,
        timeout=20.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success", True):
        raise RuntimeError(payload.get("error") or payload.get("message") or "Detection failed")

    predictions = payload.get("predictions") or []
    labels = set(detect_config["labels"])
    matches = [
        p for p in predictions
        if str(p.get("label", "")).lower() in labels
        and float(p.get("confidence", 0.0)) >= detect_config["min_confidence"]
    ]
    return {
        "matched": bool(matches),
        "matches": matches,
        "predictions": predictions,
        "count": len(matches),
        "analysis_round_trip_ms": payload.get("analysisRoundTripMs"),
        "processed_by": payload.get("processedBy"),
        "timestamp_utc": payload.get("timestampUTC"),
    }


async def probe_tcp_port(ip: str, port: int, timeout: float = 0.5) -> bool:
    try:
        connection = asyncio.open_connection(ip, port)
        _, writer = await asyncio.wait_for(connection, timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


async def probe_http_metadata(client: httpx.AsyncClient, ip: str, port: int) -> dict[str, Any]:
    scheme = "https" if port == 443 else "http"
    base_url = f"{scheme}://{ip}:{port}" if port not in (80, 443) else f"{scheme}://{ip}"
    result: dict[str, Any] = {"base_url": base_url}

    try:
        response = await client.get(base_url, timeout=2.0, follow_redirects=True)
        result["status_code"] = response.status_code
        result["server"] = response.headers.get("server")
        text = response.text[:800].lower()
        result["looks_like_camera"] = any(
            kw in text for kw in ("camera", "ipcam", "network video", "hikvision", "dahua", "reolink", "onvif")
        )
    except Exception as exc:
        result["error"] = str(exc)

    if port in (80, 8080):
        onvif_url = f"{base_url}/onvif/device_service"
        try:
            onvif_response = await client.get(onvif_url, timeout=2.0)
            result["onvif_status_code"] = onvif_response.status_code
            if onvif_response.status_code < 500:
                result["onvif_hint"] = True
        except Exception:
            pass

    return result


async def discover_host(
    client: httpx.AsyncClient,
    ip: str,
    ports: list[int],
    semaphore: asyncio.Semaphore,
) -> dict[str, Any] | None:
    async with semaphore:
        tcp_checks = await asyncio.gather(*(probe_tcp_port(ip, port) for port in ports))

    open_ports = [port for port, is_open in zip(ports, tcp_checks, strict=False) if is_open]
    if not open_ports:
        return None

    http_meta = None
    for port in open_ports:
        if port in (80, 443, 8080):
            http_meta = await probe_http_metadata(client, ip, port)
            break

    hostname = None
    try:
        hostname = socket.gethostbyaddr(ip)[0]
    except Exception:
        pass

    server_hint = str(http_meta.get("server") or "") if http_meta else ""
    probable_camera = (
        554 in open_ports
        or 8554 in open_ports
        or bool(http_meta and (http_meta.get("looks_like_camera") or http_meta.get("onvif_hint")))
    )

    return {
        "ip": ip,
        "hostname": hostname,
        "open_ports": open_ports,
        "services": [CAMERA_PORT_HINTS.get(port, "tcp") for port in open_ports],
        "probable_camera": probable_camera,
        "brand_hint": infer_camera_brand(server_hint),
        "snapshot_hint": default_snapshot_url(ip, open_ports),
        "rtsp_hint": f"rtsp://{ip}:554/" if 554 in open_ports else None,
        "http": http_meta,
    }


async def run_lan_discovery(cidr: str) -> dict[str, Any]:
    try:
        network = ipaddress.ip_network(cidr, strict=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid CIDR: {exc}") from exc

    if network.version != 4:
        raise HTTPException(status_code=400, detail="Only IPv4 CIDR scanning is supported.")

    if network.num_addresses > 512:
        raise HTTPException(status_code=400, detail="CIDR too large. Limit scans to 512 addresses.")

    ports = [80, 443, 554, 8000, 8080, 8554, 8899]
    semaphore = asyncio.Semaphore(64)

    async with httpx.AsyncClient() as client:
        tasks = [discover_host(client, str(ip), ports, semaphore) for ip in network.hosts()]
        results = await asyncio.gather(*tasks)

    hosts = [r for r in results if r is not None]
    hosts.sort(key=lambda h: (not h["probable_camera"], h["ip"]))
    return {
        "cidr": str(network),
        "host_count": len(hosts),
        "camera_count": sum(1 for h in hosts if h["probable_camera"]),
        "hosts": hosts,
        "scanned_at": utc_now().isoformat(),
    }


async def ptz_hikvision(ptz_config: dict[str, Any], command: str, speed: int) -> bool:
    base_url = ptz_config.get("base_url", "")
    user = ptz_config.get("username") or ""
    password = ptz_config.get("password") or ""

    hikvision_map = {
        "left": ("LEFT", "start"),
        "right": ("RIGHT", "start"),
        "up": ("UP", "start"),
        "down": ("DOWN", "start"),
        "zoom_in": ("ZOOMIN", "start"),
        "zoom_out": ("ZOOMOUT", "start"),
        "stop": ("STOP", "stop"),
        "home": ("HOME", "start"),
    }

    if command not in hikvision_map:
        return False

    code, action = hikvision_map[command]
    url = f"{base_url}/cgi-bin/ptz.cgi?action={action}&channel=0&code={code}&arg1=0&arg2={speed}&arg3=0"

    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, auth=(user, password), timeout=5.0)
            return response.status_code < 400
    except Exception:
        return False


async def ptz_dahua(ptz_config: dict[str, Any], command: str, speed: int) -> bool:
    base_url = ptz_config.get("base_url", "")
    user = ptz_config.get("username") or ""
    password = ptz_config.get("password") or ""

    dahua_map = {
        "left": "Left",
        "right": "Right",
        "up": "Up",
        "down": "Down",
        "zoom_in": "ZoomTele",
        "zoom_out": "ZoomWide",
        "stop": "Stop",
        "home": "GotoPreset",
    }

    if command not in dahua_map:
        return False

    action = "start" if command != "stop" else "stop"
    code = dahua_map[command]
    url = f"{base_url}/cgi-bin/ptz.cgi?action={action}&channel=0&code={code}&arg1=0&arg2={speed}&arg3=0"

    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, auth=(user, password), timeout=5.0)
            return response.status_code < 400
    except Exception:
        return False


MEDIAMTX_RTSP_PUSH = os.getenv("MEDIAMTX_RTSP_PUSH", "rtsp://127.0.0.1:19554")


class TranscodeManager:
    """
    Manages ffmpeg processes that transcode HEVC→H.264 and push to mediamtx.

    Two tracks per camera:
      {id}-web     — sub-stream transcoded to 720p  (grid view, always-on)
      {id}-web-hd  — main stream transcoded to 1080p (single-camera modal, always-on)
    """

    def __init__(self) -> None:
        # key is "{camera_id}-web" or "{camera_id}-web-hd"
        self.active: dict[str, asyncio.subprocess.Process] = {}

    def _build_cmd(self, camera: dict[str, Any], hd: bool = False) -> list[str]:
        if hd:
            src = camera["rtsp_url"]
            path_key = f"{camera['id']}-web-hd"
            scale, maxrate, bufsize = "scale=-2:1080", "4000k", "8000k"
        else:
            src = camera.get("rtsp_url_sub") or camera["rtsp_url"]
            path_key = f"{camera['id']}-web"
            scale, maxrate, bufsize = "scale=-2:720", "1500k", "3000k"

        dst = f"{MEDIAMTX_RTSP_PUSH}/{path_key}"
        return [
            FFMPEG_BIN,
            "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", src,
            "-map", "0:v:0",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-vf", scale,
            "-maxrate", maxrate,
            "-bufsize", bufsize,
            "-pix_fmt", "yuv420p",
            "-g", "30",
            "-sc_threshold", "0",
            "-an",
            "-f", "rtsp",
            dst,
        ]

    async def _start(self, camera: dict[str, Any], hd: bool) -> None:
        key = f"{camera['id']}-web-hd" if hd else f"{camera['id']}-web"
        existing = self.active.get(key)
        if existing and existing.returncode is None:
            return
        cmd = self._build_cmd(camera, hd=hd)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.active[key] = proc
        print(f"[transcode] started {key}", flush=True)

    async def _stop(self, key: str) -> None:
        proc = self.active.pop(key, None)
        if not proc or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    async def start_camera(self, camera: dict[str, Any]) -> None:
        await self._start(camera, hd=False)
        await self._start(camera, hd=True)

    async def stop_camera(self, camera_id: str) -> None:
        await self._stop(f"{camera_id}-web")
        await self._stop(f"{camera_id}-web-hd")

    async def refresh(self) -> None:
        for key, proc in list(self.active.items()):
            if proc.returncode is not None:
                self.active.pop(key, None)

    async def sync(self, cameras: list[dict[str, Any]]) -> None:
        enabled_ids = {c["id"] for c in cameras if c["enabled"]}
        for key in list(self.active):
            cam_id = key.replace("-web-hd", "").replace("-web", "")
            if cam_id not in enabled_ids:
                await self._stop(key)
        for camera in cameras:
            if camera["enabled"]:
                await self.start_camera(camera)

    async def stop_all(self) -> None:
        for key in list(self.active):
            await self._stop(key)

    async def run_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            await self.refresh()
            cameras = get_cameras_cached()
            for camera in cameras:
                if not camera["enabled"]:
                    continue
                for hd in (False, True):
                    key = f"{camera['id']}-web-hd" if hd else f"{camera['id']}-web"
                    proc = self.active.get(key)
                    if proc is None or proc.returncode is not None:
                        await self._start(camera, hd=hd)


RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
SUB_RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
PREROLL_DIR.mkdir(parents=True, exist_ok=True)

recorder = MotionRecorder(RECORDING_STATE_PATH)
catalog = RecordingCatalog(EVENTS_INDEX_PATH, RECORDINGS_DIR)
recording_manager = RecordingManager(RECORDINGS_DIR, catalog)
sub_catalog = RecordingCatalog(SUB_EVENTS_INDEX_PATH, SUB_RECORDINGS_DIR)
sub_recording_manager = RecordingManager(SUB_RECORDINGS_DIR, sub_catalog)
preroll_manager = PreRollManager()
retention_manager = RetentionManager(RECORDINGS_DIR, catalog)
health_monitor = HealthMonitor()
transcode_manager = TranscodeManager()

motion_task: asyncio.Task[None] | None = None
retention_task: asyncio.Task[None] | None = None
health_task: asyncio.Task[None] | None = None
transcode_task: asyncio.Task[None] | None = None


async def monitor_motion_loop() -> None:
    last_polled: dict[str, datetime] = {}
    async with httpx.AsyncClient() as client:
        while True:
            await recording_manager.refresh()
            await sub_recording_manager.refresh()
            await preroll_manager.refresh()
            cameras = get_cameras_cached()

            for camera in cameras:
                camera_id = camera["id"]
                detect_config = camera["detect"]
                record_config = camera["record"]
                record_mode = record_config.get("mode", "motion")
                await recorder.ensure_camera(camera_id)
                state = (await recorder.snapshot()).get(camera_id, {})

                if not camera["enabled"]:
                    if recording_manager.is_recording(camera_id):
                        await recording_manager.stop_recording(camera_id)
                    if sub_recording_manager.is_recording(camera_id):
                        await sub_recording_manager.stop_recording(camera_id)
                    await preroll_manager.stop_camera(camera_id)
                    if state.get("recording"):
                        await recorder.stop_recording(camera_id)
                    continue

                # Sub-stream: always-on continuous recording for all enabled cameras
                if record_config["enabled"]:
                    sub_url = camera.get("rtsp_url_sub") or camera["rtsp_url"]
                    _, sub_error = await sub_recording_manager.ensure_recording(
                        camera, rtsp_url_override=sub_url, trigger="continuous"
                    )
                    if sub_error:
                        await recorder.note_error(camera_id, sub_error)

                # HD recording: continuous mode records from main stream
                if record_config["enabled"] and record_mode == "continuous":
                    started, error = await recording_manager.ensure_recording(camera, trigger="continuous")
                    if error:
                        await recorder.note_error(camera_id, error)

                # Pre-roll buffer for motion-triggered HD recording
                if (
                    record_config["enabled"]
                    and record_mode == "motion"
                    and record_config.get("pre_roll_seconds", 0) > 0
                ):
                    await preroll_manager.ensure_running(camera)

                if not detect_config["enabled"]:
                    if record_mode == "motion" and recording_manager.is_recording(camera_id):
                        last_motion = parse_dt(state.get("last_motion_at"))
                        if (
                            last_motion is not None
                            and utc_now() - last_motion >= timedelta(seconds=detect_config["cooldown_seconds"])
                        ):
                            await recording_manager.stop_recording(camera_id)
                            await recorder.stop_recording(camera_id)
                    continue

                now = utc_now()
                previous = last_polled.get(camera_id)
                poll_interval = detect_config["poll_interval_seconds"]

                if previous and now - previous < timedelta(seconds=poll_interval):
                    if record_mode == "motion" and recording_manager.is_recording(camera_id):
                        last_motion = parse_dt(state.get("last_motion_at"))
                        if (
                            last_motion is not None
                            and now - last_motion >= timedelta(seconds=detect_config["cooldown_seconds"])
                        ):
                            await recording_manager.stop_recording(camera_id)
                            await recorder.stop_recording(camera_id)
                    continue

                last_polled[camera_id] = now

                try:
                    image_bytes = await fetch_snapshot(client, camera)
                    if image_bytes is None:
                        continue

                    SNAPSHOT_CACHE[camera_id] = (now.timestamp(), image_bytes)

                    detection = await detect_motion(client, camera, image_bytes)
                    await recorder.clear_error(camera_id)

                    if detection["matched"]:
                        webhook_url = detect_config.get("webhook_url")
                        if webhook_url:
                            asyncio.create_task(send_webhook(webhook_url, camera, detection))

                        # HD recording triggered by AI-verified motion
                        if record_mode == "motion" and record_config["enabled"]:
                            pre_roll = record_config.get("pre_roll_seconds", 0)
                            trigger_labels = ", ".join(sorted({str(m.get("label", "")).lower() for m in detection.get("matches", [])})) or "motion"
                            started, error = await recording_manager.ensure_recording(camera, trigger=trigger_labels)
                            if started and pre_roll > 0:
                                session = recording_manager.active.get(camera_id)
                                if session:
                                    await preroll_manager.copy_preroll_to_event(
                                        camera_id, session.event_dir, pre_roll
                                    )
                            is_recording = started
                        else:
                            is_recording = recording_manager.is_recording(camera_id)
                            error = None

                        await recorder.mark_motion(camera_id, detection, is_recording)
                        if error:
                            await recorder.note_error(camera_id, error)
                    else:
                        if record_mode == "motion" and recording_manager.is_recording(camera_id):
                            last_motion = parse_dt(state.get("last_motion_at"))
                            if (
                                last_motion is not None
                                and now - last_motion >= timedelta(seconds=detect_config["cooldown_seconds"])
                            ):
                                await recording_manager.stop_recording(camera_id)
                                await recorder.stop_recording(camera_id)

                except Exception as exc:
                    await recorder.note_error(camera_id, str(exc))

            await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global motion_task, retention_task, health_task, transcode_task
    cameras = get_cameras_cached()
    await transcode_manager.sync(cameras)
    motion_task = asyncio.create_task(monitor_motion_loop())
    retention_task = asyncio.create_task(retention_manager.run_loop())
    health_task = asyncio.create_task(health_monitor.run_loop())
    transcode_task = asyncio.create_task(transcode_manager.run_loop())
    try:
        yield
    finally:
        for task in (motion_task, retention_task, health_task, transcode_task):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await recording_manager.stop_all()
        await sub_recording_manager.stop_all()
        await preroll_manager.stop_all()
        await transcode_manager.stop_all()


app = FastAPI(title="Open-Iris NVR", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/recordings", StaticFiles(directory=RECORDINGS_DIR), name="recordings")


@app.middleware("http")
async def no_cache_static_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and (path.endswith(".js") or path.endswith(".css")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    path = request.url.path
    if not auth_enabled() or path == "/health" or path.startswith("/static/") or path.startswith("/hls/") or path.startswith("/recordings/"):
        return await call_next(request)
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Basic "):
        return unauthorized()
    try:
        encoded = authorization.split(" ", 1)[1]
        decoded = base64.b64decode(encoded).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return unauthorized()
    if not (
        secrets.compare_digest(username, BLUE_NVR_USERNAME)
        and secrets.compare_digest(password, BLUE_NVR_PASSWORD)
    ):
        return unauthorized()
    return await call_next(request)


@app.get("/health")
async def health() -> dict[str, str]:
    status = "ok"
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(CODEPROJECTAI_URL, timeout=5.0)
            response.raise_for_status()
    except Exception:
        status = "degraded"
    return {"status": status}


@app.get("/api/cameras")
async def list_cameras() -> dict[str, list[dict[str, Any]]]:
    cameras = get_cameras_cached()
    states = await recorder.snapshot()
    health = health_monitor.get_status()
    result = []
    for camera in cameras:
        cam = dict(camera)
        state = states.get(camera["id"], {})
        cam["recording"] = recording_manager.is_recording(camera["id"])
        cam["last_motion_at"] = state.get("last_motion_at")
        cam["last_detection"] = state.get("last_detection")
        cam["last_error"] = state.get("last_error")
        h = health.get(camera["id"], {})
        cam["online"] = h.get("online")
        cam["last_seen"] = h.get("last_seen")
        cam["ptz"] = {"enabled": camera["ptz"]["enabled"], "type": camera["ptz"]["type"]}
        result.append(cam)
    return {"cameras": result}


@app.post("/api/cameras")
async def create_camera(body: dict[str, Any]) -> dict[str, Any]:
    if not body.get("id") or not body.get("name") or not body.get("rtsp_url"):
        raise HTTPException(status_code=400, detail="id, name, and rtsp_url are required.")
    config = read_camera_config()
    cameras = config["cameras"]
    camera_id = slugify(str(body["id"]))
    if any(slugify(str(c["id"])) == camera_id for c in cameras):
        raise HTTPException(status_code=409, detail=f"Camera '{camera_id}' already exists.")
    body["id"] = camera_id
    cameras.append(body)
    save_camera_config(cameras)
    invalidate_cameras_cache()
    return {"camera": normalize_camera(body)}


@app.put("/api/cameras/{camera_id}")
async def update_camera(camera_id: str, body: dict[str, Any]) -> dict[str, Any]:
    config = read_camera_config()
    cameras = config["cameras"]
    idx = next((i for i, c in enumerate(cameras) if slugify(str(c["id"])) == camera_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found.")
    body["id"] = camera_id
    cameras[idx] = body
    save_camera_config(cameras)
    invalidate_cameras_cache()
    return {"camera": normalize_camera(body)}


@app.delete("/api/cameras/{camera_id}")
async def delete_camera(camera_id: str) -> dict[str, Any]:
    config = read_camera_config()
    cameras = config["cameras"]
    original_len = len(cameras)
    cameras = [c for c in cameras if slugify(str(c["id"])) != camera_id]
    if len(cameras) == original_len:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found.")
    save_camera_config(cameras)
    invalidate_cameras_cache()
    return {"deleted": True}


@app.patch("/api/cameras/{camera_id}")
async def patch_camera(camera_id: str, body: dict[str, Any]) -> dict[str, Any]:
    config = read_camera_config()
    cameras = config["cameras"]
    idx = next((i for i, c in enumerate(cameras) if slugify(str(c["id"])) == camera_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found.")
    cameras[idx].update(body)
    save_camera_config(cameras)
    invalidate_cameras_cache()
    return {"camera": normalize_camera(cameras[idx])}


@app.get("/api/cameras/{camera_id}/snapshot")
async def get_camera_snapshot(camera_id: str) -> Response:
    cameras = get_cameras_cached()
    camera = next((c for c in cameras if c["id"] == camera_id), None)
    if camera is None:
        raise HTTPException(status_code=404, detail="Camera not found.")

    now = utc_now().timestamp()
    cached = SNAPSHOT_CACHE.get(camera_id)
    if cached and now - cached[0] < SNAPSHOT_CACHE_TTL:
        return Response(content=cached[1], media_type="image/jpeg")

    async with httpx.AsyncClient() as client:
        image_bytes = await fetch_snapshot(client, camera)

    if image_bytes is None:
        raise HTTPException(status_code=503, detail="Could not get snapshot.")

    SNAPSHOT_CACHE[camera_id] = (now, image_bytes)
    return Response(content=image_bytes, media_type="image/jpeg")


@app.post("/api/cameras/{camera_id}/ptz")
async def camera_ptz(camera_id: str, body: dict[str, Any]) -> dict[str, Any]:
    cameras = get_cameras_cached()
    camera = next((c for c in cameras if c["id"] == camera_id), None)
    if camera is None:
        raise HTTPException(status_code=404, detail="Camera not found.")
    ptz_config = camera.get("ptz", {})
    if not ptz_config.get("enabled"):
        raise HTTPException(status_code=400, detail="PTZ is not enabled for this camera.")
    command = str(body.get("command", "")).lower()
    speed = min(max(int(body.get("speed", 5)), 1), 10)
    ptz_type = ptz_config.get("type", "hikvision")
    if ptz_type == "hikvision":
        success = await ptz_hikvision(ptz_config, command, speed)
    elif ptz_type == "dahua":
        success = await ptz_dahua(ptz_config, command, speed)
    else:
        raise HTTPException(status_code=400, detail=f"PTZ type '{ptz_type}' not supported.")
    return {"success": success, "command": command}


@app.get("/api/recordings")
async def list_recordings(
    limit: int = Query(default=50, le=500),
    camera_id: str | None = None,
    date: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    events = catalog.list_events(limit=limit, camera_id=camera_id, date=date, status=status)
    camera_ids = list({e["camera_id"] for e in catalog.events})
    return {"events": events, "camera_ids": camera_ids}


@app.delete("/api/recordings/{event_id}")
async def delete_recording(event_id: str) -> dict[str, Any]:
    event = next((e for e in catalog.events if e["event_id"] == event_id), None)
    if event is None:
        raise HTTPException(status_code=404, detail="Recording event not found.")
    event_dir = RECORDINGS_DIR / Path(event["event_dir"])
    if event_dir.exists():
        for f in event_dir.glob("*.mp4"):
            with suppress(OSError):
                f.unlink()
        with suppress(OSError):
            event_dir.rmdir()
    catalog.events = [e for e in catalog.events if e["event_id"] != event_id]
    await catalog.save()
    return {"deleted": True}


@app.post("/api/reload")
async def reload_config() -> dict[str, Any]:
    invalidate_cameras_cache()
    cameras = get_cameras_cached()
    return {"reloaded": True, "camera_count": len(cameras)}


@app.get("/api/motion")
async def motion_state() -> dict[str, Any]:
    return {"cameras": await recorder.snapshot()}


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    cameras = get_cameras_cached()
    health = health_monitor.get_status()
    online = sum(1 for h in health.values() if h.get("online"))
    recording_count = sum(1 for c in cameras if recording_manager.is_recording(c["id"]))
    disk_used_mb = sum(
        f.stat().st_size for f in RECORDINGS_DIR.rglob("*.mp4") if f.exists()
    ) // (1024 * 1024)
    return {
        "camera_count": len(cameras),
        "online_count": online,
        "recording_count": recording_count,
        "disk_used_mb": disk_used_mb,
        "event_count": len(catalog.events),
    }


@app.get("/api/discovery/defaults")
async def discovery_defaults() -> dict[str, Any]:
    return {"cidr": DEFAULT_SCAN_CIDR}


@app.post("/api/discovery/scan")
async def discovery_scan(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    requested_cidr = DEFAULT_SCAN_CIDR
    if payload and payload.get("cidr"):
        requested_cidr = str(payload["cidr"]).strip()
    return await run_lan_discovery(requested_cidr)


HLS_UPSTREAM = os.getenv("HLS_UPSTREAM", "http://127.0.0.1:18991")


@app.get("/hls/{path:path}")
async def hls_proxy(path: str, request: Request) -> Response:
    qs = str(request.query_params)
    url = f"{HLS_UPSTREAM}/{path}" + (f"?{qs}" if qs else "")
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            upstream = await client.get(url, timeout=60.0)
        skip = {"transfer-encoding", "content-encoding", "connection"}
        headers = {k: v for k, v in upstream.headers.items() if k.lower() not in skip}
        headers["Access-Control-Allow-Origin"] = "*"
        headers["Cache-Control"] = "no-store"
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=headers,
            media_type=upstream.headers.get("content-type", "application/octet-stream"),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HLS upstream error: {exc}") from exc


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
