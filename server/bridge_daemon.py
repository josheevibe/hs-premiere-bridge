#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge v3.0.0 — Fluid Hardware Streaming & Virtual Drive Unified Daemon
외부 패키지(pip) 의존성 0개 · Apple Silicon VideoToolbox 네이티브 미디어 엔진 기반.

핵심 역할:
1. 호스트 본체 맥 (`--mode host`, 기본 포트 19765):
   - 호스트 디스크 및 마운트된 NAS/외장 스토리지 양방향 파일시스템 API 제공
   - 대용량 영상 실시간 구간 하드웨어 인코딩(`FluidStreamHostEngine`) 및 실시간 부하 감지 하이브리드 화질 전환(ABR)
   - Premiere Pro 5대 작업 환경(폰트, MOGRT, LUT, 프리셋/단축키, 플러그인) 매니페스트 및 스트리밍 제공
2. 리모트 편집 맥 (`--mode remote`, 기본 포트 19766):
   - 호스트 파일시스템을 파인더(Finder) 로컬 드라이브(`~/Movies/HS_HostDrive/...` + `/Volumes/...` 동일 경로 미러)로 마운트
   - `.prproj` 열기/저장(`Cmd+S`) 시 경로 자동 호환 변환 및 실시간 Fluid GOP 패딩·선행 프리페치·16GB SSD 캐싱
   - 호스트 작업 환경 원클릭 병렬 동기화
"""

import argparse
import base64
import concurrent.futures
import json
import mimetypes
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
import uuid
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
except Exception:
    pass

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from auth_manager import (
    AuthManager,
    discover_hosts_on_lan,
    encode_pairing_code,
    encode_pairing_url,
    start_udp_discovery_responder,
)
from env_migrator import (
    EnvironmentMigrator,
    pack_bundle_to_temp_zip,
    reset_documents_tcc_cache,
    safe_is_dir,
    safe_is_file,
    urlopen_with_macos_certs,
)
from fluid_stream_server import FLUID_WAV_MIN_BYTES, FluidStreamHostEngine, STREAMABLE_EXTENSIONS
from peak_cache_bridge import HostPeakCacheIndex, _is_safe_indexed_path_str, patch_pek_chunk_content_state
from tunnel_manager import PublicTunnelManager, detect_tailscale_state
from update_manager import UpdateManager
from virtual_drive import PASSTHROUGH_MAX_BYTES, VirtualDriveManager

DAEMON_VERSION = "3.8.0"
APP_DATA_ROOT = Path.home() / ".hs_premiere_remote_bridge"
BLOCKED_SECRET_DIR_NAMES = {".ssh", ".gnupg", ".aws", ".kube", "Keychains"}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".mkv", ".avi", ".webm", ".mpg", ".mpeg"}
ALREADY_COMPRESSED_RAW_EXTS = {
    ".mts",
    ".m2ts",
    ".mp4",
    ".m4v",
    ".mov",
    ".mxf",
    ".mkv",
    ".avi",
    ".webm",
    ".mp3",
    ".aac",
    ".m4a",
    ".flac",
    ".jpg",
    ".jpeg",
    ".png",
    ".zip",
    ".dmg",
    ".mogrt",
    ".prproj",
}
BRIDGE_HTTP_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) HSPremiereBridge/3.5"


# ==================== 유틸리티 & 호스트 보안 파일시스템 ====================


def format_bytes(size: int) -> str:
    val = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def _probe_full_disk_access_raw() -> bool:
    """macOS 권한 확인 팝업을 띄우지 않고 현재 프로세스의 '전체 디스크 접근 권한(Full Disk Access)' 여부를 판별."""
    for probe in (
        Path.home() / "Library" / "Application Support" / "com.apple.TCC" / "TCC.db",
        Path("/Library/Application Support/com.apple.TCC/TCC.db"),
    ):
        try:
            if probe.exists():
                fd = os.open(str(probe), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
                try:
                    os.read(fd, 16)
                finally:
                    os.close(fd)
                return True
        except PermissionError:
            return False
        except OSError:
            continue
    return False


_FDA_CACHE_LOCK = threading.Lock()
_FDA_CACHE_STATE: Dict[str, Any] = {
    "value": False,
    "checked_at": 0.0,
    "probe_thread": None,
}


def has_full_disk_access(force_wait: bool = False) -> bool:
    """HTTP 상태 폴링이 TCC.db 접근으로 블로킹되지 않도록 단일 스레드 백그라운드 캐시(15초 TTL)로 보호."""
    now = time.time()
    ev_to_wait: Optional[threading.Event] = None
    with _FDA_CACHE_LOCK:
        val = bool(_FDA_CACHE_STATE["value"])
        checked_at = float(_FDA_CACHE_STATE["checked_at"])
        pt = _FDA_CACHE_STATE["probe_thread"]
        if not force_wait and checked_at > 0.0 and (now - checked_at) < 15.0:
            return val
        if pt is not None and pt.is_alive():
            return val

        ev = threading.Event()
        ev_to_wait = ev

        def _worker() -> None:
            res = _probe_full_disk_access_raw()
            with _FDA_CACHE_LOCK:
                _FDA_CACHE_STATE["value"] = res
                _FDA_CACHE_STATE["checked_at"] = time.time()
            ev.set()

        t = threading.Thread(target=_worker, daemon=True, name="fda_single_probe")
        _FDA_CACHE_STATE["probe_thread"] = t
        if checked_at == 0.0:
            _FDA_CACHE_STATE["checked_at"] = now
        t.start()

    if ev_to_wait is not None and (force_wait or checked_at == 0.0):
        ev_to_wait.wait(timeout=0.8)
    with _FDA_CACHE_LOCK:
        return bool(_FDA_CACHE_STATE["value"])


class HostTCCDomainGuard:
    """
    macOS TCC 보호 도메인(/Volumes/<볼륨>, ~/Desktop, ~/Documents, ~/Downloads) 접근 시
    권한 미허용 상태에서 opendir() 스레드가 수백 개 누적되어 시스템 tccd를 먹통으로 만드는 현상을 원천 차단하는
    단일 스레드(Single-Flight) 서킷 브레이커.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # domain_path -> {"status": "allowed"|"blocked", "checked_at": float, "probe_thread": Thread|None}
        self._domains: Dict[str, Dict[str, Any]] = {}
        self._dir_scan_lock = threading.Lock()
        self._inflight_scans: Dict[str, Tuple[threading.Event, List[Any]]] = {}

    def reset(self) -> None:
        with self._lock:
            self._domains.clear()

    def extract_domain(self, raw_path_str: str) -> Optional[str]:
        if not raw_path_str or not raw_path_str.strip():
            return None
        norm = unicodedata.normalize("NFC", os.path.expanduser(raw_path_str.strip()))
        if norm.startswith("/Volumes/"):
            parts = [p for p in norm.split("/") if p]
            if len(parts) >= 2:
                vol_name = parts[1]
                if vol_name == "Macintosh HD":
                    return None
                return f"/Volumes/{vol_name}"
            return None

        home_str = unicodedata.normalize("NFC", str(Path.home()))
        for protected_sub in ("Desktop", "Documents", "Downloads"):
            dom = f"{home_str}/{protected_sub}"
            if norm == dom or norm.startswith(dom + "/"):
                return dom
        return None

    def _raise_tcc_error(self, domain_path: str) -> None:
        raise PermissionError(
            f"호스트 맥에서 '{domain_path}' 접근 권한 허용이 필요합니다. "
            f"호스트 본체 맥의 HS Premiere Bridge 앱 상단에서 [전체 디스크 권한 열기]를 눌러 스위치를 켜 주세요."
        )

    def ensure_accessible(self, raw_path_str: str) -> None:
        if has_full_disk_access():
            return
        domain = self.extract_domain(raw_path_str)
        if not domain:
            return

        now = time.time()
        with self._lock:
            ent = self._domains.get(domain)
            if ent is not None:
                st = ent.get("status")
                age = now - float(ent.get("checked_at") or 0.0)
                pt = ent.get("probe_thread")
                if st == "allowed" and age < 45.0:
                    return
                # 이전 단일 프로브 스레드가 아직 커널(tccd 응답 대기) 안에 머물러 있으면 추가 시스템콜을 절대 발생시키지 않음
                if pt is not None and pt.is_alive():
                    self._raise_tcc_error(domain)
                if st == "blocked" and age < 20.0:
                    self._raise_tcc_error(domain)

            ev = threading.Event()
            res_box = [False, False]  # [allowed, not_found]

            def _probe() -> None:
                try:
                    if not os.path.exists(domain):
                        res_box[1] = True
                        res_box[0] = True
                    else:
                        os.listdir(domain)
                        res_box[0] = True
                except PermissionError:
                    res_box[0] = False
                except OSError as oe:
                    if oe.errno in (1, 13, 4):  # EPERM, EACCES, EINTR
                        res_box[0] = False
                    else:
                        res_box[0] = True
                finally:
                    with self._lock:
                        cur = self._domains.get(domain)
                        if cur is not None:
                            cur["status"] = "allowed" if res_box[0] else "blocked"
                            cur["checked_at"] = time.time()
                    ev.set()

            t = threading.Thread(target=_probe, daemon=True, name=f"tcc_probe_{Path(domain).name}")
            self._domains[domain] = {
                "status": "blocked",
                "checked_at": now,
                "probe_thread": t,
            }
            t.start()

        finished = ev.wait(timeout=1.2)
        if not finished or not res_box[0]:
            self._raise_tcc_error(domain)

    def listdir_singleflight(self, target: Path) -> List[Path]:
        key = str(target)
        with self._dir_scan_lock:
            existing = self._inflight_scans.get(key)
            if existing is not None:
                ev, box = existing
                leader = False
            else:
                ev = threading.Event()
                box = [None, None]  # [children, err]
                self._inflight_scans[key] = (ev, box)
                leader = True

        if not leader:
            if not ev.wait(timeout=2.5):
                self._raise_tcc_error(key)
            if box[1] is not None:
                raise box[1]
            return box[0] or []

        def _scan() -> None:
            try:
                box[0] = list(target.iterdir())
            except BaseException as exc:
                box[1] = exc
            finally:
                with self._dir_scan_lock:
                    self._inflight_scans.pop(key, None)
                ev.set()

        t = threading.Thread(target=_scan, daemon=True, name="dir_scan_sf")
        t.start()
        if not ev.wait(timeout=2.5):
            self._raise_tcc_error(key)
        if box[1] is not None:
            if isinstance(box[1], PermissionError) or (
                isinstance(box[1], OSError) and getattr(box[1], "errno", 0) in (1, 13, 4)
            ):
                self._raise_tcc_error(key)
            raise box[1]
        return box[0] or []


_HOST_TCC_GUARD = HostTCCDomainGuard()


def detect_installed_premiere_apps() -> List[Dict[str, Any]]:
    apps_dir = Path("/Applications")
    found: List[Dict[str, Any]] = []
    if not apps_dir.is_dir():
        return found
    year_to_major = {2018: 12, 2019: 13, 2020: 14, 2021: 15, 2022: 22, 2023: 23, 2024: 24, 2025: 25, 2026: 26}
    for entry in sorted(apps_dir.glob("Adobe Premiere Pro*"), reverse=True):
        app_bundle = entry if entry.suffix == ".app" else next(entry.glob("Adobe Premiere Pro*.app"), None)
        if not app_bundle or not app_bundle.is_dir():
            continue
        m = re.search(r"(20\d{2})", entry.name)
        year = int(m.group(1)) if m else 2024
        major = year_to_major.get(year, 24)
        found.append(
            {
                "name": app_bundle.stem,
                "app_path": str(app_bundle),
                "version": f"{major}.0",
                "major": major,
            }
        )
    return found


def locate_fluid_engine_binary() -> Path:
    candidates = [
        SERVER_DIR.parent / "dist" / "HS Premiere Bridge.app" / "Contents" / "Resources" / "payload" / "bin" / "HSPremiereFluidEngine",
        Path("/Applications/HS Premiere Bridge.app/Contents/Resources/payload/bin/HSPremiereFluidEngine"),
        SERVER_DIR.parent / "bin" / "HSPremiereFluidEngine",
        APP_DATA_ROOT / "bin" / "HSPremiereFluidEngine",
    ]
    valid = [c for c in candidates if c.is_file() and os.access(c, os.X_OK)]
    if not valid:
        return APP_DATA_ROOT / "bin" / "HSPremiereFluidEngine"
    newest = max(valid, key=lambda p: p.stat().st_mtime)
    dst = APP_DATA_ROOT / "bin" / "HSPremiereFluidEngine"
    if newest != dst:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(newest, dst)
            os.chmod(dst, 0o755)
            return dst
        except Exception:
            return newest
    return newest


def detect_network_addresses() -> Dict[str, List[str]]:
    tailscale_ips: List[str] = []
    lan_ips: List[str] = []
    try:
        out = subprocess.check_output(["/sbin/ifconfig"], text=True, stderr=subprocess.DEVNULL)
        for m in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", out):
            ip = m.group(1)
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            parts = [int(x) for x in ip.split(".")]
            if parts[0] == 100 and 64 <= parts[1] <= 127:
                if ip not in tailscale_ips:
                    tailscale_ips.append(ip)
            elif (
                parts[0] == 10
                or (parts[0] == 172 and 16 <= parts[1] <= 31)
                or (parts[0] == 192 and parts[1] == 168)
            ):
                if ip not in lan_ips:
                    lan_ips.append(ip)
    except Exception:
        pass
    return {"tailscale_ips": tailscale_ips, "lan_ips": lan_ips}


def is_allowed_host_fs_path(target_path: Path) -> bool:
    try:
        # 존재하지 않는 신규 생성 예정 파일도 부모 경로 기준으로 안전 검사
        expanded = target_path.expanduser()
        resolved = expanded.resolve(strict=False)
    except OSError:
        return False

    for part in resolved.parts:
        if part in BLOCKED_SECRET_DIR_NAMES:
            return False

    allowed_roots = [
        Path.home().resolve(),
        Path("/Volumes"),
        Path("/tmp").resolve(),
        Path("/var/folders").resolve(),
    ]
    for aroot in allowed_roots:
        try:
            resolved.relative_to(aroot)
            return True
        except ValueError:
            continue
    return False


def resolve_existing_unicode_path(raw_path_str: str) -> Optional[Path]:
    """macOS NFC/NFD 한글 조합 차이 및 끝 공백('cam 06 ')까지 보존하여 실제 호스트 경로를 찾는다."""
    p = Path(raw_path_str).expanduser()
    if p.exists():
        return p
    for form in ("NFD", "NFC"):
        cand = Path(unicodedata.normalize(form, raw_path_str)).expanduser()
        if cand.exists():
            return cand
    parent = p.parent
    if not parent.exists():
        for form in ("NFD", "NFC"):
            cp = Path(unicodedata.normalize(form, str(parent)))
            if cp.exists():
                parent = cp
                break
    if parent.is_dir():
        want_nfc = unicodedata.normalize("NFC", p.name)
        try:
            for ch in parent.iterdir():
                if unicodedata.normalize("NFC", ch.name) == want_nfc:
                    return ch
        except OSError:
            pass
    return None


def classify_fs_entry_kind(entry: Path) -> str:
    if safe_is_dir(entry):
        return "dir"
    ext = entry.suffix.lower()
    if ext == ".prproj":
        return "prproj"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in {".wav", ".mp3", ".m4a", ".aac", ".aif", ".aiff", ".flac", ".ogg"}:
        return "audio"
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".psd", ".ai", ".svg"}:
        return "image"
    return "file"


def list_host_fs_roots() -> Dict[str, Any]:
    home = Path.home().resolve()
    roots: List[Dict[str, str]] = [
        {"label": f"홈 ({home.name})", "path": str(home), "kind": "home"},
    ]
    for label, sub in [
        ("동영상 (Movies)", "Movies"),
        ("데스크탑 (Desktop)", "Desktop"),
        ("문서 (Documents)", "Documents"),
        ("다운로드 (Downloads)", "Downloads"),
    ]:
        cand = home / sub
        if safe_is_dir(cand):
            roots.append({"label": label, "path": str(cand), "kind": "shortcut"})

    vol_root = Path("/Volumes")
    host_volumes: List[str] = []
    if os.path.isdir(vol_root):
        try:
            for vname in sorted(os.listdir(vol_root)):
                if vname.startswith("."):
                    continue
                vp_str = f"/Volumes/{vname}"
                try:
                    if os.path.islink(vp_str):
                        link_dst = os.readlink(vp_str)
                        if link_dst == "/":
                            continue
                except OSError:
                    continue
                host_volumes.append(vname)
                roots.append({"label": vname, "path": vp_str, "kind": "volume"})
        except OSError:
            pass

    return {
        "ok": True,
        "host_user": home.name,
        "host_home": str(home),
        "host_volumes": host_volumes,
        "roots": roots,
    }


def list_host_directory(dir_path_str: str, search_query: str = "") -> Dict[str, Any]:
    home = Path.home().resolve()
    if dir_path_str.strip():
        _HOST_TCC_GUARD.ensure_accessible(dir_path_str)
    found = resolve_existing_unicode_path(dir_path_str) if dir_path_str.strip() else home
    target = found.resolve() if found else Path(dir_path_str).expanduser().resolve(strict=False)
    if not is_allowed_host_fs_path(target):
        raise PermissionError(f"보안 정책상 허용되지 않은 호스트 경로입니다: {target}")
    _HOST_TCC_GUARD.ensure_accessible(str(target))
    if not safe_is_dir(target):
        raise FileNotFoundError(f"호스트 폴더를 찾을 수 없습니다: {target}")

    scanned_children = _HOST_TCC_GUARD.listdir_singleflight(target)

    q_lower = search_query.strip().lower()
    entries: List[Dict[str, Any]] = []
    for child in scanned_children:
        if child.name.startswith(".") or child.name in BLOCKED_SECRET_DIR_NAMES:
            continue
        if q_lower and q_lower not in child.name.lower():
            continue
        kind = classify_fs_entry_kind(child)
        try:
            st = child.stat()
            size = 0 if kind == "dir" else st.st_size
            mtime = int(st.st_mtime)
        except OSError:
            continue
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "kind": kind,
                "size": size,
                "size_human": "" if kind == "dir" else format_bytes(size),
                "mtime": mtime,
            }
        )

    order = {"dir": 0, "prproj": 1, "video": 2, "audio": 3, "image": 4, "file": 5}
    entries.sort(key=lambda x: (order.get(x["kind"], 9), x["name"].lower()))

    parent_str = ""
    if target.parent != target and is_allowed_host_fs_path(target.parent):
        parent_str = str(target.parent)

    return {
        "ok": True,
        "current_path": str(target),
        "parent_path": parent_str,
        "entries": entries,
    }


# ==================== 데몬 전역 상태 ====================


class RawStreamQoSShaper:
    """
    Premiere Pro가 비-Fluid 대용량 원본(.MTS 79.8GB 등)에 대해 백그라운드 오디오 컨포밍(.cfa/.pek) 전수 스캔을 수행할 때
    macOS 커널 nfsiod가 16~32개 병렬 스레드(비순차 오프셋 지터 및 다중 .MTS 동시 오픈)로 블록을 요청해
    Tailscale 파이프를 50~80Mbps로 포화시키는 현상을 원천 차단한다.
    - 소형 파일(<= 24MB) 및 유휴 후 첫 8MB 시크 버스트는 지연 0ms 무제한 통과!
    - 8MB 버스트 이후 연속되는 대량 스캔은 실시간 Fluid 재생/오픈 활성 시 오프셋 지터나 동시 파일 수와 무관하게
      단일 세마포어(_serial_gate)로 1개 블록씩 직렬화하여 총 대역폭을 ~3.58Mbps(448KB/s)로 엄격히 제한한다.
    """

    BULK_FILE_MIN_BYTES = 24 * 1024 * 1024
    BURST_EXEMPT_BYTES = 8 * 1024 * 1024
    PACED_BYTES_PER_SEC = 448 * 1024.0
    IDLE_RESET_SEC = 4.0
    MAX_QUEUE_WAIT_SEC = 26.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._serial_gate = threading.Lock()
        self._burst_tokens: float = float(self.BURST_EXEMPT_BYTES)
        self._last_bulk_ts: float = 0.0

    def pace_if_background_bulk(
        self,
        file_path: str,
        file_size: int,
        range_start: int,
        range_len: int,
        is_fluid_active_fn: Any,
    ) -> None:
        if file_size < self.BULK_FILE_MIN_BYTES or range_len <= 0:
            return

        enter_ts = time.time()
        fluid_active = bool(is_fluid_active_fn(6.0))
        with self._lock:
            if not fluid_active:
                self._burst_tokens = float(self.BURST_EXEMPT_BYTES)
                self._last_bulk_ts = enter_ts
                return

            if self._last_bulk_ts > 0.0 and (enter_ts - self._last_bulk_ts) >= self.IDLE_RESET_SEC:
                self._burst_tokens = float(self.BURST_EXEMPT_BYTES)
            self._last_bulk_ts = enter_ts

            req_bytes = float(range_len)
            if self._burst_tokens >= req_bytes:
                self._burst_tokens -= req_bytes
                return

            deficit_bytes = req_bytes - max(0.0, self._burst_tokens)
            self._burst_tokens = 0.0

        # 단일 직렬화 게이트: 16~32개 병렬 nfsiod 스레드가 비순차 오프셋/다중 파일로 몰려도 1개씩 통과시켜 총합 3.58Mbps 엄격 보장
        with self._serial_gate:
            now_in = time.time()
            with self._lock:
                self._last_bulk_ts = now_in
            if not is_fluid_active_fn(6.0):
                with self._lock:
                    self._burst_tokens = float(self.BURST_EXEMPT_BYTES)
                return
            waited = now_in - enter_ts
            slot_sec = deficit_bytes / self.PACED_BYTES_PER_SEC
            if waited >= self.MAX_QUEUE_WAIT_SEC:
                # 45초 클라이언트 HTTP 타임아웃보다 충분히 앞선 안전 밸브
                slot_sec = min(0.08, slot_sec)
            deadline = time.time() + slot_sec
            while True:
                rem = deadline - time.time()
                if rem <= 0 or not is_fluid_active_fn(6.0):
                    break
                time.sleep(min(0.1, rem))


class BridgeState:
    def __init__(self, mode: str, port: int, token: str = "", state_dir: Optional[Path] = None):
        self.mode = mode
        self.port = port
        self.token = token
        self.state_dir = state_dir or APP_DATA_ROOT
        self.scratch_dir = self.state_dir / "scratch"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)

        self.settings_file = self.state_dir / f"settings_v3_{mode}.json"
        self.lock = threading.RLock()
        self.auth = AuthManager(self.state_dir, static_token=token)
        self.tunnel = PublicTunnelManager(self.state_dir, local_port=port)
        self.fluid_host = FluidStreamHostEngine(
            state_dir=self.state_dir,
            engine_bin=locate_fluid_engine_binary(),
            worker_count=max(8, min(14, os.cpu_count() or 10)) if mode == "host" else 1,
        )
        self.virtual_drive = VirtualDriveManager(self.state_dir)
        self.updater = UpdateManager(self.state_dir)
        self.raw_qos = RawStreamQoSShaper()
        self.peak_index = HostPeakCacheIndex()
        if mode == "host":
            threading.Thread(target=self.peak_index.refresh_index, kwargs={"min_interval_sec": 0.0}, daemon=True).start()

        self.settings: Dict[str, Any] = self._load_json(
            self.settings_file,
            {
                "remote_host_url": "http://127.0.0.1:19765",
                "remote_token": "",
                "quality_policy": "auto",
            },
        )
        self.virtual_drive.set_quality_policy(self.settings.get("quality_policy", "auto"))
        self.fluid_host.set_quality_policy(self.settings.get("quality_policy", "auto"))

        self.tasks: Dict[str, Dict[str, Any]] = {}
        self._env_manifest_cache: Optional[Dict[str, Any]] = None
        self._env_manifest_at: float = 0.0
        self._premiere_apps_cache: Optional[List[Dict[str, Any]]] = None
        self._premiere_apps_at: float = 0.0

    def _load_json(self, path: Path, default: Any) -> Any:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return default
        return default

    def save_settings(self) -> None:
        with self.lock:
            self.settings_file.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_cached_premiere_apps(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self.lock:
            if self._premiere_apps_cache is not None and (now - self._premiere_apps_at) < 120.0:
                return self._premiere_apps_cache
        apps = detect_installed_premiere_apps()
        with self.lock:
            self._premiere_apps_cache = apps
            self._premiere_apps_at = now
        return apps

    def get_cached_env_manifest(self, max_age_sec: float = 60.0) -> Dict[str, Any]:
        now = time.time()
        with self.lock:
            if self._env_manifest_cache is not None and (now - self._env_manifest_at) < max_age_sec:
                return self._env_manifest_cache
        built = EnvironmentMigrator().build_full_manifest()
        with self.lock:
            self._env_manifest_cache = built
            self._env_manifest_at = time.time()
        return built

    def create_task(self, title: str) -> str:
        tid = uuid.uuid4().hex[:12]
        with self.lock:
            self.tasks[tid] = {
                "task_id": tid,
                "title": title,
                "status": "running",
                "current": 0,
                "total": 100,
                "percent": 0,
                "message": "작업 시작 중...",
                "result": None,
                "error": None,
            }
        return tid

    def update_task(self, tid: str, current: int, total: int, message: str) -> None:
        with self.lock:
            t = self.tasks.get(tid)
            if not t:
                return
            pct = int(round((current / total) * 100)) if total > 0 else 100
            t["current"] = current
            t["total"] = total
            t["percent"] = min(100, max(0, pct))
            t["message"] = message

    def finish_task(self, tid: str, result: Any = None, error: Optional[str] = None) -> None:
        with self.lock:
            t = self.tasks.get(tid)
            if not t:
                return
            if error:
                t["status"] = "failed"
                t["error"] = error
                t["message"] = f"오류: {error}"
            else:
                t["status"] = "completed"
                t["percent"] = 100
                t["result"] = result
                t["message"] = "완료됨"


# ==================== HTTP API 핸들러 ====================


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "HSPremiereBridgeFluid/3.2"
    protocol_version = "HTTP/1.1"
    timeout = 35.0

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    @property
    def state(self) -> BridgeState:
        return self.server.bridge_state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if any(
            k in self.path
            for k in (
                "/api/status",
                "/api/auth/info",
                "/api/auth/users",
                "/api/host/recheck-permissions",
                "/api/fluid/telemetry",
                "/api/fluid/plan",
                "/api/fluid/header",
                "/api/fluid/gop",
                "/api/fluid/aux",
                "/api/fluid/aux-seg",
                "/api/fluid/wav-plan",
                "/api/fluid/wav-seg",
                "/api/fluid/peak-",
                "/api/fluid/project-open-bundle",
                "/api/fluid/plan-header-batch",
                "/api/fs/stream",
                "/api/fs/stat",
            )
        ):
            return
        try:
            sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} - {fmt % args}\n")
            sys.stdout.flush()
        except OSError:
            pass

    def _set_cors(self, force_close: bool = False) -> None:
        req_conn = (self.headers.get("Connection") or "").lower()
        if force_close or req_conn == "close":
            self.close_connection = True
            self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", "timeout=30, max=2000")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token, Range")
        self.send_header(
            "Access-Control-Expose-Headers",
            "X-Fluid-Tier, X-Fluid-Encode-Ms, X-Fluid-Pair, X-Bundle-Archive, X-Bridge-Codec, X-Raw-Length",
        )

    def _is_localhost(self) -> bool:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            return False
        for hdr in ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For", "X-Real-Ip", "X-Forwarded-Host", "X-Forwarded-Proto"):
            if self.headers.get(hdr):
                return False
        return True

    def _extract_token(self) -> str:
        tok = self.headers.get("X-Bridge-Token", "").strip()
        if not tok:
            ah = self.headers.get("Authorization", "").strip()
            if ah.lower().startswith("bearer "):
                tok = ah[7:].strip()
        if not tok:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tok = (qs.get("token") or [""])[0].strip()
        return tok

    def _check_auth(self) -> bool:
        if self._is_localhost() or not self.state.auth.is_auth_required():
            return True
        if not self.state.auth.verify_token(self._extract_token()):
            self._send_json({"error": "로그인이 필요하거나 세션이 만료되었습니다.", "auth_required": True}, status=401)
            return False
        return True

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self._set_cors(force_close=(status >= 400))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send_bytes(self, raw: bytes, content_type: str = "application/octet-stream", extra_headers: Optional[Dict[str, str]] = None) -> None:
        try:
            self.send_response(200)
            self._set_cors()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _stream_file(self, file_path: Path, extra_headers: Optional[Dict[str, str]] = None) -> None:
        if not file_path.is_file():
            self._send_json({"error": f"파일을 찾을 수 없습니다: {file_path.name}"}, status=404)
            return
        file_size = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        ctype = ctype or "application/octet-stream"

        range_hdr = self.headers.get("Range")
        start = 0
        end = max(0, file_size - 1)
        status = HTTPStatus.OK
        if file_size > 0 and range_hdr and range_hdr.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(file_size - 1, int(m.group(2)))
                if 0 <= start <= end < file_size:
                    status = HTTPStatus.PARTIAL_CONTENT

        chunk_len = 0 if file_size == 0 else max(0, end - start + 1)
        try:
            self.send_response(status)
            self._set_cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(chunk_len))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()

            if chunk_len > 0:
                with file_path.open("rb") as f:
                    f.seek(start)
                    rem = chunk_len
                    while rem > 0:
                        buf = f.read(min(524288, rem))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        rem -= len(buf)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def do_OPTIONS(self) -> None:
        try:
            self.send_response(204)
            self._set_cors()
            self.end_headers()
        except OSError:
            pass

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/update/download-app.zip":
            try:
                pkg = self.state.updater.get_or_build_host_app_package()
                self.send_response(200)
                self._set_cors()
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(pkg["size_bytes"]))
                self.send_header("X-Update-Version", str(pkg["version"]))
                self.send_header("X-Update-Sha256", str(pkg["sha256"]))
                self.end_headers()
            except Exception:
                self.send_response(500)
                self._set_cors(force_close=True)
                self.end_headers()
            return
        self.send_response(200)
        self._set_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if route == "/api/auth/info":
            nets = detect_network_addresses()
            ts_state = detect_tailscale_state(nets["tailscale_ips"])
            tunnel_info = self.state.tunnel.get_info()
            pairing_codes: List[Dict[str, str]] = []
            if self._is_localhost():
                if tunnel_info.get("active") and tunnel_info.get("public_url"):
                    pub_url = tunnel_info["public_url"]
                    pairing_codes.append(
                        {
                            "label": "외부 인터넷 (무설치 보안 터널)",
                            "kind": "public_https",
                            "url": pub_url,
                            "code": encode_pairing_url(pub_url),
                        }
                    )
                for tip in nets["tailscale_ips"]:
                    pairing_codes.append(
                        {
                            "label": "외부 원격 초고속 (Tailscale P2P)",
                            "kind": "tailscale",
                            "url": f"http://{tip}:{self.state.port}",
                            "code": encode_pairing_code(tip, self.state.port),
                        }
                    )
                for lip in nets["lan_ips"]:
                    pairing_codes.append(
                        {
                            "label": "같은 네트워크 (내부망 LAN)",
                            "kind": "lan",
                            "url": f"http://{lip}:{self.state.port}",
                            "code": encode_pairing_code(lip, self.state.port),
                        }
                    )

            cur_user = self.state.auth.verify_token(self._extract_token())
            self._send_json(
                {
                    "ok": True,
                    "service": "hs_premiere_bridge",
                    "version": DAEMON_VERSION,
                    "hostname": os.uname().nodename,
                    "mode": self.state.mode,
                    "port": self.state.port,
                    "has_accounts": self.state.auth.has_accounts(),
                    "auth_required": self.state.auth.is_auth_required(),
                    "authenticated": bool(cur_user) or not self.state.auth.is_auth_required(),
                    "current_user": cur_user,
                    "full_disk_access": has_full_disk_access() if self._is_localhost() else None,
                    "pairing_codes": pairing_codes,
                    "public_tunnel": tunnel_info if self._is_localhost() else {"active": tunnel_info.get("active", False)},
                    "tailscale": ts_state if self._is_localhost() else {"connected": ts_state["connected"]},
                }
            )
            return

        # 공개 자동 업데이트(OTA) 배포 엔드포인트 (앱 실행 파일 번들만 제공, 계정·세션·미디어 미포함)
        if route == "/api/update/manifest":
            self._send_json(self.state.updater.get_host_manifest())
            return

        if route == "/api/update/download-app.zip":
            try:
                pkg = self.state.updater.get_or_build_host_app_package()
                self._stream_file(
                    Path(pkg["zip_path"]),
                    extra_headers={
                        "X-Update-Version": str(pkg["version"]),
                        "X-Update-Sha256": str(pkg["sha256"]),
                        "Content-Disposition": f'attachment; filename="HS-Premiere-Bridge-v{pkg["version"]}.zip"',
                    },
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

        if route in ("/update", "/update.sh"):
            proto = self.headers.get("X-Forwarded-Proto") or "http"
            host_hdr = self.headers.get("Host") or f"127.0.0.1:{self.state.port}"
            base_url = f"{proto}://{host_hdr}"
            if route == "/update.sh":
                script_txt = self.state.updater.build_bootstrap_shell_script(base_url)
                self._send_bytes(script_txt.encode("utf-8"), content_type="text/plain; charset=utf-8")
            else:
                html_txt = self.state.updater.build_bootstrap_html_page(base_url)
                self._send_bytes(html_txt.encode("utf-8"), content_type="text/html; charset=utf-8")
            return

        if not self._check_auth():
            return

        try:
            if route == "/api/status":
                if self.state.mode == "host":
                    env_counts = self.state.get_cached_env_manifest(max_age_sec=60.0).get(
                        "counts",
                        {"fonts": 0, "mogrts": 0, "luts": 0, "presets": 0, "extensions": 0, "plugins": 0},
                    )
                    nets_now = detect_network_addresses()
                    ts_now = detect_tailscale_state(nets_now["tailscale_ips"])
                else:
                    env_counts = {"fonts": 0, "mogrts": 0, "luts": 0, "presets": 0, "extensions": 0, "plugins": 0}
                    nets_now = {"tailscale_ips": [], "lan_ips": []}
                    ts_now = None

                self._send_json(
                    {
                        "ok": True,
                        "service": "hs_premiere_bridge",
                        "version": DAEMON_VERSION,
                        "mode": self.state.mode,
                        "port": self.state.port,
                        "hostname": os.uname().nodename,
                        "full_disk_access": has_full_disk_access() if self._is_localhost() else None,
                        "network": nets_now,
                        "tailscale": ts_now,
                        "public_tunnel": self.state.tunnel.get_info() if self._is_localhost() else None,
                        "fluid_telemetry": self.state.fluid_host.get_telemetry(),
                        "virtual_drive": self.state.virtual_drive.get_status() if self._is_localhost() else None,
                        "adobe_apps": {"premiere": self.state.get_cached_premiere_apps()},
                        "env_counts": env_counts,
                        "settings": self.state.settings,
                    }
                )
                return

            # ---------- Fluid 실시간 스트리밍 엔드포인트 (Host) ----------

            if route == "/api/fluid/telemetry":
                self._send_json({"ok": True, "telemetry": self.state.fluid_host.get_telemetry()})
                return

            if route == "/api/fluid/plan":
                raw_p = (qs.get("path") or [""])[0]
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 영상 경로입니다."}, status=404)
                    return
                plan = dict(self.state.fluid_host.get_virtual_plan(found))
                plan.pop("header_bytes", None)
                self._send_json(plan)
                return

            if route == "/api/fluid/header":
                raw_p = (qs.get("path") or [""])[0]
                use_z = (qs.get("z") or ["0"])[0] == "1"
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 영상 경로입니다.", "code": "ENOENT"}, status=404)
                    return
                hdr_bytes = self.state.fluid_host.get_virtual_header_bytes(found)
                if use_z and len(hdr_bytes) >= 1024:
                    comp = zlib.compress(hdr_bytes, level=1)
                    if len(comp) < len(hdr_bytes):
                        self._send_bytes(
                            comp,
                            extra_headers={
                                "X-Bridge-Codec": "zlib",
                                "X-Raw-Length": str(len(hdr_bytes)),
                            },
                        )
                        return
                self._send_bytes(hdr_bytes, extra_headers={"X-Bridge-Codec": "raw", "X-Raw-Length": str(len(hdr_bytes))})
                return

            if route == "/api/fluid/gop":
                raw_p = (qs.get("path") or [""])[0]
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                gop_idx = int((qs.get("gop") or ["0"])[0])
                policy = (qs.get("policy") or [""])[0].strip()
                is_pf = (qs.get("pf") or ["0"])[0] == "1"
                qos_hint = (qs.get("qos") or [""])[0].strip()
                want_pair = (qs.get("pair") or ["0"])[0] == "1" and gop_idx == 0
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 영상 경로입니다."}, status=404)
                    return
                if want_pair:
                    pkt, meta = self.state.fluid_host.get_encoded_gop_pair_packet(
                        file_path=found,
                        client_policy=policy,
                    )
                    self._send_bytes(
                        pkt,
                        extra_headers={
                            "X-Fluid-Tier": str(meta.get("tier", "high")),
                            "X-Fluid-Encode-Ms": str(meta.get("encode_ms", 0.0)),
                            "X-Fluid-Pair": "1" if meta.get("pair") else "0",
                        },
                    )
                    return
                pkt, meta = self.state.fluid_host.get_encoded_gop_packet(
                    file_path=found,
                    gop_index=gop_idx,
                    client_policy=policy,
                    is_prefetch=is_pf,
                    qos=qos_hint,
                )
                self._send_bytes(
                    pkt,
                    extra_headers={
                        "X-Fluid-Tier": str(meta.get("tier", "high")),
                        "X-Fluid-Encode-Ms": str(meta.get("encode_ms", 0.0)),
                    },
                )
                return

            if route == "/api/fluid/aux":
                raw_p = (qs.get("path") or [""])[0]
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                aux_off = int((qs.get("offset") or ["0"])[0])
                aux_len = min(4 * 1024 * 1024, max(0, int((qs.get("length") or ["262144"])[0])))
                use_z = (qs.get("z") or ["1"])[0] == "1"
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 영상 경로입니다.", "code": "ENOENT"}, status=404)
                    return
                raw_aux = self.state.fluid_host.read_compacted_aux_slice(found, aux_off, aux_len)
                if use_z and len(raw_aux) >= 1024:
                    comp = zlib.compress(raw_aux, level=1)
                    if len(comp) < len(raw_aux):
                        self._send_bytes(
                            comp,
                            extra_headers={
                                "X-Bridge-Codec": "zlib",
                                "X-Raw-Length": str(len(raw_aux)),
                            },
                        )
                        return
                self._send_bytes(raw_aux, extra_headers={"X-Bridge-Codec": "raw", "X-Raw-Length": str(len(raw_aux))})
                return

            if route == "/api/fluid/aux-seg":
                raw_p = (qs.get("path") or [""])[0]
                seg_idx = int((qs.get("seg") or ["0"])[0])
                policy = (qs.get("policy") or [""])[0].strip()
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 영상 경로입니다.", "code": "ENOENT"}, status=404)
                    return
                m4a_pkt, meta = self.state.fluid_host.get_encoded_aux_pcm_segment(
                    file_path=found,
                    seg_index=seg_idx,
                    client_policy=policy,
                )
                self._send_bytes(
                    m4a_pkt,
                    content_type="audio/mp4",
                    extra_headers={
                        "X-Audio-Codec": "m4a",
                        "X-Audio-Frames": str(meta.get("frames", 0)),
                        "X-Fluid-Encode-Ms": str(meta.get("encode_ms", 0.0)),
                    },
                )
                return

            if route == "/api/fluid/wav-plan":
                raw_p = (qs.get("path") or [""])[0]
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 오디오 경로입니다.", "code": "ENOENT"}, status=404)
                    return
                self._send_json(self.state.fluid_host.get_wav_plan(found))
                return

            if route == "/api/fluid/wav-seg":
                raw_p = (qs.get("path") or [""])[0]
                seg_idx = int((qs.get("seg") or ["0"])[0])
                policy = (qs.get("policy") or [""])[0].strip()
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not found.is_file() or not is_allowed_host_fs_path(found):
                    self._send_json({"error": "유효하지 않은 오디오 경로입니다.", "code": "ENOENT"}, status=404)
                    return
                m4a_pkt, meta = self.state.fluid_host.get_encoded_wav_segment(
                    file_path=found,
                    seg_index=seg_idx,
                    client_policy=policy,
                )
                self._send_bytes(
                    m4a_pkt,
                    content_type="audio/mp4",
                    extra_headers={
                        "X-Audio-Codec": "m4a",
                        "X-Audio-Frames": str(meta.get("frames", 0)),
                        "X-Fluid-Encode-Ms": str(meta.get("encode_ms", 0.0)),
                    },
                )
                return

            if route == "/api/fluid/peak-stat":
                pek_id = (qs.get("id") or [""])[0].strip()
                pek_file = self.state.peak_index.get_pek_file_by_id(pek_id)
                if pek_file is None or not pek_file.is_file():
                    self._send_json({"ok": True, "exists": False})
                    return
                pst = pek_file.stat()
                self._send_json(
                    {
                        "ok": True,
                        "exists": True,
                        "size": int(pst.st_size),
                        "mtime": int(pst.st_mtime),
                    }
                )
                return

            if route == "/api/fluid/peak-stream":
                pek_id = (qs.get("id") or [""])[0].strip()
                target_cs = (qs.get("cs") or [""])[0].strip()
                use_z = (qs.get("z") or ["0"])[0] == "1"
                pek_file = self.state.peak_index.get_pek_file_by_id(pek_id)
                if pek_file is None or not pek_file.is_file():
                    self._send_json({"error": "피크파일을 찾을 수 없습니다.", "code": "ENOENT"}, status=404)
                    return
                f_sz = pek_file.stat().st_size
                r_s = 0
                r_e = max(0, f_sz - 1)
                range_hdr = self.headers.get("Range")
                if range_hdr and range_hdr.startswith("bytes="):
                    m = re.match(r"bytes=(\d+)-(\d+)", range_hdr)
                    if m:
                        r_s = int(m.group(1))
                        r_e = min(f_sz - 1, int(m.group(2)))
                if f_sz == 0 or r_s > r_e or r_s >= f_sz:
                    self._send_bytes(b"")
                    return
                r_len = min(r_e - r_s + 1, 4 * 1024 * 1024)
                with pek_file.open("rb") as pf:
                    pf.seek(r_s)
                    slice_raw = pf.read(r_len)
                if target_cs:
                    slice_raw = patch_pek_chunk_content_state(slice_raw, r_s, target_cs)
                if use_z and len(slice_raw) >= 512:
                    comp = zlib.compress(slice_raw, level=1)
                    if len(comp) < len(slice_raw):
                        self._send_bytes(
                            comp,
                            extra_headers={
                                "X-Bridge-Codec": "zlib",
                                "X-Raw-Length": str(len(slice_raw)),
                            },
                        )
                        return
                self._send_bytes(slice_raw, extra_headers={"X-Bridge-Codec": "raw", "X-Raw-Length": str(len(slice_raw))})
                return

            # ---------- 호스트 파일시스템 엔드포인트 ----------

            if route == "/api/fs/roots":
                self._send_json(list_host_fs_roots())
                return

            if route == "/api/fs/list":
                dir_p = (qs.get("path") or [""])[0]
                sq = (qs.get("q") or [""])[0]
                listing = list_host_directory(dir_p, sq)
                self.state.fluid_host.prewarm_directory_plans_async(listing.get("entries", []))
                self._send_json(listing)
                return

            if route == "/api/fs/stat":
                raw_p = (qs.get("path") or [""])[0]
                if not raw_p.strip():
                    self._send_json({"error": "경로가 비어 있습니다."}, status=400)
                    return
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if found is None or not is_allowed_host_fs_path(found):
                    self._send_json({"ok": True, "exists": False})
                    return
                is_d = safe_is_dir(found)
                st = found.stat()
                self._send_json(
                    {
                        "ok": True,
                        "exists": True,
                        "path": str(found),
                        "name": found.name,
                        "is_dir": is_d,
                        "size": 0 if is_d else st.st_size,
                        "mtime": int(st.st_mtime),
                    }
                )
                return

            if route == "/api/fs/stream":
                raw_p = (qs.get("path") or [""])[0]
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                use_z = (qs.get("z") or ["0"])[0] == "1"
                found = resolve_existing_unicode_path(raw_p)
                if not found or not is_allowed_host_fs_path(found) or not safe_is_file(found):
                    self._send_json({"error": "파일을 찾을 수 없거나 허용되지 않은 경로입니다."}, status=404)
                    return
                range_hdr = self.headers.get("Range")
                if range_hdr and range_hdr.startswith("bytes="):
                    m = re.match(r"bytes=(\d+)-(\d+)", range_hdr)
                    if m:
                        f_sz = found.stat().st_size
                        r_s = int(m.group(1))
                        r_e = min(f_sz - 1, int(m.group(2)))
                        r_len = r_e - r_s + 1
                        if 0 <= r_s <= r_e < f_sz:
                            self.state.raw_qos.pace_if_background_bulk(
                                file_path=str(found),
                                file_size=f_sz,
                                range_start=r_s,
                                range_len=r_len,
                                is_fluid_active_fn=self.state.fluid_host.is_fluid_playback_active,
                            )
                            if (
                                use_z
                                and 1024 <= r_len <= 2 * 1024 * 1024
                                and found.suffix.lower() not in ALREADY_COMPRESSED_RAW_EXTS
                            ):
                                with found.open("rb") as rf:
                                    rf.seek(r_s)
                                    slice_raw = rf.read(r_len)
                                comp = zlib.compress(slice_raw, level=1)
                                if len(comp) < len(slice_raw):
                                    self._send_bytes(
                                        comp,
                                        extra_headers={
                                            "X-Bridge-Codec": "zlib",
                                            "X-Raw-Length": str(len(slice_raw)),
                                        },
                                    )
                                    return
                self._stream_file(found)
                return

            # ---------- 작업 환경 동기화 엔드포인트 ----------

            if route == "/api/env/manifest":
                migrator = EnvironmentMigrator()
                manifest = migrator.build_full_manifest()
                with self.state.lock:
                    self.state._env_manifest_cache = manifest
                    self.state._env_manifest_at = time.time()
                self._send_json(manifest)
                return

            if route == "/api/env/download":
                category = (qs.get("category") or [""])[0]
                key = (qs.get("key") or [""])[0]
                manifest = self.state.get_cached_env_manifest(max_age_sec=300.0)
                items = manifest.get("categories", {}).get(category, [])
                matched = next((x for x in items if x["key"] == key), None)
                if not matched:
                    self._send_json({"error": f"항목을 찾을 수 없습니다: {category}/{key}"}, status=404)
                    return
                src_path = Path(matched["abs_path"])
                if src_path.is_dir():
                    zip_file = pack_bundle_to_temp_zip(src_path, self.state.scratch_dir)
                    self._stream_file(zip_file, extra_headers={"X-Bundle-Archive": "zip"})
                else:
                    self._stream_file(src_path)
                return

            # ---------- 공용 상태 / 태스크 / 세션 ----------

            m_task = re.match(r"^/api/tasks/([a-f0-9]+)$", route)
            if m_task:
                task = self.state.tasks.get(m_task.group(1))
                if not task:
                    self._send_json({"error": "작업을 찾을 수 없습니다."}, status=404)
                    return
                self._send_json(task)
                return

            if route == "/api/auth/users":
                self._send_json({"ok": True, "users": self.state.auth.list_users_public()})
                return

            if route == "/api/client/session":
                self._send_json({"ok": True, "session": self.state.auth.read_client_session()})
                return

            if route == "/api/remote/discover-hosts":
                self._send_json({"ok": True, "hosts": discover_hosts_on_lan()})
                return

            if route == "/api/update/config":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 앱에서만 업데이트 설정을 조회할 수 있습니다."}, status=403)
                    return
                self._send_json({"ok": True, "config": self.state.updater.get_config(include_secret=False)})
                return

            self._send_json({"error": f"알 수 없는 GET 경로: {route}"}, status=404)
        except PermissionError as pe:
            self._send_json({"error": str(pe), "code": "EACCES"}, status=403)
        except FileNotFoundError as fnf:
            self._send_json({"error": str(fnf), "code": "ENOENT"}, status=404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            # 공개 인증 엔드포인트
            if route == "/api/auth/login":
                body = self._read_json_body()
                try:
                    sess = self.state.auth.login(
                        (body.get("username") or "").strip(),
                        body.get("password") or "",
                        device_name=(body.get("device_name") or "").strip(),
                    )
                    self._send_json({"ok": True, "session": sess, "hostname": os.uname().nodename})
                except PermissionError as pe:
                    self._send_json({"ok": False, "error": str(pe)}, status=401)
                return

            if route == "/api/auth/setup":
                if self.state.auth.has_accounts() and not self._is_localhost():
                    self._send_json({"ok": False, "error": "이미 계정이 설정된 호스트입니다."}, status=403)
                    return
                body = self._read_json_body()
                uname = (body.get("username") or "").strip()
                pw = body.get("password") or ""
                user = self.state.auth.create_or_update_user(uname, pw, role="admin", display_name=uname)
                sess = self.state.auth.login(uname, pw, device_name=os.uname().nodename)
                self._send_json({"ok": True, "user": user, "session": sess})
                return

            if route == "/api/auth/logout":
                self.state.auth.logout(self._extract_token())
                self._send_json({"ok": True})
                return

            if not self._check_auth():
                return

            # 계정 및 터널 관리
            if route == "/api/auth/users":
                body = self._read_json_body()
                user = self.state.auth.create_or_update_user(
                    (body.get("username") or "").strip(),
                    body.get("password") or "",
                    role=body.get("role") or "editor",
                    display_name=(body.get("display_name") or "").strip(),
                )
                self._send_json({"ok": True, "user": user, "users": self.state.auth.list_users_public()})
                return

            if route == "/api/auth/users/delete":
                body = self._read_json_body()
                self.state.auth.delete_user((body.get("username") or "").strip())
                self._send_json({"ok": True, "users": self.state.auth.list_users_public()})
                return

            if route == "/api/tunnel/start":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 호스트에서만 터널을 제어할 수 있습니다."}, status=403)
                    return
                body = self._read_json_body()
                info = self.state.tunnel.start_tunnel(custom_token=(body.get("custom_token") or "").strip())
                pub_url = info.get("public_url") or ""
                self._send_json(
                    {
                        "ok": bool(info.get("active") and pub_url),
                        "tunnel": info,
                        "pairing_code": encode_pairing_url(pub_url) if pub_url else "",
                    }
                )
                return

            if route == "/api/tunnel/stop":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 호스트에서만 터널을 제어할 수 있습니다."}, status=403)
                    return
                self._send_json({"ok": True, "tunnel": self.state.tunnel.stop_tunnel()})
                return

            if route == "/api/client/session":
                body = self._read_json_body()
                saved = self.state.auth.save_client_session(body)
                with self.state.lock:
                    if body.get("host_url"):
                        self.state.settings["remote_host_url"] = body["host_url"]
                    if "token" in body:
                        self.state.settings["remote_token"] = body["token"]
                    self.state.save_settings()
                self._send_json({"ok": True, "session": saved})
                return

            # ---------- 호스트 권한 서킷 브레이커 재확인 및 양방향 파일 쓰기 API ----------

            if route == "/api/fluid/peak-index":
                body = self._read_json_body()
                raw_paths = body.get("paths") or []
                if not isinstance(raw_paths, list):
                    self._send_json({"error": "paths 배열이 필요합니다."}, status=400)
                    return
                entries = self.state.peak_index.resolve_peaks_for_paths(
                    raw_paths=raw_paths[:2500],
                    resolve_path_fn=resolve_existing_unicode_path,
                    is_allowed_fn=is_allowed_host_fs_path,
                    is_fluid_candidate_fn=lambda nm, sz: (
                        sz > PASSTHROUGH_MAX_BYTES and Path(nm).suffix.lower() in STREAMABLE_EXTENSIONS
                    ),
                    peek_fluid_plan_fn=self.state.fluid_host.peek_virtual_plan,
                )
                self._send_json({"ok": True, "entries": entries, "count": len(entries)})
                return

            if route == "/api/fluid/project-open-bundle":
                t_b0 = time.perf_counter()
                body = self._read_json_body()
                raw_paths = body.get("paths") or []
                if not isinstance(raw_paths, list):
                    self._send_json({"error": "paths 배열이 필요합니다."}, status=400)
                    return
                capped_paths = [str(p).strip() for p in raw_paths[:1800] if isinstance(p, str) and str(p).strip()]

                # 1) 피크파일 인덱스 즉시 수집 (0 SMB stat)
                peak_entries = self.state.peak_index.resolve_peaks_for_paths(
                    raw_paths=capped_paths,
                    resolve_path_fn=resolve_existing_unicode_path,
                    is_allowed_fn=is_allowed_host_fs_path,
                    is_fluid_candidate_fn=lambda nm, sz: (
                        sz > PASSTHROUGH_MAX_BYTES and Path(nm).suffix.lower() in STREAMABLE_EXTENSIONS
                    ),
                    peek_fluid_plan_fn=self.state.fluid_host.peek_virtual_plan,
                )

                # 2) 주변 수천 개 비참조 형제 파일 스캔을 생략하고, 프로젝트가 실제 참조하는 에셋만 16스레드 직접 stat!
                dedup_targets: List[str] = []
                seen_nfc: Set[str] = set()
                for rp in capped_paths:
                    norm_p = unicodedata.normalize("NFC", rp)
                    if not _is_safe_indexed_path_str(norm_p) or norm_p in seen_nfc:
                        continue
                    seen_nfc.add(norm_p)
                    dedup_targets.append(norm_p)

                def _stat_one_ref(norm_p: str) -> Optional[Tuple[Path, str, int, int, bool]]:
                    p_obj = Path(norm_p)
                    try:
                        st = p_obj.stat()
                        actual_p = p_obj
                    except OSError:
                        found = resolve_existing_unicode_path(norm_p)
                        if found is None:
                            return None
                        try:
                            st = found.stat()
                            actual_p = found
                        except OSError:
                            return None
                    is_d = os.path.isdir(actual_p)
                    return (
                        actual_p,
                        unicodedata.normalize("NFC", str(actual_p)),
                        0 if is_d else int(st.st_size),
                        int(st.st_mtime),
                        is_d,
                    )

                resolved_stats: List[Tuple[Path, str, int, int, bool]] = []
                if dedup_targets:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="bundle_st") as spool:
                        for sres in spool.map(_stat_one_ref, dedup_targets):
                            if sres is not None:
                                resolved_stats.append(sres)

                # 3) 기캐시된 플랜을 즉시 포함하고, 미캐시 영상/WAV는 호스트 병렬 프리워머 즉시 가동!
                files_payload: List[Dict[str, Any]] = []
                cached_video_plans: Dict[str, Dict[str, Any]] = {}
                cached_wav_plans: Dict[str, Dict[str, Any]] = {}
                uncached_videos: List[Path] = []
                uncached_wavs: List[Path] = []
                referenced_fluid_videos: List[Path] = []

                for p_obj, p_nfc, esz, emt, is_d in resolved_stats:
                    files_payload.append(
                        {
                            "path": str(p_obj),
                            "size": esz,
                            "mtime": emt,
                            "is_dir": is_d,
                        }
                    )
                    if is_d:
                        continue
                    sfx = p_obj.suffix.lower()
                    if esz > PASSTHROUGH_MAX_BYTES and sfx in STREAMABLE_EXTENSIONS:
                        vpl = self.state.fluid_host.peek_virtual_plan(p_obj, esz, emt)
                        if vpl is not None:
                            clean_vpl = dict(vpl)
                            clean_vpl.pop("header_bytes", None)
                            cached_video_plans[p_nfc] = clean_vpl
                            if clean_vpl.get("mode") == "fluid_jit":
                                referenced_fluid_videos.append(p_obj)
                        else:
                            uncached_videos.append(p_obj)
                    elif esz >= FLUID_WAV_MIN_BYTES and sfx == ".wav":
                        wpl = self.state.fluid_host.peek_wav_plan(p_obj, esz, emt)
                        if wpl is not None:
                            cached_wav_plans[p_nfc] = wpl
                        else:
                            uncached_wavs.append(p_obj)

                raw_prproj_p = str(body.get("prproj_path") or "").strip()
                prproj_found: Optional[Path] = None
                if raw_prproj_p:
                    cand_pr = resolve_existing_unicode_path(raw_prproj_p)
                    if cand_pr is not None and cand_pr.is_file() and is_allowed_host_fs_path(cand_pr):
                        prproj_found = cand_pr

                raw_cuts = body.get("cut_inpoints") or []
                client_cuts: List[Tuple[str, float]] = []
                if isinstance(raw_cuts, list):
                    for item in raw_cuts[:420]:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            try:
                                cp = str(item[0]).strip()
                                cs = float(item[1])
                                if cp and _is_safe_indexed_path_str(unicodedata.normalize("NFC", cp)):
                                    client_cuts.append((cp, max(0.0, cs)))
                            except (TypeError, ValueError):
                                pass

                warm_video_targets = list(uncached_videos) + referenced_fluid_videos
                if warm_video_targets or uncached_wavs or prproj_found is not None or client_cuts:
                    self.state.fluid_host.prewarm_project_media_async(
                        warm_video_targets,
                        uncached_wavs,
                        prproj_path=prproj_found,
                        cut_inpoints=client_cuts,
                        resolve_path_fn=resolve_existing_unicode_path,
                    )

                bundle_obj = {
                    "ok": True,
                    "roots": list_host_fs_roots(),
                    "peaks": peak_entries,
                    "files": files_payload,
                    "video_plans": cached_video_plans,
                    "wav_plans": cached_wav_plans,
                    "uncached_video_count": len(uncached_videos),
                }
                raw_json = json.dumps(bundle_obj, ensure_ascii=False).encode("utf-8")
                comp_json = zlib.compress(raw_json, level=1)
                dur_ms = (time.perf_counter() - t_b0) * 1000.0
                try:
                    sys.stdout.write(
                        f"[{time.strftime('%H:%M:%S')}] ProjectOpenBundle: files={len(files_payload)}, peaks={len(peak_entries)}, "
                        f"vplans={len(cached_video_plans)} (+{len(uncached_videos)} warming), bytes={len(comp_json)//1024}KB ({dur_ms:.0f}ms)\n"
                    )
                    sys.stdout.flush()
                except OSError:
                    pass
                self._send_bytes(
                    comp_json,
                    content_type="application/json; charset=utf-8",
                    extra_headers={
                        "X-Bridge-Codec": "zlib",
                        "X-Raw-Length": str(len(raw_json)),
                    },
                )
                return

            if route == "/api/fluid/prewarm-cuts":
                body = self._read_json_body()
                raw_cuts = body.get("cuts") or []
                parsed_cuts: List[Tuple[str, float]] = []
                if isinstance(raw_cuts, list):
                    for item in raw_cuts[:420]:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            try:
                                cp = str(item[0]).strip()
                                cs = float(item[1])
                                if cp and _is_safe_indexed_path_str(unicodedata.normalize("NFC", cp)):
                                    parsed_cuts.append((cp, max(0.0, cs)))
                            except (TypeError, ValueError):
                                pass
                if parsed_cuts:
                    self.state.fluid_host.prewarm_timeline_cuts_async(
                        parsed_cuts,
                        resolve_path_fn=resolve_existing_unicode_path,
                    )
                self._send_json({"ok": True, "scheduled": len(parsed_cuts)})
                return

            if route == "/api/fluid/plan-header-batch":
                body = self._read_json_body()
                raw_paths = body.get("paths") or []
                if not isinstance(raw_paths, list):
                    self._send_json({"error": "paths 배열이 필요합니다."}, status=400)
                    return
                want_headers = bool(body.get("include_headers", True))
                targets = [str(p).strip() for p in raw_paths[:28] if isinstance(p, str) and str(p).strip()]

                def _load_one_ph(rp: str) -> Optional[Tuple[str, Dict[str, Any]]]:
                    norm_p = unicodedata.normalize("NFC", rp)
                    if not _is_safe_indexed_path_str(norm_p):
                        return None
                    found = resolve_existing_unicode_path(rp)
                    if found is None or not found.is_file() or not is_allowed_host_fs_path(found):
                        return None
                    try:
                        pl = dict(self.state.fluid_host.get_virtual_plan(found))
                        pl.pop("header_bytes", None)
                        hdr_b64 = ""
                        if want_headers and pl.get("mode") == "fluid_jit":
                            hb = self.state.fluid_host.get_virtual_header_bytes(found)
                            if hb:
                                hdr_b64 = base64.b64encode(hb).decode("ascii")
                        return (norm_p, {"plan": pl, "header_b64": hdr_b64})
                    except Exception:
                        return None

                items_out: Dict[str, Dict[str, Any]] = {}
                if targets:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="ph_batch") as ph_pool:
                        for ph_res in ph_pool.map(_load_one_ph, targets):
                            if ph_res is not None:
                                items_out[ph_res[0]] = ph_res[1]

                raw_out = json.dumps({"ok": True, "items": items_out}, ensure_ascii=False).encode("utf-8")
                comp_out = zlib.compress(raw_out, level=1)
                self._send_bytes(
                    comp_out,
                    content_type="application/json; charset=utf-8",
                    extra_headers={
                        "X-Bridge-Codec": "zlib",
                        "X-Raw-Length": str(len(raw_out)),
                    },
                )
                return

            if route == "/api/host/recheck-permissions":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 앱에서만 권한 상태를 갱신할 수 있습니다."}, status=403)
                    return
                _HOST_TCC_GUARD.reset()
                reset_documents_tcc_cache()
                fda = has_full_disk_access(force_wait=True)
                self._send_json({"ok": True, "full_disk_access": fda})
                return

            if route == "/api/fs/mkdir":
                body = self._read_json_body()
                parent_raw = (body.get("parent_path") or "").strip()
                folder_name = re.sub(r"[/\\:\0]+", "_", (body.get("folder_name") or "").strip())
                if not parent_raw or not folder_name:
                    self._send_json({"error": "폴더 경로와 이름을 입력해 주세요."}, status=400)
                    return
                _HOST_TCC_GUARD.ensure_accessible(parent_raw)
                parent = resolve_existing_unicode_path(parent_raw) or Path(parent_raw).expanduser()
                new_dir = (parent / folder_name).resolve(strict=False)
                if not is_allowed_host_fs_path(new_dir):
                    self._send_json({"error": "허용되지 않은 경로입니다."}, status=403)
                    return
                new_dir.mkdir(parents=True, exist_ok=True)
                self._send_json({"ok": True, "created_path": str(new_dir), "name": new_dir.name})
                return

            if route == "/api/fs/touch":
                body = self._read_json_body()
                raw_p = (body.get("path") or "").strip()
                trunc = bool(body.get("truncate", False))
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                target = Path(raw_p).expanduser()
                if not is_allowed_host_fs_path(target):
                    self._send_json({"error": "허용되지 않은 경로입니다."}, status=403)
                    return
                target.parent.mkdir(parents=True, exist_ok=True)
                if trunc or not target.exists():
                    target.write_bytes(b"")
                else:
                    os.utime(target, None)
                self._send_json({"ok": True, "path": str(target)})
                return

            if route == "/api/fs/write-bytes":
                raw_p = (qs.get("path") or [""])[0].strip()
                offset = int((qs.get("offset") or ["0"])[0])
                trunc = (qs.get("truncate") or ["0"])[0] == "1"
                length = int(self.headers.get("Content-Length", "0") or "0")
                data = self.rfile.read(length) if length > 0 else b""

                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                existing = resolve_existing_unicode_path(raw_p)
                target = existing if (existing and existing.is_file()) else Path(raw_p).expanduser()
                if not is_allowed_host_fs_path(target):
                    self._send_json({"error": "허용되지 않은 경로입니다."}, status=403)
                    return
                target.parent.mkdir(parents=True, exist_ok=True)
                if trunc or not target.exists():
                    with target.open("wb") as f:
                        if offset > 0:
                            f.seek(offset)
                        f.write(data)
                else:
                    with target.open("r+b") as f:
                        f.seek(offset)
                        f.write(data)
                self._send_json({"ok": True, "written": len(data), "size": target.stat().st_size})
                return

            if route == "/api/fs/remove":
                body = self._read_json_body()
                raw_p = (body.get("path") or "").strip()
                _HOST_TCC_GUARD.ensure_accessible(raw_p)
                found = resolve_existing_unicode_path(raw_p)
                if not found or not is_allowed_host_fs_path(found):
                    self._send_json({"ok": True})
                    return
                if found.is_dir() and not found.is_symlink():
                    found.rmdir()
                else:
                    found.unlink(missing_ok=True)
                self._send_json({"ok": True})
                return

            if route == "/api/fs/rename":
                body = self._read_json_body()
                src_raw = (body.get("src_path") or "").strip()
                dst_raw = (body.get("dst_path") or "").strip()
                _HOST_TCC_GUARD.ensure_accessible(src_raw)
                _HOST_TCC_GUARD.ensure_accessible(dst_raw)
                src = resolve_existing_unicode_path(src_raw)
                dst = Path(dst_raw).expanduser()
                if not src or not is_allowed_host_fs_path(src) or not is_allowed_host_fs_path(dst):
                    self._send_json({"error": "유효하지 않은 이름변경 경로입니다."}, status=403)
                    return
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
                self._send_json({"ok": True, "dst_path": str(dst)})
                return

            # ---------- Fluid 스트리밍 하이브리드 정책 제어 ----------

            if route == "/api/fluid/policy":
                body = self._read_json_body()
                policy = (body.get("policy") or "auto").strip()
                tel = self.state.fluid_host.set_quality_policy(policy)
                with self.state.lock:
                    self.state.settings["quality_policy"] = policy
                    self.state.save_settings()
                self._send_json({"ok": True, "telemetry": tel})
                return

            # ---------- 리모트 로컬 가상 드라이브 & 환경 동기화 제어 ----------

            if route == "/api/remote/drive-mount":
                body = self._read_json_body()
                host_url = (body.get("host_url") or self.state.settings.get("remote_host_url") or "").rstrip("/")
                token = body.get("token") or self.state.settings.get("remote_token") or ""
                with self.state.lock:
                    self.state.settings["remote_host_url"] = host_url
                    self.state.settings["remote_token"] = token
                    self.state.save_settings()
                st = self.state.virtual_drive.mount_host_drive(host_url=host_url, token=token)
                self._send_json({"ok": st["mounted"], "virtual_drive": st})
                return

            if route == "/api/remote/drive-unmount":
                st = self.state.virtual_drive.unmount()
                self._send_json({"ok": True, "virtual_drive": st})
                return

            if route == "/api/remote/drive-exact-mirrors":
                st = self.state.virtual_drive.enable_exact_path_mirrors()
                self._send_json({"ok": True, "virtual_drive": st})
                return

            if route == "/api/remote/drive-clear-cache":
                st = self.state.virtual_drive.clear_cache()
                self._send_json({"ok": True, "virtual_drive": st})
                return

            if route == "/api/remote/fluid-policy":
                body = self._read_json_body()
                policy = (body.get("policy") or "auto").strip()
                host_url = (body.get("host_url") or self.state.settings.get("remote_host_url") or "").rstrip("/")
                token = body.get("token") or self.state.settings.get("remote_token") or ""
                st = self.state.virtual_drive.set_quality_policy(policy)
                with self.state.lock:
                    self.state.settings["quality_policy"] = policy
                    self.state.save_settings()
                host_tel = None
                if host_url:
                    try:
                        headers = {"Content-Type": "application/json", "User-Agent": BRIDGE_HTTP_UA}
                        if token:
                            headers["X-Bridge-Token"] = token
                        req = urllib.request.Request(
                            f"{host_url}/api/fluid/policy",
                            data=json.dumps({"policy": policy}).encode("utf-8"),
                            headers=headers,
                            method="POST",
                        )
                        with urlopen_with_macos_certs(req, timeout=8.0) as resp:
                            host_tel = json.loads(resp.read().decode("utf-8")).get("telemetry")
                    except Exception:
                        pass
                self._send_json({"ok": True, "virtual_drive": st, "host_telemetry": host_tel})
                return

            if route == "/api/remote/env-compare":
                body = self._read_json_body()
                host_url = (body.get("host_url") or self.state.settings.get("remote_host_url") or "").rstrip("/")
                token = body.get("token") or self.state.settings.get("remote_token") or ""
                headers = {"User-Agent": BRIDGE_HTTP_UA}
                if token:
                    headers["X-Bridge-Token"] = token
                req = urllib.request.Request(f"{host_url}/api/env/manifest", headers=headers)
                with urlopen_with_macos_certs(req, timeout=20.0) as resp:
                    host_manifest = json.loads(resp.read().decode("utf-8"))
                self._send_json(EnvironmentMigrator().compare_with_host(host_manifest))
                return

            if route == "/api/remote/env-migrate":
                body = self._read_json_body()
                host_url = (body.get("host_url") or self.state.settings.get("remote_host_url") or "").rstrip("/")
                token = body.get("token") or self.state.settings.get("remote_token") or ""
                cats = body.get("categories") or ["fonts", "mogrts", "luts", "presets", "plugins"]
                tid = self.state.create_task("호스트 작업 환경 자동 동기화")

                def _mig_worker() -> None:
                    try:
                        res = EnvironmentMigrator().migrate_from_host(
                            host_url=host_url,
                            token=token,
                            selected_categories=cats,
                            progress_cb=lambda c, t, m: self.state.update_task(tid, c, t, m),
                        )
                        self.state.finish_task(tid, result=res)
                    except Exception as e:
                        self.state.finish_task(tid, error=str(e))

                threading.Thread(target=_mig_worker, daemon=True).start()
                self._send_json({"ok": True, "task_id": tid})
                return

            if route == "/api/update/config":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 앱에서만 업데이트 설정을 변경할 수 있습니다."}, status=403)
                    return
                body = self._read_json_body()
                saved_cfg = self.state.updater.save_config(body)
                self._send_json({"ok": True, "config": saved_cfg})
                return

            if route == "/api/update/check":
                if not self._is_localhost():
                    self._send_json({"error": "로컬 앱에서만 업데이트 확인을 요청할 수 있습니다."}, status=403)
                    return
                body = self._read_json_body()
                cur_ver = str(body.get("current_version") or DAEMON_VERSION).strip()
                role = str(body.get("role") or self.state.mode).strip()
                host_url = str(body.get("host_url") or self.state.settings.get("remote_host_url") or "").strip()
                host_tok = str(body.get("token") or self.state.settings.get("remote_token") or "").strip()
                res = self.state.updater.check_for_updates(
                    current_version=cur_ver,
                    role=role,
                    host_url=host_url,
                    host_token=host_tok,
                )
                self._send_json(res)
                return

            self._send_json({"error": f"알 수 없는 POST 경로: {route}"}, status=404)
        except PermissionError as pe:
            self._send_json({"error": str(pe), "code": "EACCES"}, status=403)
        except FileNotFoundError as fnf:
            self._send_json({"error": str(fnf), "code": "ENOENT"}, status=404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)


class ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def _reclaim_port_or_exit_if_healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/info", timeout=1.5) as r:
            info = json.loads(r.read().decode("utf-8"))
            if info.get("service") == "hs_premiere_bridge" and info.get("version") == DAEMON_VERSION:
                return False
    except Exception:
        pass

    my_pid = os.getpid()
    parent_pid = os.getppid()
    try:
        out = subprocess.check_output(["/usr/sbin/lsof", "-ti", f"tcp:{port}"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                if pid not in {my_pid, parent_pid} and pid > 1:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
    except Exception:
        pass
    time.sleep(0.35)
    return True


def run_server(mode: str = "host", host: str = "0.0.0.0", port: int = 19765, token: str = "") -> None:
    state = BridgeState(mode=mode, port=port, token=token)
    try:
        httpd = ReuseThreadingHTTPServer((host, port), BridgeRequestHandler)
    except OSError:
        if not _reclaim_port_or_exit_if_healthy(port):
            return
        httpd = ReuseThreadingHTTPServer((host, port), BridgeRequestHandler)
    httpd.bridge_state = state  # type: ignore[attr-defined]

    if mode == "host":
        start_udp_discovery_responder(
            lambda: {
                "hostname": os.uname().nodename,
                "port": port,
                "has_accounts": state.auth.has_accounts(),
                "auth_required": state.auth.is_auth_required(),
                "network": detect_network_addresses(),
            }
        )

    nets = detect_network_addresses()
    for _msg in (
        "=" * 68,
        f"HS Premiere Bridge Fluid Daemon v{DAEMON_VERSION} 시작됨 (모드: {mode.upper()})",
        f"   • 로컬 주소       : http://127.0.0.1:{port}",
        *[f"   • Tailscale P2P   : http://{tip}:{port}" for tip in nets["tailscale_ips"]],
        *[f"   • 내부망(LAN)     : http://{lip}:{port}" for lip in nets["lan_ips"]],
        "=" * 68,
    ):
        try:
            print(_msg, flush=True)
        except OSError:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        state.virtual_drive.unmount()
        httpd.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="HS Premiere Bridge Fluid v3.0 Server")
    parser.add_argument("--mode", choices=["host", "remote"], default="host")
    parser.add_argument("--bind", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token", default=os.environ.get("HS_BRIDGE_TOKEN", ""))
    parser.add_argument("--workspace", default=None)  # 하위 CLI 인자 호환 유지
    args = parser.parse_args()

    bind_addr = args.bind or ("0.0.0.0" if args.mode == "host" else "127.0.0.1")
    port = args.port or (19765 if args.mode == "host" else 19766)
    run_server(mode=args.mode, host=bind_addr, port=port, token=args.token)


if __name__ == "__main__":
    main()
