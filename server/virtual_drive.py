#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge v3.1.0 — Rock-Solid Bidirectional Finder Virtual Drive & Fluid Stream Client (`virtual_drive.py`)

핵심 안정화 아키텍처 (v3.1.0):
1) 파일 크기 불변성 보장 (Zero-Oscillation VirtualNode Invariant):
   - 한 번 확정된 영상(`virtual_size`) 및 `.prproj` 크기가 디렉토리 캐시 갱신 시 원본 크기로 되돌아가지 않도록 영구 고정하여
     macOS 커널 Unified Buffer Cache(`ubc_setsize`) 초기화 및 오디오 트랙 EOF 절단을 원천 차단.
   - `READDIRPLUS`에서 아직 크기가 확정되지 않은 대용량 영상은 RFC 1813 표준 `attributes_follow=False`로 응답해
     실제 접근(`LOOKUP`) 시점에만 정확한 가상 크기를 최초 1회 등록.
2) HTTP/1.1 Keep-Alive 영구 커넥션 풀(`HostKeepAlivePool`) + 전 계층 Singleflight 중복 요청 병합:
   - 매 요청마다 TCP/TLS 핸드셰이크를 반복하던 문제를 제거하고 `TCP_NODELAY` 소켓 풀을 재사용.
   - macOS 커널 미리읽기 스레드 8~16개가 동일 `.wav`/`.pek`/헤더/플랜 블록을 동시 요청해도 단 1회 네트워크 전송으로 병합.
3) 순차 재생 감지형 스마트 프리페치 (Sequential-Only Smart Prefetch):
   - 파인더 아이콘이나 Premiere 빈 썸네일용 1프레임 단독 탐색 시에는 불필요한 `+4 GOP` 백그라운드 인코딩을 차단하고,
     실제 타임라인 연속 재생(`GOP k -> GOP k+1`)이 감지될 때만 선행 프리페치를 가동해 호스트 부하를 1/6로 절감.
4) 이중 우선순위 스레드 풀(`_meta_pool` / `_io_pool`) + 하드 인터럽트 마운트(`intr`, No `soft`) + Spotlight 인덱싱 원천 차단:
   - 대용량 영상/오디오 읽기가 몰려도 파인더 탐색(`GETATTR`/`LOOKUP`/`READDIR`)은 전용 고속 메타데이터 풀에서 즉시 응답.
   - `/.metadata_never_index` 가상 파일을 기본 노출해 macOS Spotlight가 원격 NAS 전체를 백그라운드 크롤링하는 현상을 차단.
   - macOS `._*` AppleDouble 메타파일 쓰기는 로컬 메모리에서만 처리해 호스트 NAS 오염과 불필요한 WAN 왕복을 제거.
"""

import base64
import bisect
import collections
import concurrent.futures
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import xml.sax.saxutils as saxutils
import zlib
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from fluid_stream_server import (
    FLUID_WAV_MIN_BYTES,
    FULL_GOP_SLOT_BYTES,
    FluidHardwareWorker,
    GOP_FRAMES,
    IDR_SLOT_BYTES,
    P_SLOT_BYTES,
    PASSTHROUGH_MAX_BYTES,
    STREAMABLE_EXTENSIONS,
    build_synthetic_probe_hsgp_packet,
    extract_prproj_active_cut_inpoints,
    unpack_and_pad_gop_packet,
)
from peak_cache_bridge import PEAK_CAPABLE_EXTENSIONS, RemotePeakLinker, VIRTUAL_PEK_NAME_RE

# ==================== ONC-RPC / MOUNTv3 / NFSv3 프로토콜 상수 ====================

RPC_CALL = 0
RPC_REPLY = 1
MSG_ACCEPTED = 0
SUCCESS = 0
PROG_UNAVAIL = 1
PROC_UNAVAIL = 3

MOUNT_PROG = 100005
MOUNT_VERS = 3
MNTPROC_NULL = 0
MNTPROC_MNT = 1
MNTPROC_UMNT = 3

NFS_PROG = 100003
NFS_VERS = 3
NFSPROC3_NULL = 0
NFSPROC3_GETATTR = 1
NFSPROC3_SETATTR = 2
NFSPROC3_LOOKUP = 3
NFSPROC3_ACCESS = 4
NFSPROC3_READ = 6
NFSPROC3_WRITE = 7
NFSPROC3_CREATE = 8
NFSPROC3_MKDIR = 9
NFSPROC3_REMOVE = 12
NFSPROC3_RENAME = 14
NFSPROC3_READDIR = 16
NFSPROC3_READDIRPLUS = 17
NFSPROC3_FSSTAT = 18
NFSPROC3_FSINFO = 19
NFSPROC3_PATHCONF = 20
NFSPROC3_COMMIT = 21

NFS3_OK = 0
NFS3ERR_PERM = 1
NFS3ERR_NOENT = 2
NFS3ERR_IO = 5
NFS3ERR_ACCES = 13
NFS3ERR_EXIST = 17
NFS3ERR_NOTDIR = 20
NFS3ERR_ISDIR = 21
NFS3ERR_INVAL = 22
NFS3ERR_ROFS = 30
NFS3ERR_STALE = 70
NFS3ERR_NOTSUPP = 10004

NF3REG = 1
NF3DIR = 2

RAW_BLOCK_SIZE = 256 * 1024  # 256KB 초저지연 블록
AUX_BLOCK_SIZE = 1024 * 1024  # 1MB 순수 오디오 연속 블록 (MP4 AAC 기준 약 65초 분량 오디오를 단 1회 요청으로 수신!)
DISK_CACHE_MAX_BYTES = 16 * 1024 * 1024 * 1024  # 16GB 로컬 SSD 캐시
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024  # 8MB 쓰기 업로드 청크
FLUID_PREFETCH_AHEAD_GOPS = 4  # 연속 재생 확정 시 +2.0초(4 GOP) 선행 프리페치
DIR_CACHE_TTL_SEC = 45.0  # 로컬 쓰기 시 즉시 갱신되므로 45초 캐시로 파인더 반응속도 극대화

BRIDGE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) HSPremiereBridgeFluid/3.2"

SYNTHETIC_INDEX_BLOCKERS = {
    ".metadata_never_index",
    ".com.apple.timemachine.donotpresent",
}
MACOS_JUNK_PREFIXES = (".Spotlight-", ".Trashes", ".fseventsd", ".TemporaryItems")
MACOS_JUNK_NAMES = {
    ".DS_Store",
    ".localized",
    "Icon\r",
}
AUDIO_PREFETCH_EXTENSIONS = {".wav", ".aif", ".aiff", ".mp3", ".m4a", ".aac", ".flac"}

PREMIERE_MAJOR_TO_XML_VER: Dict[int, int] = {
    12: 35,
    13: 36,
    14: 38,
    15: 39,
    22: 40,
    23: 41,
    24: 42,
    25: 43,
    26: 44,
}


# ==================== 동시 중복 요청 병합기 (Singleflight) & HTTP/1.1 Keep-Alive 풀 ====================


class SingleflightGroup:
    """동일 키에 대한 수십 개의 동시 커널 요청을 단 1회의 실행으로 병합해 중복 WAN 다운로드를 100% 차단한다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: Dict[str, List[Any]] = {}  # key -> [Event, result, exc]

    def do(self, key: str, fn: Callable[[], Any]) -> Any:
        with self._lock:
            existing = self._calls.get(key)
            if existing is not None:
                ev = existing[0]
                leader = False
            else:
                ev = threading.Event()
                existing = [ev, None, None]
                self._calls[key] = existing
                leader = True

        if not leader:
            ev.wait(timeout=48.0)
            if existing[2] is not None:
                raise existing[2]
            return existing[1]

        try:
            res = fn()
            existing[1] = res
            return res
        except BaseException as exc:
            existing[2] = exc
            raise
        finally:
            with self._lock:
                self._calls.pop(key, None)
            ev.set()


class HostKeepAlivePool:
    """호스트 맥과의 TCP/TLS 소켓을 영구 재사용(HTTP/1.1 Keep-Alive + TCP_NODELAY)하는 스레드 안전 커넥션 풀."""

    def __init__(self, max_per_origin: int = 28) -> None:
        self.max_per_origin = max_per_origin
        self._lock = threading.Lock()
        self._pools: Dict[Tuple[str, str, int], Deque[http.client.HTTPConnection]] = {}
        cafile = "/etc/ssl/cert.pem"
        self._ssl_ctx = ssl.create_default_context(cafile=cafile) if os.path.isfile(cafile) else ssl.create_default_context()

    def close_all(self) -> None:
        with self._lock:
            queues = list(self._pools.values())
            self._pools.clear()
        for q in queues:
            while q:
                conn = q.popleft()
                try:
                    conn.close()
                except Exception:
                    pass

    def _checkout(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        with self._lock:
            q = self._pools.get(key)
            while q:
                conn = q.pop()
                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.settimeout(timeout)
                        return conn
                    except OSError:
                        try:
                            conn.close()
                        except Exception:
                            pass
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn

    def _checkin(self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection) -> None:
        if getattr(conn, "sock", None) is None:
            return
        key = (scheme, host, port)
        with self._lock:
            q = self._pools.setdefault(key, collections.deque())
            if len(q) < self.max_per_origin:
                q.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass

    def request(
        self,
        base_url: str,
        route: str,
        method: str = "GET",
        token: str = "",
        body: Optional[bytes] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 25.0,
    ) -> Tuple[int, Dict[str, str], bytes]:
        if not base_url:
            raise IOError("호스트 연결 주소가 비어 있습니다.")
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")
        full_path = f"{base_path}{route}" if route.startswith("/") else f"{base_path}/{route}"

        headers: Dict[str, str] = {
            "User-Agent": BRIDGE_UA,
            "Connection": "keep-alive",
        }
        if token:
            headers["X-Bridge-Token"] = token
        if body is not None:
            headers["Content-Length"] = str(len(body))
            if "Content-Type" not in (extra_headers or {}):
                headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)

        last_exc: Optional[BaseException] = None
        for attempt in (0, 1):
            conn: Optional[http.client.HTTPConnection] = None
            try:
                conn = self._checkout(scheme, host, port, timeout)
                conn.request(method, full_path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                conn_hdr = resp_headers.get("connection", "").lower()
                if conn_hdr == "close" or resp.will_close:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    self._checkin(scheme, host, port, conn)

                if status in (401, 403):
                    msg = f"호스트 접근 권한 없음 (HTTP {status})"
                    try:
                        msg = json.loads(raw.decode("utf-8")).get("error") or msg
                    except Exception:
                        pass
                    raise PermissionError(msg)
                if status == 404:
                    msg = f"호스트 경로 없음: {route}"
                    try:
                        msg = json.loads(raw.decode("utf-8")).get("error") or msg
                    except Exception:
                        pass
                    raise FileNotFoundError(msg)
                if status >= 400:
                    msg = f"호스트 오류 (HTTP {status})"
                    try:
                        msg = json.loads(raw.decode("utf-8")).get("error") or msg
                    except Exception:
                        pass
                    raise IOError(msg)
                return status, resp_headers, raw
            except (PermissionError, FileNotFoundError):
                raise
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                last_exc = exc
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if attempt == 0:
                    continue
        raise IOError(f"호스트 통신 오류: {last_exc}")


# ==================== Premiere .prproj 투명 경로 변환 ====================


def detect_local_premiere_major() -> Optional[int]:
    apps_dir = Path("/Applications")
    best: Optional[int] = None
    if not apps_dir.is_dir():
        return None
    year_map = {2018: 12, 2019: 13, 2020: 14, 2021: 15, 2022: 22, 2023: 23, 2024: 24, 2025: 25, 2026: 26}
    for entry in apps_dir.glob("Adobe Premiere Pro*"):
        m = re.search(r"(20\d{2})", entry.name)
        if m:
            maj = year_map.get(int(m.group(1)))
            if maj and (best is None or maj > best):
                best = maj
    return best


def is_temp_adobe_cache(p: str) -> bool:
    low = p.lower()
    return (
        ".prv/" in low
        or "adobe premiere pro video previews" in low
        or "adobe premiere pro audio previews" in low
        or "media cache files" in low
        or ".pek" in low
        or ".cfa" in low
    )


def detect_active_volume_mirrors_for_mount(mount_point: Path) -> Set[str]:
    """
    리모트 맥북의 `/Volumes/<볼륨명>`이 가상 드라이브(`mount_point/Volumes/<볼륨명>`)로 심볼릭 미러링되어 있는지 감지.
    미러가 켜진 볼륨은 `.prproj`를 열 때도 `/Volumes/NAS/...` 호스트 네이티브 경로 원형 그대로 유지하여
    리모트 Premiere Pro 내부 File Path 컬럼까지 호스트와 100% 동일한 네이티브 경로로 동작하게 한다.
    """
    active: Set[str] = set()
    vol_dir = mount_point / "Volumes"
    try:
        if not os.path.isdir("/Volumes"):
            return active
        mp_str = str(mount_point).rstrip("/")
        for entry in os.listdir("/Volumes"):
            if entry.startswith("."):
                continue
            lv = f"/Volumes/{entry}"
            if os.path.islink(lv):
                try:
                    target = os.readlink(lv)
                    expected = f"{mp_str}/Volumes/{entry}"
                    if target.rstrip("/") == expected.rstrip("/") or os.path.realpath(lv) == os.path.realpath(str(vol_dir / entry)):
                        active.add(f"/Volumes/{entry}")
                except OSError:
                    continue
    except OSError:
        pass
    return active


def compute_deterministic_prproj_virtual_size(orig_size: int) -> int:
    """
    .prproj 파일의 디렉토리 조회(list_dir / LOOKUP / GETATTR) 시 원격 다운로드·압축해제를 단 1바이트도 수행하지 않고
    0.00ms 만에 고정 가상 크기를 확정한다. (Auto-Save 폴더 내 900+개 백업 .prproj 스캔 시 발생하던 메타데이터 교착 원천 제거)
    실제 파일 열기(READ) 시에만 RFC 1952 GZIP FCOMMENT 헤더 패딩으로 이 가상 크기와 1바이트 오차 없이 일치시킨다.
    """
    if orig_size <= 0:
        return 0
    return int(orig_size) * 2 + 524288


def pad_prproj_bytes_to_target_size(data: bytes, target_size: int) -> bytes:
    """변환된 .prproj 바이트(GZIP 또는 평문 XML)를 RFC 1952 표준 FCOMMENT 헤더 패딩으로 target_size에 정확히 맞춘다."""
    if target_size <= 0 or len(data) == target_size:
        return data
    is_gz = len(data) >= 18 and data[:3] == b"\x1f\x8b\x08"
    if is_gz:
        if len(data) > target_size - 2 or (data[3] & 0x1F) != 0:
            try:
                raw_xml = gzip.decompress(data)
                data = gzip.compress(raw_xml, compresslevel=6)
            except Exception:
                return data[:target_size] if len(data) > target_size else (data + (b"\x00" * (target_size - len(data))))
        if len(data) < target_size and (data[3] & 0x1F) == 0:
            pad_len = target_size - len(data)
            return data[:3] + bytes([data[3] | 0x10]) + data[4:10] + (b"#" * (pad_len - 1)) + b"\x00" + data[10:]
        if len(data) == target_size:
            return data
    if len(data) < target_size:
        return data + (b" " * (target_size - len(data)))
    return data


def extract_prproj_all_host_paths(raw_bytes: bytes) -> List[str]:
    """열려는 .prproj 내부에서 참조하는 모든 고유 호스트 에셋 경로(영상·오디오·이미지·그래픽 등 전체)를 추출한다."""
    is_gz = raw_bytes[:2] == b"\x1f\x8b"
    try:
        xml_bytes = gzip.decompress(raw_bytes) if is_gz else raw_bytes
        xml_text = xml_bytes.decode("utf-8", errors="surrogateescape")
    except Exception:
        return []
    found: List[str] = []
    seen: Set[str] = set()
    for m in re.finditer(r"<(?:ActualMediaFilePath|FilePath)>([^<\r\n]+)</(?:ActualMediaFilePath|FilePath)>", xml_text):
        val = saxutils.unescape(m.group(1).strip())
        if not val or is_temp_adobe_cache(val):
            continue
        if val.startswith("/Volumes/") or val.startswith("/Users/"):
            norm_v = unicodedata.normalize("NFC", val)
            if norm_v not in seen:
                seen.add(norm_v)
                found.append(norm_v)
    return found


def extract_prproj_media_host_paths(raw_bytes: bytes) -> List[str]:
    """열려는 .prproj 내부에서 참조하는 모든 오디오·영상 호스트 절대 경로(/Volumes/..., /Users/...)를 추출한다."""
    return [p for p in extract_prproj_all_host_paths(raw_bytes) if Path(p).suffix.lower() in PEAK_CAPABLE_EXTENSIONS]


def translate_prproj_bytes_on_read(
    raw_bytes: bytes,
    mount_point: Path,
    target_premiere_major: Optional[int] = None,
    target_virtual_size: int = 0,
) -> bytes:
    """
    마운트 드라이브에서 .prproj 를 열 때:
    - [동일 경로(/Volumes) 미러]가 켜진 볼륨(예: /Volumes/NAS/...)은 호스트 네이티브 경로 1:1 원형 그대로 유지!
    - 미러가 없거나 /Users/... 경로인 경우에만 마운트 경로로 실시간 자동 매핑.
    """
    is_gz = raw_bytes[:2] == b"\x1f\x8b"
    try:
        xml_bytes = gzip.decompress(raw_bytes) if is_gz else raw_bytes
        xml_text = xml_bytes.decode("utf-8", errors="surrogateescape")
    except Exception:
        return pad_prproj_bytes_to_target_size(raw_bytes, target_virtual_size) if target_virtual_size > 0 else raw_bytes

    mp_prefix = str(mount_point).rstrip("/")
    mirrored_vols = detect_active_volume_mirrors_for_mount(mount_point)
    tag_re = re.compile(r"<(ActualMediaFilePath|FilePath|MediaFileHistory0)>([^<\r\n]+)</\1>")

    def _map_tag(m: re.Match) -> str:
        tag, val = m.group(1), m.group(2)
        if is_temp_adobe_cache(val) or val.startswith(mp_prefix + "/"):
            return m.group(0)
        for mv in mirrored_vols:
            if val == mv or val.startswith(mv + "/"):
                return m.group(0)
        if val.startswith("/Volumes/") or val.startswith("/Users/"):
            return f"<{tag}>{mp_prefix}{val}</{tag}>"
        return m.group(0)

    new_xml = tag_re.sub(_map_tag, xml_text)

    if target_premiere_major is not None and target_premiere_major in PREMIERE_MAJOR_TO_XML_VER:
        target_ver = PREMIERE_MAJOR_TO_XML_VER[target_premiere_major]
        m_ver = re.search(r'(<PremiereData\b[^>]*\bVersion=")(\d+)(")', new_xml)
        if m_ver and int(m_ver.group(2)) > target_ver:
            new_xml = new_xml[: m_ver.start()] + f"{m_ver.group(1)}{target_ver}{m_ver.group(3)}" + new_xml[m_ver.end() :]

    out = new_xml.encode("utf-8", errors="surrogateescape")
    comp = gzip.compress(out, compresslevel=1) if is_gz else out
    if target_virtual_size > 0:
        return pad_prproj_bytes_to_target_size(comp, target_virtual_size)
    return comp


def restore_prproj_bytes_on_write(raw_bytes: bytes, mount_point: Path) -> bytes:
    """Premiere Pro 에서 Cmd+S 로 .prproj 를 저장할 때 가상 마운트 접두사를 걷어내 호스트 원본 경로(/Volumes/..., /Users/...)로 100% 복원."""
    is_gz = raw_bytes[:2] == b"\x1f\x8b"
    try:
        xml_bytes = gzip.decompress(raw_bytes) if is_gz else raw_bytes
        xml_text = xml_bytes.decode("utf-8", errors="surrogateescape")
    except Exception:
        return raw_bytes

    prefixes: List[str] = []
    mp_str = str(mount_point).rstrip("/")
    if mp_str:
        prefixes.append(mp_str)
        try:
            res_str = str(mount_point.resolve()).rstrip("/")
            if res_str and res_str != mp_str:
                prefixes.append(res_str)
        except OSError:
            pass

    tag_re = re.compile(r"<(ActualMediaFilePath|FilePath|MediaFileHistory0)>([^<\r\n]+)</\1>")

    def _unmap_tag(m: re.Match) -> str:
        tag, val = m.group(1), m.group(2)
        for pfx in prefixes:
            if val.startswith(pfx + "/"):
                return f"<{tag}>{val[len(pfx):]}</{tag}>"
        m_gen = re.match(r"^.+?/HS_HostDrive/[^/]+(/(?:Volumes|Users)/.+)$", val)
        if m_gen:
            return f"<{tag}>{m_gen.group(1)}</{tag}>"
        return m.group(0)

    restored_xml = tag_re.sub(_unmap_tag, xml_text)
    out = restored_xml.encode("utf-8", errors="surrogateescape")
    return gzip.compress(out, compresslevel=1) if is_gz else out


# ==================== XDR 직렬화 / 역직렬화 ====================


class XDRReader:
    def __init__(self, data: bytes, offset: int = 0):
        self.data = data
        self.pos = offset

    def unpack_uint(self) -> int:
        val = struct.unpack(">I", self.data[self.pos : self.pos + 4])[0]
        self.pos += 4
        return val

    def unpack_uint64(self) -> int:
        val = struct.unpack(">Q", self.data[self.pos : self.pos + 8])[0]
        self.pos += 8
        return val

    def unpack_opaque(self) -> bytes:
        length = self.unpack_uint()
        raw = self.data[self.pos : self.pos + length]
        pad = (4 - (length % 4)) % 4
        self.pos += length + pad
        return raw

    def unpack_string(self) -> str:
        return self.unpack_opaque().decode("utf-8", errors="surrogateescape")

    def skip_sattr3(self) -> Optional[int]:
        new_size: Optional[int] = None
        if self.unpack_uint():
            self.unpack_uint()
        if self.unpack_uint():
            self.unpack_uint()
        if self.unpack_uint():
            self.unpack_uint()
        if self.unpack_uint():
            new_size = self.unpack_uint64()
        atime_how = self.unpack_uint()
        if atime_how == 2:
            self.unpack_uint()
            self.unpack_uint()
        mtime_how = self.unpack_uint()
        if mtime_how == 2:
            self.unpack_uint()
            self.unpack_uint()
        return new_size


class XDRWriter:
    def __init__(self) -> None:
        self.parts: List[bytes] = []

    def pack_uint(self, val: int) -> None:
        self.parts.append(struct.pack(">I", val & 0xFFFFFFFF))

    def pack_bool(self, val: bool) -> None:
        self.parts.append(b"\x00\x00\x00\x01" if val else b"\x00\x00\x00\x00")

    def pack_uint64(self, val: int) -> None:
        self.parts.append(struct.pack(">Q", val & 0xFFFFFFFFFFFFFFFF))

    def pack_opaque(self, raw: bytes) -> None:
        length = len(raw)
        pad = (4 - (length % 4)) % 4
        self.parts.append(struct.pack(">I", length))
        self.parts.append(raw)
        if pad:
            self.parts.append(b"\x00" * pad)

    def pack_fixed(self, raw: bytes) -> None:
        self.parts.append(raw)

    def pack_string(self, s: str) -> None:
        self.pack_opaque(s.encode("utf-8", errors="surrogateescape"))

    def getvalue(self) -> bytes:
        return b"".join(self.parts)


# ==================== 리모트 로컬 Fluid GOP & 블록 캐시 (전 계층 Singleflight + 순차 재생 전용 프리페치) ====================


class RemoteFluidCache:
    def __init__(self, cache_dir: Path, http_pool: HostKeepAlivePool):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir = cache_dir.parent / "write_staging"
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.http_pool = http_pool
        self.sf = SingleflightGroup()

        self.lock = threading.Lock()
        self.ram_gops: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        self.ram_blocks: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        self.ram_audio_segs: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        self.plan_cache: Dict[str, Dict[str, Any]] = {}
        self.wav_plan_cache: Dict[str, Dict[str, Any]] = {}
        self.header_cache: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        # (sig, gop_idx) -> (expire_ts, padded_gop_bytes) — 리링크 끝단(EOF) 잘림 검증 전용 단기 RAM 캐시(디스크 미오염)
        self.ephemeral_tail_probes: "collections.OrderedDict[Tuple[str, int], Tuple[float, bytes]]" = collections.OrderedDict()
        # NFC(host_path) -> 정렬된 타임라인 실제 편집 컷 시작 시각(초) 목록 (컷 전환 첫 GOP의 고우선순위 play QoS 분류용)
        self.known_cut_secs_by_file: Dict[str, List[float]] = {}

        # 리모트 로컬 AudioToolbox AAC->PCM 고속 디코더 워커 풀 (16초 오디오 4ms 복원)
        self._audio_dec_workers: List[FluidHardwareWorker] = []
        self._adec_rr = 0
        eng_bin = self._locate_local_engine_bin()
        if eng_bin is not None:
            self._audio_dec_workers = [FluidHardwareWorker(eng_bin) for _ in range(4)]

        # host_path -> (last_gop, gen_id, sequential_streak)
        self.seek_gen_by_file: Dict[str, Tuple[int, int, int]] = {}
        # 파일별 단일 순차 GOP 프리페치 체인 (역순 도착으로 인한 AVAssetReader 역방향 시크 100% 원천 차단!)
        self.pf_video_targets: Dict[str, Tuple[int, int, int]] = {}  # host_path -> (next_gop, max_gop, gen_id)
        self.pf_video_active: set = set()
        # host_path -> last_audio_block_idx / audio timing state
        self.audio_seq_by_file: Dict[str, Any] = {}
        self.prefetch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="fluid_pf")

        self.quality_policy: str = "auto"
        self.last_host_tier: str = "high"
        self.last_encode_ms: float = 0.0
        self.cache_hits: int = 0
        self.network_gops: int = 0
        self.network_bytes: int = 0

    def _locate_local_engine_bin(self) -> Optional[Path]:
        base = Path(__file__).resolve().parent.parent
        cands = [
            base / "dist" / "HS Premiere Bridge.app" / "Contents" / "Resources" / "payload" / "bin" / "HSPremiereFluidEngine",
            Path("/Applications/HS Premiere Bridge.app/Contents/Resources/payload/bin/HSPremiereFluidEngine"),
            base / "bin" / "HSPremiereFluidEngine",
            Path.home() / ".hs_premiere_remote_bridge" / "bin" / "HSPremiereFluidEngine",
        ]
        valid = [c for c in cands if c.is_file() and os.access(c, os.X_OK)]
        if not valid:
            return None
        return max(valid, key=lambda p: p.stat().st_mtime)

    def _decode_m4a_to_pcm_bytes(
        self,
        m4a_file: Path,
        channels: int,
        sample_rate: int,
        sample_fmt: str,
        frames: int,
    ) -> bytes:
        if not self._audio_dec_workers:
            raise RuntimeError("Local HSPremiereFluidEngine audio decoder unavailable")
        with self.lock:
            w = self._audio_dec_workers[self._adec_rr % len(self._audio_dec_workers)]
            self._adec_rr += 1
        tmp_pcm = self.staging_dir / f".dec_{m4a_file.stem}_{threading.get_ident()}.pcm"
        try:
            res = w.request(
                {
                    "cmd": "audio_dec",
                    "in_m4a": str(m4a_file),
                    "out_pcm": str(tmp_pcm),
                    "channels": int(channels),
                    "sample_rate": int(sample_rate),
                    "sample_fmt": str(sample_fmt),
                    "frames": int(frames),
                }
            )
            if not res.get("ok") or not tmp_pcm.is_file():
                raise RuntimeError(res.get("error") or "Local Fluid audio decode failed")
            return tmp_pcm.read_bytes()
        finally:
            tmp_pcm.unlink(missing_ok=True)

    def clear(self) -> None:
        with self.lock:
            self.ram_gops.clear()
            self.ram_blocks.clear()
            self.ram_audio_segs.clear()
            self.plan_cache.clear()
            self.wav_plan_cache.clear()
            self.header_cache.clear()
            self.ephemeral_tail_probes.clear()
            self.known_cut_secs_by_file.clear()
            self.seek_gen_by_file.clear()
            self.pf_video_targets.clear()
            self.pf_video_active.clear()
            self.audio_seq_by_file.clear()
            self.cache_hits = 0
            self.network_gops = 0
            self.network_bytes = 0
        for sub in self.cache_dir.glob("*"):
            if sub.is_dir():
                shutil.rmtree(sub, ignore_errors=True)
            else:
                sub.unlink(missing_ok=True)

    def register_timeline_cut_inpoints(self, cuts: List[Tuple[str, float]]) -> None:
        if not cuts:
            return
        grouped: Dict[str, List[float]] = {}
        for fp, sec in cuts:
            nfp = unicodedata.normalize("NFC", fp)
            grouped.setdefault(nfp, []).append(max(0.0, float(sec)))
        for k in grouped:
            grouped[k].sort()
        with self.lock:
            self.known_cut_secs_by_file = grouped

    def is_known_timeline_cut_gop(self, host_path: str, plan: Dict[str, Any], gop_idx: int) -> bool:
        nfp = unicodedata.normalize("NFC", host_path)
        with self.lock:
            secs = self.known_cut_secs_by_file.get(nfp)
        if not secs:
            return False
        fps = max(1.0, float(plan.get("fps") or 29.97002997))
        gop_sec = (gop_idx * GOP_FRAMES) / fps
        pos = bisect.bisect_left(secs, gop_sec)
        if pos < len(secs) and abs(secs[pos] - gop_sec) <= 2.1:
            return True
        if pos > 0 and abs(secs[pos - 1] - gop_sec) <= 2.1:
            return True
        return False

    def get_metrics(self) -> Dict[str, Any]:
        disk_bytes = 0
        disk_files = 0
        try:
            for root, _, files in os.walk(self.cache_dir):
                for fn in files:
                    if not fn.startswith("."):
                        try:
                            disk_bytes += (Path(root) / fn).stat().st_size
                            disk_files += 1
                        except OSError:
                            pass
        except OSError:
            pass
        with self.lock:
            return {
                "quality_policy": self.quality_policy,
                "last_host_tier": self.last_host_tier,
                "last_encode_ms": round(self.last_encode_ms, 1),
                "disk_cache_bytes": disk_bytes,
                "disk_cache_items": disk_files,
                "cache_hits": self.cache_hits,
                "network_gops": self.network_gops,
                "network_bytes": self.network_bytes,
            }

    def _file_sig(self, host_url: str, host_path: str, orig_size: int, mtime: int) -> str:
        raw = f"{host_url.rstrip('/')}|{host_path}|{orig_size}|{mtime}".encode("utf-8", errors="surrogateescape")
        return hashlib.sha1(raw).hexdigest()[:20]

    def _disk_item_path(self, key: str, ext: str) -> Path:
        sub = self.cache_dir / key[:2]
        sub.mkdir(parents=True, exist_ok=True)
        return sub / f"{key}.{ext}"

    def ingest_preloaded_video_plan(
        self,
        host_url: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        plan: Dict[str, Any],
        save_disk: bool = True,
    ) -> None:
        if not host_url or not host_path or not plan:
            return
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            self.plan_cache[sig] = plan
        if save_disk:
            pfile = self._disk_item_path(f"plan_{sig}", "json")
            if not pfile.is_file():
                tmp = pfile.parent / f".tmp_{pfile.name}_{threading.get_ident()}"
                try:
                    tmp.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(pfile)
                except OSError:
                    tmp.unlink(missing_ok=True)

    def ingest_preloaded_video_header(
        self,
        host_url: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        raw_hdr: bytes,
        save_disk: bool = True,
    ) -> None:
        if not host_url or not host_path or not raw_hdr:
            return
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            self.header_cache[sig] = raw_hdr
            while len(self.header_cache) > 360:
                self.header_cache.popitem(last=False)
        if save_disk:
            hfile = self._disk_item_path(f"hdr_{sig}", "bin")
            if not hfile.is_file():
                tmp = hfile.parent / f".tmp_{hfile.name}_{threading.get_ident()}"
                try:
                    tmp.write_bytes(raw_hdr)
                    tmp.replace(hfile)
                except OSError:
                    tmp.unlink(missing_ok=True)

    def has_local_video_header(self, host_url: str, host_path: str, orig_size: int, mtime: int) -> bool:
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            if sig in self.header_cache:
                return True
        return self._disk_item_path(f"hdr_{sig}", "bin").is_file()

    def ingest_preloaded_wav_plan(
        self,
        host_url: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        plan: Dict[str, Any],
    ) -> None:
        if not host_url or not host_path or not plan:
            return
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        enriched = dict(plan)
        enriched["_hdr_bytes"] = base64.b64decode(enriched["header_b64"]) if enriched.get("header_b64") else b""
        enriched["_tail_bytes"] = base64.b64decode(enriched["tail_b64"]) if enriched.get("tail_b64") is not None else None
        with self.lock:
            self.wav_plan_cache[sig] = enriched
        pfile = self._disk_item_path(f"wavplan_{sig}", "json")
        if not pfile.is_file():
            tmp = pfile.parent / f".tmp_{pfile.name}_{threading.get_ident()}"
            try:
                tmp.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                tmp.replace(pfile)
            except OSError:
                tmp.unlink(missing_ok=True)

    def is_gop_cached_locally(self, host_url: str, host_path: str, orig_size: int, mtime: int, gop_idx: int) -> bool:
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        gkey = f"gop_{sig}_{gop_idx:06d}"
        with self.lock:
            if gkey in self.ram_gops:
                return True
        return self._disk_item_path(gkey, "hsgp").is_file()

    def _build_or_get_tail_probe_gop(self, sig: str, plan: Dict[str, Any], gop_idx: int) -> Optional[bytes]:
        pidr = str(plan.get("probe_idr_b64") or "")
        pp = str(plan.get("probe_p_b64") or "")
        if not pidr:
            return None
        now = time.time()
        key = (sig, gop_idx)
        with self.lock:
            hit = self.ephemeral_tail_probes.get(key)
            if hit is not None and hit[0] > now:
                self.ephemeral_tail_probes.move_to_end(key)
                self.cache_hits += 1
                return hit[1]
        start_frame = gop_idx * GOP_FRAMES
        expected_frames = min(GOP_FRAMES, int(plan["total_frames"]) - start_frame)
        if expected_frames <= 0:
            return None
        try:
            syn_pkt = build_synthetic_probe_hsgp_packet(pidr, pp, expected_frames)
            padded = unpack_and_pad_gop_packet(syn_pkt, expected_frames)
            with self.lock:
                self.ephemeral_tail_probes[key] = (now + 25.0, padded)
                while len(self.ephemeral_tail_probes) > 24:
                    self.ephemeral_tail_probes.popitem(last=False)
                self.cache_hits += 1
            return padded
        except Exception:
            return None

    def peek_cached_video_plan(
        self, host_url: str, host_path: str, orig_size: int, mtime: int
    ) -> Optional[Dict[str, Any]]:
        """네트워크 호출 없이 로컬 RAM 또는 로컬 SSD 캐시에 이미 저장된 영상 플랜이 있으면 즉시 반환한다."""
        if not host_url or not host_path:
            return None
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            hit = self.plan_cache.get(sig)
            if hit is not None:
                return hit
        pfile = self._disk_item_path(f"plan_{sig}", "json")
        if pfile.is_file():
            try:
                plan = json.loads(pfile.read_text(encoding="utf-8"))
                with self.lock:
                    self.plan_cache[sig] = plan
                return plan
            except Exception:
                return None
        return None

    def get_video_plan(self, host_url: str, token: str, host_path: str, orig_size: int, mtime: int) -> Dict[str, Any]:
        cached = self.peek_cached_video_plan(host_url, host_path, orig_size, mtime)
        if cached is not None:
            return cached

        sig = self._file_sig(host_url, host_path, orig_size, mtime)

        def _load() -> Dict[str, Any]:
            again = self.peek_cached_video_plan(host_url, host_path, orig_size, mtime)
            if again is not None:
                return again
            q = urllib.parse.urlencode({"path": host_path})
            _, _, raw = self.http_pool.request(host_url, f"/api/fluid/plan?{q}", token=token, timeout=18.0)
            plan = json.loads(raw.decode("utf-8"))
            pfile = self._disk_item_path(f"plan_{sig}", "json")
            tmp = pfile.parent / f".tmp_{pfile.name}_{threading.get_ident()}"
            try:
                tmp.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                tmp.replace(pfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            with self.lock:
                self.plan_cache[sig] = plan
            return plan

        return self.sf.do(f"plan:{sig}", _load)

    def get_video_header(self, host_url: str, token: str, host_path: str, orig_size: int, mtime: int) -> bytes:
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            hit = self.header_cache.get(sig)
            if hit:
                self.header_cache.move_to_end(sig)
                return hit

        hfile = self._disk_item_path(f"hdr_{sig}", "bin")
        if hfile.is_file():
            try:
                raw = hfile.read_bytes()
                if raw:
                    with self.lock:
                        self.header_cache[sig] = raw
                        while len(self.header_cache) > 240:
                            self.header_cache.popitem(last=False)
                    return raw
            except OSError:
                pass

        def _load_hdr() -> bytes:
            with self.lock:
                hit2 = self.header_cache.get(sig)
                if hit2:
                    self.header_cache.move_to_end(sig)
                    return hit2
            if hfile.is_file():
                try:
                    raw2 = hfile.read_bytes()
                    if raw2:
                        with self.lock:
                            self.header_cache[sig] = raw2
                            while len(self.header_cache) > 240:
                                self.header_cache.popitem(last=False)
                        return raw2
                except OSError:
                    pass
            q = urllib.parse.urlencode({"path": host_path, "z": "1"})
            _, resp_hdrs, net_hdr = self.http_pool.request(host_url, f"/api/fluid/header?{q}", token=token, timeout=22.0)
            wire_len = len(net_hdr)
            if resp_hdrs.get("x-bridge-codec") == "zlib":
                raw_hdr = zlib.decompress(net_hdr)
            else:
                raw_hdr = net_hdr
            tmp = hfile.parent / f".tmp_{hfile.name}_{threading.get_ident()}"
            try:
                tmp.write_bytes(raw_hdr)
                tmp.replace(hfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            with self.lock:
                self.header_cache[sig] = raw_hdr
                while len(self.header_cache) > 240:
                    self.header_cache.popitem(last=False)
                self.network_bytes += wire_len
            return raw_hdr

        return self.sf.do(f"hdr:{sig}", _load_hdr)

    def _fetch_padded_gop(
        self,
        host_url: str,
        token: str,
        host_path: str,
        plan: Dict[str, Any],
        gop_idx: int,
        is_prefetch: bool = False,
        expected_gen: Optional[int] = None,
        allow_head_pair: bool = False,
        qos: str = "",
    ) -> bytes:
        if expected_gen is not None:
            with self.lock:
                cur_state = self.seek_gen_by_file.get(host_path)
                if cur_state and cur_state[1] != expected_gen:
                    return b""

        sig = self._file_sig(host_url, host_path, plan["orig_size"], plan["mtime"])
        gkey = f"gop_{sig}_{gop_idx:06d}"
        start_frame = gop_idx * GOP_FRAMES
        expected_frames = min(GOP_FRAMES, plan["total_frames"] - start_frame)

        with self.lock:
            ram_hit = self.ram_gops.get(gkey)
            if ram_hit is not None:
                self.ram_gops.move_to_end(gkey)
                self.cache_hits += 1
                return ram_hit

        dfile = self._disk_item_path(gkey, "hsgp")
        if dfile.is_file():
            try:
                pkt = dfile.read_bytes()
                padded = unpack_and_pad_gop_packet(pkt, expected_frames)
                with self.lock:
                    self.ram_gops[gkey] = padded
                    while len(self.ram_gops) > 240:
                        self.ram_gops.popitem(last=False)
                    self.cache_hits += 1
                return padded
            except Exception:
                dfile.unlink(missing_ok=True)

        want_pair = (
            allow_head_pair
            and gop_idx == 0
            and not is_prefetch
            and int(plan.get("num_gops") or 0) >= 2
            and not self.is_gop_cached_locally(host_url, host_path, plan["orig_size"], plan["mtime"], 1)
        )

        def _download_gop() -> bytes:
            with self.lock:
                hit2 = self.ram_gops.get(gkey)
                if hit2 is not None:
                    return hit2
            if dfile.is_file():
                try:
                    return unpack_and_pad_gop_packet(dfile.read_bytes(), expected_frames)
                except Exception:
                    dfile.unlink(missing_ok=True)

            eff_qos = qos if qos in ("play", "pf", "probe") else ("pf" if is_prefetch else "play")
            q_params = {
                "path": host_path,
                "gop": str(gop_idx),
                "policy": self.quality_policy,
                "pf": "1" if is_prefetch else "0",
                "qos": eff_qos,
            }
            if want_pair:
                q_params["pair"] = "1"
            q = urllib.parse.urlencode(q_params)
            _, resp_hdrs, raw_resp = self.http_pool.request(host_url, f"/api/fluid/gop?{q}", token=token, timeout=28.0)
            tier_hdr = resp_hdrs.get("x-fluid-tier") or ""
            ms_hdr = resp_hdrs.get("x-fluid-encode-ms") or ""

            pkt = raw_resp
            pkt1_opt: Optional[bytes] = None
            if len(raw_resp) >= 16 and raw_resp[:4] == b"HSG2":
                l0, l1 = struct.unpack(">II", raw_resp[4:12])
                if 12 + l0 + l1 <= len(raw_resp):
                    pkt = raw_resp[12 : 12 + l0]
                    pkt1_opt = raw_resp[12 + l0 : 12 + l0 + l1]

            padded = unpack_and_pad_gop_packet(pkt, expected_frames)
            tmp = dfile.parent / f".tmp_{dfile.name}_{threading.get_ident()}"
            try:
                tmp.write_bytes(pkt)
                tmp.replace(dfile)
            except OSError:
                tmp.unlink(missing_ok=True)

            padded1_opt: Optional[bytes] = None
            gkey1 = f"gop_{sig}_000001"
            if pkt1_opt:
                exp_f1 = min(GOP_FRAMES, int(plan["total_frames"]) - GOP_FRAMES)
                if exp_f1 > 0:
                    try:
                        padded1_opt = unpack_and_pad_gop_packet(pkt1_opt, exp_f1)
                        dfile1 = self._disk_item_path(gkey1, "hsgp")
                        tmp1 = dfile1.parent / f".tmp_{dfile1.name}_{threading.get_ident()}"
                        try:
                            tmp1.write_bytes(pkt1_opt)
                            tmp1.replace(dfile1)
                        except OSError:
                            tmp1.unlink(missing_ok=True)
                    except Exception:
                        padded1_opt = None

            with self.lock:
                if tier_hdr:
                    self.last_host_tier = tier_hdr
                if ms_hdr:
                    try:
                        self.last_encode_ms = float(ms_hdr)
                    except ValueError:
                        pass
                self.network_gops += 2 if padded1_opt is not None else 1
                self.network_bytes += len(raw_resp)
                self.ram_gops[gkey] = padded
                if padded1_opt is not None:
                    self.ram_gops[gkey1] = padded1_opt
                while len(self.ram_gops) > 240:
                    self.ram_gops.popitem(last=False)
            return padded

        return self.sf.do(f"gop:{gkey}", _download_gop)

    def _fetch_single_raw_block(
        self,
        host_url: str,
        token: str,
        host_path: str,
        sig: str,
        orig_size: int,
        b_idx: int,
    ) -> bytes:
        bkey = f"raw_{sig}_{b_idx:06d}"
        b_start = b_idx * RAW_BLOCK_SIZE
        b_end = min(orig_size - 1, b_start + RAW_BLOCK_SIZE - 1)
        exp_len = b_end - b_start + 1

        with self.lock:
            hit = self.ram_blocks.get(bkey)
            if hit is not None and len(hit) == exp_len:
                self.ram_blocks.move_to_end(bkey)
                self.cache_hits += 1
                return hit

        dfile = self._disk_item_path(bkey, "blk")
        if dfile.is_file():
            try:
                d_raw = dfile.read_bytes()
                if len(d_raw) == exp_len:
                    with self.lock:
                        self.ram_blocks[bkey] = d_raw
                        while len(self.ram_blocks) > 192:
                            self.ram_blocks.popitem(last=False)
                        self.cache_hits += 1
                    return d_raw
            except OSError:
                pass

        def _download_blk() -> bytes:
            with self.lock:
                hit2 = self.ram_blocks.get(bkey)
                if hit2 is not None and len(hit2) == exp_len:
                    return hit2
            if dfile.is_file():
                try:
                    d_raw2 = dfile.read_bytes()
                    if len(d_raw2) == exp_len:
                        return d_raw2
                except OSError:
                    pass

            q = urllib.parse.urlencode({"path": host_path, "z": "1"})
            extra = {} if (b_start == 0 and exp_len == orig_size) else {"Range": f"bytes={b_start}-{b_end}"}
            _, resp_hdrs, net_payload = self.http_pool.request(
                host_url,
                f"/api/fs/stream?{q}",
                token=token,
                extra_headers=extra,
                timeout=45.0,
            )
            wire_len = len(net_payload)
            if resp_hdrs.get("x-bridge-codec") == "zlib":
                blk_data = zlib.decompress(net_payload)
            else:
                blk_data = net_payload
            tmp = dfile.parent / f".tmp_{dfile.name}_{threading.get_ident()}"
            try:
                tmp.write_bytes(blk_data)
                tmp.replace(dfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            with self.lock:
                self.network_bytes += wire_len
                self.ram_blocks[bkey] = blk_data
                while len(self.ram_blocks) > 192:
                    self.ram_blocks.popitem(last=False)
            return blk_data

        return self.sf.do(f"blk:{bkey}", _download_blk)

    def read_raw_range(
        self,
        host_url: str,
        token: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        offset: int,
        count: int,
    ) -> bytes:
        if offset >= orig_size or count <= 0:
            return b""
        end_off = min(orig_size, offset + count)
        first_blk = offset // RAW_BLOCK_SIZE
        last_blk = (end_off - 1) // RAW_BLOCK_SIZE
        sig = self._file_sig(host_url, host_path, orig_size, mtime)

        out = bytearray()
        for b_idx in range(first_blk, last_blk + 1):
            b_start = b_idx * RAW_BLOCK_SIZE
            blk_data = self._fetch_single_raw_block(host_url, token, host_path, sig, orig_size, b_idx)
            s_in = max(0, offset - b_start)
            e_in = min(len(blk_data), end_off - b_start)
            if e_in > s_in:
                out.extend(blk_data[s_in:e_in])

        # 대용량 오디오 파일(.wav 등)이 실제로 2블록 이상 연속 순차 재생 중일 때만 다음 3개 블록(+768KB)을 백그라운드 선행 프리페치
        ext = Path(host_path).suffix.lower()
        if orig_size > RAW_BLOCK_SIZE and ext in AUDIO_PREFETCH_EXTENSIONS:
            should_pf_audio = False
            max_blk = (orig_size - 1) // RAW_BLOCK_SIZE
            streak_key = f"rawstreak:{host_path}"
            with self.lock:
                prev_blk = self.audio_seq_by_file.get(host_path, -99)
                prev_st = self.audio_seq_by_file.get(streak_key, 0)
                if last_blk != prev_blk:
                    self.audio_seq_by_file[host_path] = last_blk
                    if last_blk == prev_blk + 1:
                        new_st = prev_st + 1
                        self.audio_seq_by_file[streak_key] = new_st
                        if new_st >= 2:
                            should_pf_audio = True
                    else:
                        self.audio_seq_by_file[streak_key] = 0
            if should_pf_audio:
                for ahead_b in (1, 2, 3):
                    nb = last_blk + ahead_b
                    if nb <= max_blk:
                        self.prefetch_pool.submit(
                            self._safe_prefetch_raw_block, host_url, token, host_path, sig, orig_size, nb
                        )

        return bytes(out)

    def _fetch_single_peak_block(
        self,
        host_url: str,
        token: str,
        pek_id: str,
        target_cs: str,
        total_size: int,
        b_idx: int,
    ) -> bytes:
        cs_tag = hashlib.sha1(target_cs.encode("ascii", errors="ignore")).hexdigest()[:12]
        pkey = f"pek_{pek_id}_{cs_tag}_{b_idx:05d}"
        b_start = b_idx * RAW_BLOCK_SIZE
        b_end = min(total_size - 1, b_start + RAW_BLOCK_SIZE - 1)
        exp_len = b_end - b_start + 1

        with self.lock:
            hit = self.ram_blocks.get(pkey)
            if hit is not None and len(hit) == exp_len:
                self.ram_blocks.move_to_end(pkey)
                self.cache_hits += 1
                return hit

        dfile = self._disk_item_path(pkey, "pek")
        if dfile.is_file():
            try:
                d_raw = dfile.read_bytes()
                if len(d_raw) == exp_len:
                    with self.lock:
                        self.ram_blocks[pkey] = d_raw
                        while len(self.ram_blocks) > 192:
                            self.ram_blocks.popitem(last=False)
                        self.cache_hits += 1
                    return d_raw
            except OSError:
                pass

        def _download_pek_blk() -> bytes:
            if dfile.is_file():
                try:
                    d_raw2 = dfile.read_bytes()
                    if len(d_raw2) == exp_len:
                        return d_raw2
                except OSError:
                    pass
            q = urllib.parse.urlencode({"id": pek_id, "cs": target_cs, "z": "1"})
            extra = {"Range": f"bytes={b_start}-{b_end}"}
            _, resp_hdrs, net_payload = self.http_pool.request(
                host_url,
                f"/api/fluid/peak-stream?{q}",
                token=token,
                extra_headers=extra,
                timeout=30.0,
            )
            wire_len = len(net_payload)
            if resp_hdrs.get("x-bridge-codec") == "zlib":
                blk_data = zlib.decompress(net_payload)
            else:
                blk_data = net_payload
            tmp = dfile.parent / f".tmp_{dfile.name}_{threading.get_ident()}"
            try:
                tmp.write_bytes(blk_data)
                tmp.replace(dfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            with self.lock:
                self.network_bytes += wire_len
                self.ram_blocks[pkey] = blk_data
                while len(self.ram_blocks) > 192:
                    self.ram_blocks.popitem(last=False)
            return blk_data

        return self.sf.do(f"pekblk:{pkey}", _download_pek_blk)

    def read_virtual_peak(
        self,
        host_url: str,
        token: str,
        pek_id: str,
        target_cs: str,
        total_size: int,
        offset: int,
        count: int,
    ) -> bytes:
        if offset >= total_size or count <= 0:
            return b""
        end_off = min(total_size, offset + count)
        first_blk = offset // RAW_BLOCK_SIZE
        last_blk = (end_off - 1) // RAW_BLOCK_SIZE
        out = bytearray()
        for b_idx in range(first_blk, last_blk + 1):
            b_start = b_idx * RAW_BLOCK_SIZE
            blk_data = self._fetch_single_peak_block(host_url, token, pek_id, target_cs, total_size, b_idx)
            s_in = max(0, offset - b_start)
            e_in = min(len(blk_data), end_off - b_start)
            if e_in > s_in:
                out.extend(blk_data[s_in:e_in])
        return bytes(out)

    def _fetch_single_aux_block(
        self,
        host_url: str,
        token: str,
        host_path: str,
        sig: str,
        aux_total: int,
        b_idx: int,
    ) -> bytes:
        akey = f"aux_{sig}_{b_idx:06d}"
        b_start = b_idx * AUX_BLOCK_SIZE
        b_end = min(aux_total - 1, b_start + AUX_BLOCK_SIZE - 1)
        exp_len = b_end - b_start + 1

        with self.lock:
            hit = self.ram_blocks.get(akey)
            if hit is not None and len(hit) == exp_len:
                self.ram_blocks.move_to_end(akey)
                self.cache_hits += 1
                return hit

        dfile = self._disk_item_path(akey, "aux")
        if dfile.is_file():
            try:
                d_raw = dfile.read_bytes()
                if len(d_raw) == exp_len:
                    with self.lock:
                        self.ram_blocks[akey] = d_raw
                        while len(self.ram_blocks) > 192:
                            self.ram_blocks.popitem(last=False)
                        self.cache_hits += 1
                    return d_raw
            except OSError:
                pass

        def _download_aux() -> bytes:
            with self.lock:
                hit2 = self.ram_blocks.get(akey)
                if hit2 is not None and len(hit2) == exp_len:
                    return hit2
            if dfile.is_file():
                try:
                    d_raw2 = dfile.read_bytes()
                    if len(d_raw2) == exp_len:
                        return d_raw2
                except OSError:
                    pass

            q = urllib.parse.urlencode(
                {
                    "path": host_path,
                    "offset": str(b_start),
                    "length": str(exp_len),
                    "z": "1",
                }
            )
            _, resp_hdrs, net_payload = self.http_pool.request(host_url, f"/api/fluid/aux?{q}", token=token, timeout=28.0)
            wire_len = len(net_payload)
            if resp_hdrs.get("x-bridge-codec") == "zlib":
                aux_data = zlib.decompress(net_payload)
            else:
                aux_data = net_payload
            tmp = dfile.parent / f".tmp_{dfile.name}_{threading.get_ident()}"
            try:
                tmp.write_bytes(aux_data)
                tmp.replace(dfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            with self.lock:
                self.network_bytes += wire_len
                self.ram_blocks[akey] = aux_data
                while len(self.ram_blocks) > 192:
                    self.ram_blocks.popitem(last=False)
            return aux_data

        return self.sf.do(f"aux:{akey}", _download_aux)

    def read_compacted_aux_range(
        self,
        host_url: str,
        token: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        aux_total: int,
        aux_offset: int,
        count: int,
    ) -> bytes:
        if aux_offset >= aux_total or count <= 0:
            return b""
        end_off = min(aux_total, aux_offset + count)
        first_blk = aux_offset // AUX_BLOCK_SIZE
        last_blk = (end_off - 1) // AUX_BLOCK_SIZE
        sig = self._file_sig(host_url, host_path, orig_size, mtime)

        out = bytearray()
        for b_idx in range(first_blk, last_blk + 1):
            b_start = b_idx * AUX_BLOCK_SIZE
            blk_data = self._fetch_single_aux_block(host_url, token, host_path, sig, aux_total, b_idx)
            s_in = max(0, aux_offset - b_start)
            e_in = min(len(blk_data), end_off - b_start)
            if e_in > s_in:
                out.extend(blk_data[s_in:e_in])

        # 순차 오디오 진행 감지 시 다음 2개 블록(+512KB) 백그라운드 선행 프리페치
        max_blk = (aux_total - 1) // AUX_BLOCK_SIZE
        seq_key = f"auxseq:{host_path}"
        should_pf = False
        with self.lock:
            prev_b = self.audio_seq_by_file.get(seq_key, -99)
            if last_blk != prev_b:
                self.audio_seq_by_file[seq_key] = last_blk
                if 1 <= (last_blk - prev_b) <= 2:
                    should_pf = True
        if should_pf:
            for ahead_b in (1, 2):
                nb = last_blk + ahead_b
                if nb <= max_blk:
                    self.prefetch_pool.submit(
                        self._safe_prefetch_aux_block, host_url, token, host_path, sig, aux_total, nb
                    )
        return bytes(out)

    def _safe_prefetch_aux_block(
        self, host_url: str, token: str, host_path: str, sig: str, aux_total: int, b_idx: int
    ) -> None:
        try:
            self._fetch_single_aux_block(host_url, token, host_path, sig, aux_total, b_idx)
        except Exception:
            pass

    def _safe_prefetch_raw_block(
        self, host_url: str, token: str, host_path: str, sig: str, orig_size: int, b_idx: int
    ) -> None:
        try:
            self._fetch_single_raw_block(host_url, token, host_path, sig, orig_size, b_idx)
        except Exception:
            pass

    def get_wav_plan(self, host_url: str, token: str, host_path: str, orig_size: int, mtime: int) -> Dict[str, Any]:
        sig = self._file_sig(host_url, host_path, orig_size, mtime)
        with self.lock:
            hit = self.wav_plan_cache.get(sig)
            if hit is not None:
                return hit

        pfile = self._disk_item_path(f"wavplan_{sig}", "json")
        if pfile.is_file():
            try:
                plan = json.loads(pfile.read_text(encoding="utf-8"))
                plan["_hdr_bytes"] = base64.b64decode(plan["header_b64"]) if plan.get("header_b64") else b""
                plan["_tail_bytes"] = base64.b64decode(plan["tail_b64"]) if plan.get("tail_b64") is not None else None
                with self.lock:
                    self.wav_plan_cache[sig] = plan
                return plan
            except Exception:
                pass

        def _load_wp() -> Dict[str, Any]:
            with self.lock:
                hit2 = self.wav_plan_cache.get(sig)
                if hit2 is not None:
                    return hit2
            q = urllib.parse.urlencode({"path": host_path})
            _, _, raw = self.http_pool.request(host_url, f"/api/fluid/wav-plan?{q}", token=token, timeout=15.0)
            plan = json.loads(raw.decode("utf-8"))
            tmp = pfile.parent / f".tmp_{pfile.name}_{threading.get_ident()}"
            try:
                tmp.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                tmp.replace(pfile)
            except OSError:
                tmp.unlink(missing_ok=True)
            plan["_hdr_bytes"] = base64.b64decode(plan["header_b64"]) if plan.get("header_b64") else b""
            plan["_tail_bytes"] = base64.b64decode(plan["tail_b64"]) if plan.get("tail_b64") is not None else None
            with self.lock:
                self.wav_plan_cache[sig] = plan
            return plan

        return self.sf.do(f"wavplan:{sig}", _load_wp)

    def _fetch_fluid_audio_segment(
        self,
        host_url: str,
        token: str,
        host_path: str,
        sig: str,
        endpoint: str,
        kind_tag: str,
        seg_idx: int,
        total_frames: int,
        seg_frames: int,
        channels: int,
        sample_rate: int,
        sample_fmt: str,
        bytes_per_frame: int,
    ) -> bytes:
        skey = f"{kind_tag}_{sig}_{seg_idx:05d}"
        exp_frames = min(seg_frames, total_frames - seg_idx * seg_frames)
        exp_bytes = exp_frames * bytes_per_frame

        with self.lock:
            ram_hit = self.ram_audio_segs.get(skey)
            if ram_hit is not None and len(ram_hit) == exp_bytes:
                self.ram_audio_segs.move_to_end(skey)
                self.cache_hits += 1
                return ram_hit

        m4a_disk = self._disk_item_path(skey, "m4a")
        if m4a_disk.is_file():
            try:
                pcm = self._decode_m4a_to_pcm_bytes(m4a_disk, channels, sample_rate, sample_fmt, exp_frames)
                if len(pcm) == exp_bytes:
                    with self.lock:
                        self.ram_audio_segs[skey] = pcm
                        while len(self.ram_audio_segs) > 84:
                            self.ram_audio_segs.popitem(last=False)
                        self.cache_hits += 1
                    return pcm
            except Exception:
                m4a_disk.unlink(missing_ok=True)

        def _dl_and_decode() -> bytes:
            with self.lock:
                hit2 = self.ram_audio_segs.get(skey)
                if hit2 is not None and len(hit2) == exp_bytes:
                    return hit2
            if not m4a_disk.is_file():
                q = urllib.parse.urlencode(
                    {
                        "path": host_path,
                        "seg": str(seg_idx),
                        "policy": self.quality_policy,
                    }
                )
                _, _, m4a_bytes = self.http_pool.request(host_url, f"{endpoint}?{q}", token=token, timeout=25.0)
                tmp_m = m4a_disk.parent / f".tmp_{m4a_disk.name}_{threading.get_ident()}"
                try:
                    tmp_m.write_bytes(m4a_bytes)
                    tmp_m.replace(m4a_disk)
                except OSError:
                    tmp_m.unlink(missing_ok=True)
                with self.lock:
                    self.network_bytes += len(m4a_bytes)

            pcm = self._decode_m4a_to_pcm_bytes(m4a_disk, channels, sample_rate, sample_fmt, exp_frames)
            with self.lock:
                self.ram_audio_segs[skey] = pcm
                while len(self.ram_audio_segs) > 84:
                    self.ram_audio_segs.popitem(last=False)
            return pcm

        return self.sf.do(f"audseg:{skey}", _dl_and_decode)

    def _safe_prefetch_audio_seg(
        self,
        host_url: str,
        token: str,
        host_path: str,
        sig: str,
        endpoint: str,
        kind_tag: str,
        seg_idx: int,
        total_frames: int,
        seg_frames: int,
        channels: int,
        sample_rate: int,
        sample_fmt: str,
        bytes_per_frame: int,
    ) -> None:
        try:
            self._fetch_fluid_audio_segment(
                host_url,
                token,
                host_path,
                sig,
                endpoint,
                kind_tag,
                seg_idx,
                total_frames,
                seg_frames,
                channels,
                sample_rate,
                sample_fmt,
                bytes_per_frame,
            )
        except Exception:
            pass

    def _is_audio_seg_cached_locally(self, kind_tag: str, sig: str, seg_idx: int) -> bool:
        skey = f"{kind_tag}_{sig}_{seg_idx:05d}"
        with self.lock:
            if skey in self.ram_audio_segs:
                return True
        return self._disk_item_path(skey, "m4a").is_file()

    def _read_exact_aux_micro_probe(
        self,
        host_url: str,
        token: str,
        host_path: str,
        sig: str,
        aux_total: int,
        aux_offset: int,
        count: int,
    ) -> bytes:
        """
        리링크 시점의 앞단(<=128KB) 및 끝단(EOF) 오디오 확인 프로브에 대해 16초(3MB) 전체 AAC 인코딩을 생략하고,
        128KB 단위 원본 PCM 마이크로 슬라이스를 zlib 압축으로 즉시 직결 수신해 RAM 캐싱한다.
        """
        MICRO_BLK = 131072
        if aux_offset >= aux_total or count <= 0:
            return b""
        end_off = min(aux_total, aux_offset + count)
        first_b = aux_offset // MICRO_BLK
        last_b = (end_off - 1) // MICRO_BLK
        out = bytearray()
        for b_idx in range(first_b, last_b + 1):
            b_start = b_idx * MICRO_BLK
            b_len = min(MICRO_BLK, aux_total - b_start)
            mkey = f"auxprb_{sig}_{b_idx:06d}"
            blk_bytes: Optional[bytes] = None
            with self.lock:
                hit = self.ram_blocks.get(mkey)
                if hit is not None and len(hit) == b_len:
                    self.ram_blocks.move_to_end(mkey)
                    self.cache_hits += 1
                    blk_bytes = hit
            if blk_bytes is None:
                def _dl_micro(bs: int = b_start, bl: int = b_len, mk: str = mkey) -> bytes:
                    with self.lock:
                        h2 = self.ram_blocks.get(mk)
                        if h2 is not None and len(h2) == bl:
                            return h2
                    q = urllib.parse.urlencode({"path": host_path, "offset": str(bs), "length": str(bl), "z": "1"})
                    _, rh, npay = self.http_pool.request(host_url, f"/api/fluid/aux?{q}", token=token, timeout=20.0)
                    raw_b = zlib.decompress(npay) if rh.get("x-bridge-codec") == "zlib" else npay
                    with self.lock:
                        self.network_bytes += len(npay)
                        self.ram_blocks[mk] = raw_b
                        while len(self.ram_blocks) > 256:
                            self.ram_blocks.popitem(last=False)
                    return raw_b
                blk_bytes = self.sf.do(f"auxprb:{mkey}", _dl_micro)
            s_in = max(0, aux_offset - b_start)
            e_in = min(len(blk_bytes), end_off - b_start)
            if e_in > s_in:
                out.extend(blk_bytes[s_in:e_in])
        return bytes(out)

    def read_virtual_wav(
        self,
        host_url: str,
        token: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        offset: int,
        count: int,
    ) -> bytes:
        if offset >= orig_size or count <= 0:
            return b""
        if not self._audio_dec_workers:
            return self.read_raw_range(host_url, token, host_path, orig_size, mtime, offset, count)

        try:
            wp = self.get_wav_plan(host_url, token, host_path, orig_size, mtime)
        except Exception:
            return self.read_raw_range(host_url, token, host_path, orig_size, mtime, offset, count)

        if wp.get("mode") != "fluid_audio":
            return self.read_raw_range(host_url, token, host_path, orig_size, mtime, offset, count)

        end_off = min(orig_size, offset + count)
        data_off = int(wp["data_offset"])
        pcm_bytes = int(wp["pcm_bytes"])
        pcm_end = data_off + pcm_bytes
        sig = self._file_sig(host_url, host_path, orig_size, mtime)

        out = bytearray()
        cur = offset

        # 1) BWF / RIFF Header Zone (RAM 즉시 반환, 네트워크 0회)
        if cur < data_off:
            hdr_b = wp.get("_hdr_bytes") or b""
            s_end = min(end_off, data_off)
            if len(hdr_b) >= s_end:
                out.extend(hdr_b[cur:s_end])
            else:
                out.extend(self.read_raw_range(host_url, token, host_path, orig_size, mtime, cur, s_end - cur))
            cur = s_end

        # 2) Fluid AAC 16초 오디오 스트림 Zone (23배 압축 전송 + 로컬 RAM 즉시 복원 + +32초 선행 버퍼링)
        if cur < end_off and cur < pcm_end:
            z_end = min(end_off, pcm_end)
            seg_bytes = int(wp["seg_bytes"])
            num_segs = int(wp["num_segs"])
            first_seg = (cur - data_off) // seg_bytes
            last_seg = min(num_segs - 1, (z_end - 1 - data_off) // seg_bytes)
            req_pcm_len = z_end - cur

            with self.lock:
                prev_w_st = self.audio_seq_by_file.get(f"wavpf:{host_path}")
                prev_w_seg = prev_w_st[0] if isinstance(prev_w_st, tuple) else -99

            use_wav_micro_probe = (
                num_segs >= 4
                and (last_seg - first_seg) <= 1
                and req_pcm_len <= 589824
                and not all(self._is_audio_seg_cached_locally("wava", sig, s) for s in range(first_seg, last_seg + 1))
                and (
                    ((cur - data_off) + req_pcm_len <= 1245184 and prev_w_seg < 0)
                    or (first_seg >= num_segs - 2 and prev_w_seg < first_seg - 2)
                )
            )
            if use_wav_micro_probe:
                out.extend(self.read_raw_range(host_url, token, host_path, orig_size, mtime, cur, req_pcm_len))
                cur = z_end
            else:
                try:
                    for s_idx in range(first_seg, last_seg + 1):
                        seg_start_off = data_off + s_idx * seg_bytes
                        seg_pcm = self._fetch_fluid_audio_segment(
                            host_url=host_url,
                            token=token,
                            host_path=host_path,
                            sig=sig,
                            endpoint="/api/fluid/wav-seg",
                            kind_tag="wava",
                            seg_idx=s_idx,
                            total_frames=int(wp["total_frames"]),
                            seg_frames=int(wp["seg_frames"]),
                            channels=int(wp["channels"]),
                            sample_rate=int(wp["sample_rate"]),
                            sample_fmt=str(wp["sample_fmt"]),
                            bytes_per_frame=int(wp["bytes_per_frame"]),
                        )
                        s_in = max(0, cur - seg_start_off)
                        e_in = min(len(seg_pcm), z_end - seg_start_off)
                        if e_in > s_in:
                            out.extend(seg_pcm[s_in:e_in])
                        cur = seg_start_off + e_in

                    is_probe_read = (last_seg <= 1 and count <= 131072) or (last_seg >= num_segs - 1)
                    if not is_probe_read:
                        pf_key = f"wavpf:{host_path}"
                        ahead_tuple: Tuple[int, ...] = ()
                        now_ts = time.time()
                        with self.lock:
                            prev_state = self.audio_seq_by_file.get(pf_key)
                            prev_s = prev_state[0] if isinstance(prev_state, tuple) else -99
                            prev_ts = prev_state[1] if isinstance(prev_state, tuple) else 0.0
                            fast_cnt = prev_state[2] if isinstance(prev_state, tuple) else 0
                            if last_seg != prev_s:
                                if last_seg == prev_s + 1 and (now_ts - prev_ts) < 3.0:
                                    fast_cnt += 1
                                elif last_seg != prev_s + 1 or (now_ts - prev_ts) >= 4.0:
                                    fast_cnt = 0
                                self.audio_seq_by_file[pf_key] = (last_seg, now_ts, fast_cnt)
                                if fast_cnt >= 3:
                                    ahead_tuple = ()
                                else:
                                    ahead_tuple = (1, 2) if (last_seg == prev_s + 1 or last_seg == 0) else (1,)
                        for ahead in ahead_tuple:
                            ns = last_seg + ahead
                            if ns < num_segs:
                                self.prefetch_pool.submit(
                                    self._safe_prefetch_audio_seg,
                                    host_url,
                                    token,
                                    host_path,
                                    sig,
                                    "/api/fluid/wav-seg",
                                    "wava",
                                    ns,
                                    int(wp["total_frames"]),
                                    int(wp["seg_frames"]),
                                    int(wp["channels"]),
                                    int(wp["sample_rate"]),
                                    str(wp["sample_fmt"]),
                                    int(wp["bytes_per_frame"]),
                                )
                except Exception:
                    return self.read_raw_range(host_url, token, host_path, orig_size, mtime, offset, count)

        # 3) Trailing XMP / BWF Metadata Zone
        if cur < end_off:
            tail_b = wp.get("_tail_bytes")
            rel_t = cur - pcm_end
            need_t = end_off - cur
            if tail_b is not None and rel_t >= 0 and (rel_t + need_t) <= len(tail_b):
                out.extend(tail_b[rel_t : rel_t + need_t])
            else:
                out.extend(self.read_raw_range(host_url, token, host_path, orig_size, mtime, cur, need_t))

        return bytes(out)

    def read_fluid_aux_pcm_range(
        self,
        host_url: str,
        token: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        plan: Dict[str, Any],
        aux_offset: int,
        count: int,
    ) -> bytes:
        aux_total = int(plan.get("aux_total_bytes") or 0)
        if aux_offset >= aux_total or count <= 0:
            return b""
        ap = plan.get("aux_pcm")
        if not ap or not self._audio_dec_workers:
            return self.read_compacted_aux_range(host_url, token, host_path, orig_size, mtime, aux_total, aux_offset, count)

        end_aux = min(aux_total, aux_offset + count)
        pcm_start = int(ap["start"])
        pcm_end = pcm_start + int(ap["bytes"])
        sig = self._file_sig(host_url, host_path, orig_size, mtime)

        out = bytearray()
        cur = aux_offset

        # 앞쪽 비-오디오 청크(예: 4바이트 tmcd 타임코드) — 128KB 이하일 때 1MB 블록 대신 마이크로 프로브 블록과 공유
        if cur < pcm_start:
            pre_end = min(end_aux, pcm_start)
            if (pre_end - cur) <= 131072:
                out.extend(self._read_exact_aux_micro_probe(host_url, token, host_path, sig, aux_total, cur, pre_end - cur))
            else:
                out.extend(self.read_compacted_aux_range(host_url, token, host_path, orig_size, mtime, aux_total, cur, pre_end - cur))
            cur = pre_end

        # 카메라 내장 비압축 PCM(sowt 등) 16초 Fluid AAC 스트림 구간
        if cur < end_aux and cur < pcm_end:
            z_end = min(end_aux, pcm_end)
            seg_bytes = int(ap["seg_bytes"])
            num_segs = int(ap["num_segs"])
            first_seg = (cur - pcm_start) // seg_bytes
            last_seg = min(num_segs - 1, (z_end - 1 - pcm_start) // seg_bytes)
            req_aux_len = z_end - cur

            with self.lock:
                prev_a_st = self.audio_seq_by_file.get(f"auxpf:{host_path}")
                prev_a_seg = prev_a_st[0] if isinstance(prev_a_st, tuple) else -99

            use_aux_micro_probe = (
                num_segs >= 4
                and (last_seg - first_seg) <= 1
                and req_aux_len <= 589824
                and not all(self._is_audio_seg_cached_locally("auxa", sig, s) for s in range(first_seg, last_seg + 1))
                and (
                    ((cur - pcm_start) + req_aux_len <= 1245184 and prev_a_seg < 0)
                    or (first_seg >= num_segs - 2 and prev_a_seg < first_seg - 2)
                )
            )
            if use_aux_micro_probe:
                out.extend(self._read_exact_aux_micro_probe(host_url, token, host_path, sig, aux_total, cur, req_aux_len))
                cur = z_end
            else:
                try:
                    for s_idx in range(first_seg, last_seg + 1):
                        seg_start_off = pcm_start + s_idx * seg_bytes
                        seg_pcm = self._fetch_fluid_audio_segment(
                            host_url=host_url,
                            token=token,
                            host_path=host_path,
                            sig=sig,
                            endpoint="/api/fluid/aux-seg",
                            kind_tag="auxa",
                            seg_idx=s_idx,
                            total_frames=int(ap["total_frames"]),
                            seg_frames=int(ap["seg_frames"]),
                            channels=int(ap["channels"]),
                            sample_rate=int(ap["sample_rate"]),
                            sample_fmt=str(ap["sample_fmt"]),
                            bytes_per_frame=int(ap["bytes_per_frame"]),
                        )
                        s_in = max(0, cur - seg_start_off)
                        e_in = min(len(seg_pcm), z_end - seg_start_off)
                        if e_in > s_in:
                            out.extend(seg_pcm[s_in:e_in])
                        cur = seg_start_off + e_in

                    is_aux_probe = (last_seg <= 1 and count <= 131072) or (last_seg >= num_segs - 1)
                    if not is_aux_probe:
                        pf_key = f"auxpf:{host_path}"
                        ahead_tuple2: Tuple[int, ...] = ()
                        now_ts2 = time.time()
                        with self.lock:
                            prev_state2 = self.audio_seq_by_file.get(pf_key)
                            prev_s = prev_state2[0] if isinstance(prev_state2, tuple) else -99
                            prev_ts2 = prev_state2[1] if isinstance(prev_state2, tuple) else 0.0
                            fast_cnt2 = prev_state2[2] if isinstance(prev_state2, tuple) else 0
                            if last_seg != prev_s:
                                if last_seg == prev_s + 1 and (now_ts2 - prev_ts2) < 3.0:
                                    fast_cnt2 += 1
                                elif last_seg != prev_s + 1 or (now_ts2 - prev_ts2) >= 4.0:
                                    fast_cnt2 = 0
                                self.audio_seq_by_file[pf_key] = (last_seg, now_ts2, fast_cnt2)
                                if fast_cnt2 >= 3:
                                    ahead_tuple2 = ()
                                else:
                                    ahead_tuple2 = (1, 2) if (last_seg == prev_s + 1 or last_seg == 0) else (1,)
                        for ahead in ahead_tuple2:
                            ns = last_seg + ahead
                            if ns < num_segs:
                                self.prefetch_pool.submit(
                                    self._safe_prefetch_audio_seg,
                                    host_url,
                                    token,
                                    host_path,
                                    sig,
                                    "/api/fluid/aux-seg",
                                    "auxa",
                                    ns,
                                    int(ap["total_frames"]),
                                    int(ap["seg_frames"]),
                                    int(ap["channels"]),
                                    int(ap["sample_rate"]),
                                    str(ap["sample_fmt"]),
                                    int(ap["bytes_per_frame"]),
                                )
                except Exception:
                    return self.read_compacted_aux_range(host_url, token, host_path, orig_size, mtime, aux_total, aux_offset, count)

        if cur < end_aux:
            out.extend(self.read_compacted_aux_range(host_url, token, host_path, orig_size, mtime, aux_total, cur, end_aux - cur))

        return bytes(out)

    def read_virtual_video(
        self,
        host_url: str,
        token: str,
        host_path: str,
        orig_size: int,
        mtime: int,
        offset: int,
        count: int,
    ) -> bytes:
        plan = self.get_video_plan(host_url, token, host_path, orig_size, mtime)
        if plan.get("mode") != "fluid_jit":
            return self.read_raw_range(host_url, token, host_path, orig_size, mtime, offset, count)

        v_size = plan["virtual_size"]
        if offset >= v_size or count <= 0:
            return b""
        end_off = min(v_size, offset + count)
        hdr_len = plan["header_len"]
        vid_start = plan["video_data_start"]
        raw_start = plan["raw_mirror_start"]
        num_gops = plan["num_gops"]

        out = bytearray()
        cur = offset

        # Zone A: Synthetic Virtual Header (ftyp + moov + 16B mdat header)
        if cur < hdr_len:
            hdr_bytes = self.get_video_header(host_url, token, host_path, orig_size, mtime)
            seg_end = min(end_off, hdr_len)
            out.extend(hdr_bytes[cur:seg_end])
            cur = seg_end

        # Zone B: Fluid Real-Time Hardware Encoded GOP Slots
        if cur < end_off and cur < raw_start:
            zone_end = min(end_off, raw_start)
            first_gop = max(0, (cur - vid_start) // FULL_GOP_SLOT_BYTES)
            last_gop = min(num_gops - 1, (zone_end - 1 - vid_start) // FULL_GOP_SLOT_BYTES)

            # 순차 재생 여부 및 끝단(EOF) 잘림 검증 점프(cold tail jump) 판정
            should_prefetch = False
            tail_floor = max(3, num_gops - 3)
            with self.lock:
                prev_seek = self.seek_gen_by_file.get(host_path)
                prev_gop = prev_seek[0] if prev_seek is not None else -100
                prev_gen = prev_seek[1] if prev_seek is not None else 0
                prev_streak = prev_seek[2] if prev_seek is not None else 0
                prev_tail_jump = bool(prev_seek[3]) if (prev_seek is not None and len(prev_seek) >= 4) else False

                if num_gops >= 90 and first_gop >= tail_floor:
                    if prev_gop < num_gops - 8:
                        is_tail_jump = True
                    else:
                        is_tail_jump = prev_tail_jump
                else:
                    is_tail_jump = False

                if first_gop == prev_gop and last_gop == prev_gop:
                    cur_gen = prev_gen
                    cur_streak = prev_streak
                elif not is_tail_jump and 0 <= (first_gop - prev_gop) <= 2 and last_gop >= prev_gop:
                    cur_gen = prev_gen
                    cur_streak = prev_streak + 1
                    min_req_streak = 2 if last_gop < 8 else 1
                    if cur_streak >= min_req_streak:
                        should_prefetch = True
                else:
                    cur_gen = prev_gen + 1
                    cur_streak = 0
                self.seek_gen_by_file[host_path] = (last_gop, cur_gen, cur_streak, is_tail_jump)

            sig_v = self._file_sig(host_url, host_path, orig_size, mtime)
            for g_idx in range(first_gop, last_gop + 1):
                gop_start_off = vid_start + g_idx * FULL_GOP_SLOT_BYTES
                gop_bytes: Optional[bytes] = None
                # 45초(90 GOP) 이상 장편 원본의 비순차 끝단 잘림 검증(GOP N-3..N-1, 커널 512KB 클러스터 경계 포함)은
                # 정품 VideoToolbox 프로브 프레임으로 0.02ms 로컬 즉시 응답 (네트워크 요청 0회)!
                if (
                    is_tail_jump
                    and g_idx >= tail_floor
                    and not self.is_gop_cached_locally(host_url, host_path, orig_size, mtime, g_idx)
                ):
                    gop_bytes = self._build_or_get_tail_probe_gop(sig_v, plan, g_idx)
                if gop_bytes is None:
                    if cur_streak >= 1 or self.is_known_timeline_cut_gop(host_path, plan, g_idx):
                        fg_qos = "play"
                    else:
                        fg_qos = "probe"
                    gop_bytes = self._fetch_padded_gop(
                        host_url,
                        token,
                        host_path,
                        plan,
                        g_idx,
                        is_prefetch=False,
                        allow_head_pair=(g_idx == 0 and prev_seek is None),
                        qos=fg_qos,
                    )
                s_in = max(0, cur - gop_start_off)
                e_in = min(len(gop_bytes), zone_end - gop_start_off)
                if e_in > s_in:
                    out.extend(gop_bytes[s_in:e_in])
                cur = gop_start_off + e_in

            if should_prefetch and (last_gop + 1) < num_gops:
                max_pf = min(num_gops - 1, last_gop + FLUID_PREFETCH_AHEAD_GOPS)
                self._schedule_sequential_video_prefetch(host_url, token, host_path, plan, last_gop + 1, max_pf, cur_gen)

        # Zone C: Pure Compacted Audio (soun) & Timecode (tmcd) Stream (0 video bytes!)
        if cur < end_off and cur >= raw_start:
            aux_off = cur - raw_start
            aux_cnt = end_off - cur
            if plan.get("aux_mode") == "compacted":
                if plan.get("aux_pcm"):
                    out.extend(
                        self.read_fluid_aux_pcm_range(
                            host_url=host_url,
                            token=token,
                            host_path=host_path,
                            orig_size=orig_size,
                            mtime=mtime,
                            plan=plan,
                            aux_offset=aux_off,
                            count=aux_cnt,
                        )
                    )
                else:
                    out.extend(
                        self.read_compacted_aux_range(
                            host_url,
                            token,
                            host_path,
                            orig_size,
                            mtime,
                            int(plan.get("aux_total_bytes") or 0),
                            aux_off,
                            aux_cnt,
                        )
                    )
            else:
                out.extend(self.read_raw_range(host_url, token, host_path, orig_size, mtime, aux_off, aux_cnt))

        return bytes(out)

    def _schedule_sequential_video_prefetch(
        self,
        host_url: str,
        token: str,
        host_path: str,
        plan: Dict[str, Any],
        start_gop: int,
        max_gop: int,
        gen: int,
    ) -> None:
        launch_chain = False
        with self.lock:
            prev_t = self.pf_video_targets.get(host_path)
            if prev_t is not None and prev_t[2] == gen:
                next_g = max(prev_t[0], start_gop)
                end_g = max(prev_t[1], max_gop)
            else:
                next_g = start_gop
                end_g = max_gop
            self.pf_video_targets[host_path] = (next_g, end_g, gen)
            if host_path not in self.pf_video_active:
                self.pf_video_active.add(host_path)
                launch_chain = True
        if launch_chain:
            self.prefetch_pool.submit(self._drain_sequential_video_prefetch, host_url, token, host_path, plan)

    def _drain_sequential_video_prefetch(
        self, host_url: str, token: str, host_path: str, plan: Dict[str, Any]
    ) -> None:
        try:
            while True:
                with self.lock:
                    tgt = self.pf_video_targets.get(host_path)
                    cur_seek = self.seek_gen_by_file.get(host_path)
                    if tgt is None or cur_seek is None or tgt[2] != cur_seek[1] or tgt[0] > tgt[1]:
                        self.pf_video_active.discard(host_path)
                        return
                    g_to_fetch, end_g, gen = tgt
                    self.pf_video_targets[host_path] = (g_to_fetch + 1, end_g, gen)
                try:
                    self._fetch_padded_gop(
                        host_url, token, host_path, plan, g_to_fetch, is_prefetch=True, expected_gen=gen, qos="pf"
                    )
                except Exception:
                    with self.lock:
                        self.pf_video_active.discard(host_path)
                    return
        finally:
            with self.lock:
                self.pf_video_active.discard(host_path)


# ==================== 양방향 가상 파일 트리 (파일 크기 불변성 + AppleDouble 로컬 처리 + Spotlight 차단) ====================


class VirtualNode:
    def __init__(
        self,
        vpath: str,
        host_path: str,
        is_dir: bool,
        orig_size: int,
        virtual_size: int,
        mtime: int,
        fileid: int,
        fh: bytes,
        is_fluid_candidate: bool = False,
        size_resolved: bool = True,
        is_ephemeral: bool = False,
        is_synthetic_ro: bool = False,
    ):
        self.vpath = vpath
        self.host_path = host_path
        self.is_dir = is_dir
        self.orig_size = orig_size
        self.virtual_size = virtual_size
        self.mtime = mtime or int(time.time())
        self.fileid = fileid
        self.fh = fh
        self.is_fluid_candidate = is_fluid_candidate
        self.size_resolved = size_resolved
        self.is_ephemeral = is_ephemeral
        self.is_synthetic_ro = is_synthetic_ro


class HostBidirectionalFS:
    def __init__(
        self,
        get_conn_fn: Callable[[], Tuple[str, str]],
        get_mount_point_fn: Callable[[], Path],
        fluid_cache: RemoteFluidCache,
        http_pool: HostKeepAlivePool,
    ):
        self.get_conn_fn = get_conn_fn
        self.get_mount_point_fn = get_mount_point_fn
        self.fluid_cache = fluid_cache
        self.http_pool = http_pool
        self.sf = SingleflightGroup()
        self.local_premiere_major = detect_local_premiere_major()

        self.lock = threading.RLock()
        self.uid = os.getuid()
        self.gid = os.getgid()
        self.fsid = 0x4853464C55494433  # "HSFLUID3"

        self.fh_to_node: Dict[bytes, VirtualNode] = {}
        self.vpath_to_node: Dict[str, VirtualNode] = {}
        self.dir_cache: Dict[str, Tuple[float, List[VirtualNode]]] = {}
        self.dir_error_until: Dict[str, Tuple[float, Exception]] = {}
        # parent_vpath_nfc -> {child_name_nfc: (expire_ts, VirtualNode)} — .prproj 오픈 시 참조 경로 0ms 직결 LOOKUP 맵
        self.preloaded_children_by_dir: Dict[str, Dict[str, Tuple[float, VirtualNode]]] = {}
        self._roots_cache: Optional[Tuple[float, Dict[str, Any]]] = None

        self.write_buffers: Dict[bytes, Tuple[Path, bool]] = {}
        self.ephemeral_apple_double: Dict[Tuple[str, str], VirtualNode] = {}
        self.ephemeral_bytes: Dict[bytes, bytearray] = {}
        self.neg_dot_cache: Dict[str, float] = {}
        self.prproj_read_cache: "collections.OrderedDict[str, Tuple[int, int, bytes]]" = collections.OrderedDict()
        self.peak_linker = RemotePeakLinker()
        self._bg_peak_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="bg_pek_link")
        self._bg_bundle_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg_ph_batch")

        now = int(time.time())
        self.root_node = self._register_node("/", "", True, 4096, 4096, now, size_resolved=True)
        self._register_node("/Volumes", "", True, 4096, 4096, now, size_resolved=True)
        self._register_node("/Users", "", True, 4096, 4096, now, size_resolved=True)
        self.peaks_dir_node = self._register_node("/.hs_peaks", "", True, 4096, 4096, now, size_resolved=True, is_synthetic_ro=True)
        for sname in SYNTHETIC_INDEX_BLOCKERS:
            self._register_node(f"/{sname}", "", False, 0, 0, now, size_resolved=True, is_synthetic_ro=True)

    def reset_caches(self) -> None:
        with self.lock:
            self.dir_cache.clear()
            self.dir_error_until.clear()
            self.preloaded_children_by_dir.clear()
            self.prproj_read_cache.clear()
            self.ephemeral_apple_double.clear()
            self.ephemeral_bytes.clear()
            self._roots_cache = None
        self.peak_linker.reset()

    def _make_fh_and_id(self, vpath: str) -> Tuple[bytes, int]:
        if vpath == "/":
            return b"\x00" * 15 + b"\x01", 1
        digest = hashlib.sha1(vpath.encode("utf-8", errors="surrogateescape")).digest()[:16]
        fid = struct.unpack(">Q", digest[:8])[0] & 0x7FFFFFFFFFFFFFFF
        if fid <= 1:
            fid += 2
        return digest, fid

    def _is_fluid_video_candidate(self, name: str, is_dir: bool, size: int) -> bool:
        if is_dir or size <= PASSTHROUGH_MAX_BYTES:
            return False
        return Path(name).suffix.lower() in STREAMABLE_EXTENSIONS

    def _ensure_node_size_resolved(self, node: VirtualNode) -> None:
        if node.is_dir or node.size_resolved or node.is_ephemeral or node.is_synthetic_ro:
            return
        with self.lock:
            if node.fh in self.write_buffers or node.size_resolved:
                return
        cname = node.vpath.rsplit("/", 1)[-1]
        if cname.lower().endswith(".prproj"):
            # GETATTR/LOOKUP 단계에서는 절대 원격 .prproj를 다운로드·압축해제하지 않고 산술 가상 크기로 0.00ms 즉시 확정!
            with self.lock:
                node.virtual_size = compute_deterministic_prproj_virtual_size(node.orig_size)
                node.size_resolved = True
            return

        if self._is_fluid_video_candidate(cname, False, node.orig_size):
            try:
                host_url, token = self.get_conn_fn()
                plan = self.fluid_cache.get_video_plan(host_url, token, node.host_path, node.orig_size, node.mtime)
                with self.lock:
                    node.virtual_size = int(plan.get("virtual_size") or node.orig_size)
                    node.is_fluid_candidate = plan.get("mode") == "fluid_jit"
                    node.size_resolved = True
            except Exception:
                with self.lock:
                    node.virtual_size = node.orig_size
                    node.is_fluid_candidate = False
                    node.size_resolved = True
            self._materialize_node_peak(node)
            return

        with self.lock:
            node.size_resolved = True
        self._materialize_node_peak(node)

    def _materialize_node_peak(self, node: VirtualNode, mirrored_volumes: Optional[Set[str]] = None) -> None:
        if node.is_dir or not node.size_resolved or node.is_ephemeral or node.is_synthetic_ro or not node.host_path:
            return
        try:
            mp = self.get_mount_point_fn()
            cname = node.vpath.rsplit("/", 1)[-1]
            mv = mirrored_volumes if mirrored_volumes is not None else detect_active_volume_mirrors_for_mount(mp)
            self.peak_linker.materialize_for_resolved_node(
                host_path=node.host_path,
                filename=cname,
                resolved_virtual_size=node.virtual_size,
                mtime=node.mtime,
                is_fluid_jit=node.is_fluid_candidate,
                mount_point=mp,
                mirrored_volumes=mv,
                orig_size=node.orig_size,
            )
        except Exception:
            pass

    def _register_node(
        self,
        vpath: str,
        host_path: str,
        is_dir: bool,
        orig_size: int,
        virtual_size: int,
        mtime: int,
        is_fluid: bool = False,
        size_resolved: bool = True,
        is_ephemeral: bool = False,
        is_synthetic_ro: bool = False,
    ) -> VirtualNode:
        fh, fid = self._make_fh_and_id(vpath)
        clean_orig = 4096 if is_dir else max(0, int(orig_size))
        clean_virt = 4096 if is_dir else max(0, int(virtual_size))
        clean_mtime = mtime or int(time.time())

        with self.lock:
            existing = self.fh_to_node.get(fh)
            if existing is not None:
                # 현재 로컬 쓰기 중인 파일 핸들은 절대 덮어쓰지 않음
                if fh in self.write_buffers or existing.is_ephemeral:
                    self.vpath_to_node[vpath] = existing
                    return existing
                # 원본 크기와 수정시각이 동일할 때, 이미 확정된 가상 크기(virtual_size)를 절대 원본 크기로 되돌리지 않음!
                if existing.is_dir == is_dir and (
                    is_dir or (existing.orig_size == clean_orig and existing.mtime == clean_mtime)
                ):
                    if host_path:
                        existing.host_path = host_path
                    if size_resolved and not existing.size_resolved:
                        existing.virtual_size = clean_virt
                        existing.is_fluid_candidate = is_fluid
                        existing.size_resolved = True
                    self.vpath_to_node[vpath] = existing
                    return existing
                # 실제 호스트 파일이 수정된 경우에만 갱신
                existing.host_path = host_path
                existing.is_dir = is_dir
                existing.orig_size = clean_orig
                existing.virtual_size = clean_virt
                existing.mtime = clean_mtime
                existing.is_fluid_candidate = is_fluid
                existing.size_resolved = size_resolved
                self.vpath_to_node[vpath] = existing
                return existing

            node = VirtualNode(
                vpath=vpath,
                host_path=host_path,
                is_dir=is_dir,
                orig_size=clean_orig,
                virtual_size=clean_virt,
                mtime=clean_mtime,
                fileid=fid,
                fh=fh,
                is_fluid_candidate=is_fluid,
                size_resolved=size_resolved,
                is_ephemeral=is_ephemeral,
                is_synthetic_ro=is_synthetic_ro,
            )
            self.fh_to_node[fh] = node
            self.vpath_to_node[vpath] = node
            return node

    def _host_json(
        self,
        route: str,
        method: str = "GET",
        body: Optional[bytes] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        host_url, token = self.get_conn_fn()
        if not host_url:
            raise IOError("호스트 연결 정보가 없습니다.")
        _, resp_hdrs, raw = self.http_pool.request(
            host_url,
            route,
            method=method,
            token=token,
            body=body,
            extra_headers=extra_headers,
            timeout=timeout,
        )
        if resp_hdrs.get("x-bridge-codec") == "zlib":
            raw = zlib.decompress(raw)
        return json.loads(raw.decode("utf-8"))

    def _sync_host_peaks_for_paths(self, host_paths: List[str], timeout: float = 20.0) -> int:
        """
        호스트 맥에 이미 생성된 피크파일(.pek) 메타데이터를 조회해 리모트 로컬 Premiere Media Cache(.mcdb)에 즉시 매핑한다.
        원본 .pek 본문(수백 MB)은 미리 다운로드하지 않고 /.hs_peaks 가상 노드를 통해 파형 표시 시점에만 온디맨드 스트리밍한다.
        """
        if not host_paths:
            return 0
        try:
            mp = self.get_mount_point_fn()
            unlinked = self.peak_linker.filter_unlinked_paths(mp, host_paths)
            if not unlinked:
                return 0
            mirrored = detect_active_volume_mirrors_for_mount(mp)
            total_applied = 0
            # 대량 경로는 300개 단위 배치로 분할 요청
            for idx in range(0, len(unlinked), 300):
                batch = unlinked[idx : idx + 300]
                res = self._host_json(
                    "/api/fluid/peak-index",
                    method="POST",
                    body=json.dumps({"paths": batch}).encode("utf-8"),
                    timeout=timeout,
                )
                entries = res.get("entries") or []
                if entries:
                    total_applied += self.peak_linker.apply_peak_index_entries(entries, mp, mirrored)
            # 이미 가상 트리에 크기 확정(size_resolved=True)된 노드가 있다면 즉시 .mcdb 를 생성해 커널 캐시 히트 시에도 누락 0건 보장
            with self.lock:
                existing_nodes = [
                    nd
                    for nd in self.vpath_to_node.values()
                    if not nd.is_dir and nd.size_resolved and nd.host_path and self.peak_linker.has_deferred(nd.host_path)
                ]
            for nd in existing_nodes:
                self._materialize_node_peak(nd)
            return total_applied
        except Exception:
            return 0

    def _bg_pull_project_plans_and_headers(self, targets: List[Tuple[str, int, int]]) -> None:
        """
        .prproj 오픈 직후 호스트 병렬 프리워머가 생성하는 영상 플랜과 가상 moov 헤더(758KB -> zlib 14KB)를
        20개 단위 묶음으로 선행 수신하여 Premiere 리링크 직렬 왕복을 0ms 로컬 캐시 히트로 전환한다.
        """
        if not targets:
            return
        host_url, _ = self.get_conn_fn()
        if not host_url:
            return
        pending: List[Tuple[str, int, int]] = []
        for hp, osz, omt in targets:
            if (
                self.fluid_cache.peek_cached_video_plan(host_url, hp, osz, omt) is None
                or not self.fluid_cache.has_local_video_header(host_url, hp, osz, omt)
            ):
                pending.append((hp, osz, omt))
        if not pending:
            return

        meta_by_nfc = {unicodedata.normalize("NFC", hp): (hp, osz, omt) for hp, osz, omt in pending}
        for idx in range(0, len(pending), 20):
            chunk = pending[idx : idx + 20]
            try:
                res = self._host_json(
                    "/api/fluid/plan-header-batch",
                    method="POST",
                    body=json.dumps({"paths": [c[0] for c in chunk], "include_headers": True}).encode("utf-8"),
                    timeout=35.0,
                )
            except Exception:
                return
            items = res.get("items") or {}
            for norm_k, info in items.items():
                orig_meta = meta_by_nfc.get(unicodedata.normalize("NFC", norm_k))
                if not orig_meta:
                    continue
                hp_orig, osz, omt = orig_meta
                pl = info.get("plan")
                if pl:
                    self.fluid_cache.ingest_preloaded_video_plan(host_url, hp_orig, osz, omt, pl, save_disk=True)
                hb64 = info.get("header_b64") or ""
                if hb64:
                    try:
                        self.fluid_cache.ingest_preloaded_video_header(
                            host_url, hp_orig, osz, omt, base64.b64decode(hb64), save_disk=True
                        )
                    except Exception:
                        pass

    def _async_extract_and_register_cuts(self, raw_prproj: bytes, prproj_host_path: str = "") -> None:
        try:
            cuts = extract_prproj_active_cut_inpoints(raw_prproj, max_cuts=420)
            if not cuts:
                return
            self.fluid_cache.register_timeline_cut_inpoints(cuts)
            if not prproj_host_path:
                self._host_json(
                    "/api/fluid/prewarm-cuts",
                    method="POST",
                    body=json.dumps({"cuts": cuts}).encode("utf-8"),
                    timeout=18.0,
                )
        except Exception:
            pass

    def _prime_project_open_bundle(self, all_host_paths: List[str], prproj_host_path: str = "") -> bool:
        """
        .prproj 오픈 시 단 1회의 압축 번들 호출(/api/fluid/project-open-bundle)로
        1) 프로젝트가 참조하는 모든 상위 폴더 트리(~140개)
        2) 호스트 피크파일 인덱스(.pek -> .mcdb)
        3) 기캐시된 모든 영상/WAV 가상 플랜 및 타임라인 실제 컷 시작점(Cut In-Point) 백그라운드 선행 웜업
        을 일괄 적재하여 리링크 직렬 왕복과 컷 전환 시크 스파이크를 함께 제거한다.
        """
        if not all_host_paths:
            return False
        host_url, _ = self.get_conn_fn()
        if not host_url:
            return False
        try:
            bundle = self._host_json(
                "/api/fluid/project-open-bundle",
                method="POST",
                body=json.dumps({"paths": all_host_paths[:1800], "prproj_path": prproj_host_path}).encode("utf-8"),
                timeout=35.0,
            )
            if not bundle.get("ok"):
                return False
        except Exception:
            return False

        now = time.time()
        ts_int = int(now)
        mp = self.get_mount_point_fn()
        mirrored = detect_active_volume_mirrors_for_mount(mp)

        roots_info = bundle.get("roots")
        if isinstance(roots_info, dict) and roots_info.get("ok"):
            with self.lock:
                self._roots_cache = (now, roots_info)
            h_user = roots_info.get("host_user") or "admin"
            h_home = roots_info.get("host_home") or f"/Users/{h_user}"
            u_node = self._register_node(f"/Users/{h_user}", h_home, True, 4096, 4096, ts_int, size_resolved=True)
            vol_children: List[VirtualNode] = []
            for r in roots_info.get("roots", []):
                rpath = r.get("path", "")
                if rpath.startswith("/Volumes/"):
                    vname = Path(rpath).name
                    vol_children.append(
                        self._register_node(f"/Volumes/{vname}", rpath, True, 4096, 4096, ts_int, size_resolved=True)
                    )
            with self.lock:
                self.dir_cache["/Users"] = (now + 135.0, [u_node])
                if vol_children:
                    self.dir_cache["/Volumes"] = (now + 135.0, vol_children)

        peaks_list = bundle.get("peaks") or []
        if peaks_list:
            self.peak_linker.apply_peak_index_entries(peaks_list, mp, mirrored)

        vplans_nfc: Dict[str, Dict[str, Any]] = {
            unicodedata.normalize("NFC", k): v for k, v in (bundle.get("video_plans") or {}).items()
        }
        wplans_nfc: Dict[str, Dict[str, Any]] = {
            unicodedata.normalize("NFC", k): v for k, v in (bundle.get("wav_plans") or {}).items()
        }

        files_list: List[Dict[str, Any]] = bundle.get("files") or []
        bg_ph_targets: List[Tuple[str, int, int]] = []
        expire_ts = now + 240.0

        def _put_preloaded(parent_vp: str, child_name: str, nd: VirtualNode) -> None:
            p_nfc = unicodedata.normalize("NFC", parent_vp.rstrip("/") or "/")
            c_nfc = unicodedata.normalize("NFC", child_name)
            with self.lock:
                self.preloaded_children_by_dir.setdefault(p_nfc, {})[c_nfc] = (expire_ts, nd)

        for finfo in files_list:
            actual_hp = str(finfo.get("path") or "").strip()
            if not actual_hp or not actual_hp.startswith("/"):
                continue
            hp_nfc = unicodedata.normalize("NFC", actual_hp)
            orig_sz = int(finfo.get("size") or 0)
            mt = int(finfo.get("mtime") or ts_int)
            is_d = bool(finfo.get("is_dir"))

            parts = [pt for pt in actual_hp.split("/") if pt]
            if len(parts) < 2:
                continue

            # 상위 모든 중간 디렉토리 노드를 0ms LOOKUP 테이블에 등록
            cur_vp = ""
            for seg in parts[:-1]:
                parent_vp = cur_vp or "/"
                cur_vp = f"{cur_vp}/{seg}"
                if cur_vp in {"/Volumes", "/Users"}:
                    continue
                d_nd = self._register_node(cur_vp, cur_vp, True, 4096, 4096, ts_int, size_resolved=True)
                _put_preloaded(parent_vp, seg, d_nd)

            leaf_name = parts[-1]
            parent_vp = cur_vp or "/"
            leaf_vp = f"{cur_vp}/{leaf_name}"

            if not is_d and hp_nfc in wplans_nfc:
                self.fluid_cache.ingest_preloaded_wav_plan(host_url, actual_hp, orig_sz, mt, wplans_nfc[hp_nfc])

            is_cand = self._is_fluid_video_candidate(leaf_name, is_d, orig_sz)
            disp_sz = orig_sz
            resolved = True

            if leaf_name.lower().endswith(".prproj"):
                disp_sz = compute_deterministic_prproj_virtual_size(orig_sz)
                resolved = True
            elif is_cand:
                pre_pl = vplans_nfc.get(hp_nfc)
                if pre_pl is not None:
                    self.fluid_cache.ingest_preloaded_video_plan(host_url, actual_hp, orig_sz, mt, pre_pl, save_disk=False)
                    cached_plan = pre_pl
                else:
                    cached_plan = self.fluid_cache.peek_cached_video_plan(host_url, actual_hp, orig_sz, mt)
                if cached_plan is not None:
                    disp_sz = int(cached_plan.get("virtual_size") or orig_sz)
                    is_cand = cached_plan.get("mode") == "fluid_jit"
                    resolved = True
                    if is_cand and not self.fluid_cache.has_local_video_header(host_url, actual_hp, orig_sz, mt):
                        bg_ph_targets.append((actual_hp, orig_sz, mt))
                else:
                    resolved = False
                    bg_ph_targets.append((actual_hp, orig_sz, mt))

            reg_node = self._register_node(
                leaf_vp,
                actual_hp,
                is_d,
                orig_sz,
                disp_sz,
                mt,
                is_fluid=is_cand,
                size_resolved=resolved,
            )
            _put_preloaded(parent_vp, leaf_name, reg_node)
            if resolved and not is_d and self.peak_linker.has_deferred(actual_hp):
                self._materialize_node_peak(reg_node, mirrored_volumes=mirrored)

        with self.lock:
            existing_nodes = [
                nd
                for nd in self.vpath_to_node.values()
                if not nd.is_dir and nd.size_resolved and nd.host_path and self.peak_linker.has_deferred(nd.host_path)
            ]
        for nd in existing_nodes:
            self._materialize_node_peak(nd, mirrored_volumes=mirrored)

        if bg_ph_targets:
            self._bg_bundle_pool.submit(self._bg_pull_project_plans_and_headers, bg_ph_targets)
        return True

    def _load_translated_prproj(
        self, host_path: str, orig_size: int, mtime: int, target_virtual_size: int = 0
    ) -> bytes:
        det_sz = target_virtual_size if target_virtual_size > 0 else compute_deterministic_prproj_virtual_size(orig_size)
        with self.lock:
            hit = self.prproj_read_cache.get(host_path)
            if hit and hit[0] == mtime and hit[1] == orig_size and len(hit[2]) == det_sz:
                self.prproj_read_cache.move_to_end(host_path)
                return hit[2]

        def _fetch_prproj() -> bytes:
            with self.lock:
                hit2 = self.prproj_read_cache.get(host_path)
                if hit2 and hit2[0] == mtime and hit2[1] == orig_size and len(hit2[2]) == det_sz:
                    return hit2[2]
            host_url, token = self.get_conn_fn()
            q = urllib.parse.urlencode({"path": host_path})
            _, _, raw = self.http_pool.request(host_url, f"/api/fs/stream?{q}", token=token, timeout=25.0)
            # .prproj 오픈 시 폴더 트리 + 피크파일(.mcdb) + 가상 컨테이너 플랜을 단일 압축 번들로 일괄 선행 적재!
            all_paths = extract_prproj_all_host_paths(raw)
            if all_paths:
                if not self._prime_project_open_bundle(all_paths, prproj_host_path=host_path):
                    media_only = [p for p in all_paths if Path(p).suffix.lower() in PEAK_CAPABLE_EXTENSIONS]
                    if media_only:
                        self._sync_host_peaks_for_paths(media_only, timeout=22.0)
                self._bg_bundle_pool.submit(self._async_extract_and_register_cuts, raw, host_path)
            mp = self.get_mount_point_fn()
            translated = translate_prproj_bytes_on_read(
                raw,
                mp,
                target_premiere_major=self.local_premiere_major,
                target_virtual_size=det_sz,
            )
            with self.lock:
                self.prproj_read_cache[host_path] = (mtime, orig_size, translated)
                while len(self.prproj_read_cache) > 24:
                    self.prproj_read_cache.popitem(last=False)
            return translated

        return self.sf.do(f"prproj:{host_path}:{mtime}:{orig_size}:{det_sz}", _fetch_prproj)

    def _get_roots_info(self) -> Dict[str, Any]:
        now = time.time()
        with self.lock:
            if self._roots_cache and (now - self._roots_cache[0]) < 60.0:
                return self._roots_cache[1]
        data = self.sf.do("roots_info", lambda: self._host_json("/api/fs/roots", timeout=10.0))
        with self.lock:
            self._roots_cache = (now, data)
        return data

    def get_node_by_fh(self, fh: bytes) -> Optional[VirtualNode]:
        with self.lock:
            node = self.fh_to_node.get(fh)
            if node is None:
                return None
            if node.is_ephemeral and fh in self.ephemeral_bytes:
                sz = len(self.ephemeral_bytes[fh])
                node.orig_size = sz
                node.virtual_size = sz
                return node
            if fh in self.write_buffers:
                stg_path, _ = self.write_buffers[fh]
                if stg_path.is_file():
                    sz = stg_path.stat().st_size
                    node.orig_size = sz
                    node.virtual_size = sz
            return node

    def list_dir(self, dir_node: VirtualNode, force_refresh: bool = False) -> List[VirtualNode]:
        if not dir_node.is_dir:
            return []
        now = time.time()
        vp = dir_node.vpath
        with self.lock:
            if not force_refresh:
                cached = self.dir_cache.get(vp)
                if cached and (now - cached[0]) < DIR_CACHE_TTL_SEC:
                    return cached[1]
                err_cached = self.dir_error_until.get(vp)
                if err_cached and now < err_cached[0]:
                    raise err_cached[1]

        def _fetch_dir() -> List[VirtualNode]:
            with self.lock:
                if not force_refresh:
                    cached2 = self.dir_cache.get(vp)
                    if cached2 and (time.time() - cached2[0]) < DIR_CACHE_TTL_SEC:
                        return cached2[1]

            children: List[VirtualNode] = []
            ts_int = int(time.time())
            host_url, _ = self.get_conn_fn()

            if vp == "/":
                children = [
                    self._register_node("/Volumes", "", True, 4096, 4096, ts_int, size_resolved=True),
                    self._register_node("/Users", "", True, 4096, 4096, ts_int, size_resolved=True),
                ]
            elif vp == "/.hs_peaks":
                return []
            elif vp == "/Users":
                roots = self._get_roots_info()
                h_user = roots.get("host_user") or "admin"
                h_home = roots.get("host_home") or f"/Users/{h_user}"
                children = [self._register_node(f"/Users/{h_user}", h_home, True, 4096, 4096, ts_int, size_resolved=True)]
            elif vp == "/Volumes":
                roots = self._get_roots_info()
                for r in roots.get("roots", []):
                    rpath = r.get("path", "")
                    if rpath.startswith("/Volumes/"):
                        vname = Path(rpath).name
                        children.append(
                            self._register_node(f"/Volumes/{vname}", rpath, True, 4096, 4096, ts_int, size_resolved=True)
                        )
            else:
                target_hp = dir_node.host_path or vp
                q = urllib.parse.urlencode({"path": target_hp})
                try:
                    listing = self._host_json(f"/api/fs/list?{q}", timeout=12.0)
                except Exception as exc:
                    with self.lock:
                        self.dir_error_until[vp] = (time.time() + 10.0, exc)
                    raise
                bg_media_candidates: List[str] = []
                for ent in listing.get("entries", []):
                    ename = ent.get("name", "")
                    if not ename or ename in {".", ".."}:
                        continue
                    is_d = ent.get("kind") == "dir"
                    child_vp = f"{vp.rstrip('/')}/{ename}"
                    child_hp = ent.get("path") or f"{target_hp.rstrip('/')}/{ename}"
                    orig_sz = int(ent.get("size") or 0)
                    mt = int(ent.get("mtime") or ts_int)

                    if not is_d and orig_sz > 0:
                        sfx = Path(ename).suffix.lower()
                        if sfx in STREAMABLE_EXTENSIONS or sfx in AUDIO_PREFETCH_EXTENSIONS:
                            bg_media_candidates.append(child_hp)

                    is_cand = self._is_fluid_video_candidate(ename, is_d, orig_sz)
                    disp_sz = orig_sz
                    resolved = True

                    if ename.lower().endswith(".prproj"):
                        disp_sz = compute_deterministic_prproj_virtual_size(orig_sz)
                        resolved = True
                    elif is_cand:
                        cached_plan = self.fluid_cache.peek_cached_video_plan(host_url, child_hp, orig_sz, mt)
                        if cached_plan is not None:
                            disp_sz = int(cached_plan.get("virtual_size") or orig_sz)
                            is_cand = cached_plan.get("mode") == "fluid_jit"
                            resolved = True
                        else:
                            resolved = False

                    reg_node = self._register_node(
                        child_vp,
                        child_hp,
                        is_d,
                        orig_sz,
                        disp_sz,
                        mt,
                        is_fluid=is_cand,
                        size_resolved=resolved,
                    )
                    if resolved and not is_d and self.peak_linker.has_deferred(child_hp):
                        self._materialize_node_peak(reg_node)
                    children.append(reg_node)
                if bg_media_candidates:
                    self._bg_peak_pool.submit(self._sync_host_peaks_for_paths, bg_media_candidates, 12.0)

            with self.lock:
                self.dir_error_until.pop(vp, None)
                self.dir_cache[vp] = (time.time(), children)
            return children

        return self.sf.do(f"dir:{vp}", _fetch_dir)

    def _is_volume_root(self, vpath: str) -> bool:
        parts = [p for p in vpath.split("/") if p]
        return len(parts) == 2 and parts[0] == "Volumes"

    def lookup(self, dir_node: VirtualNode, name: str) -> Optional[VirtualNode]:
        if name == ".":
            return dir_node
        if name == "..":
            if dir_node.vpath == "/":
                return self.root_node
            parent_vp = str(Path(dir_node.vpath).parent)
            with self.lock:
                ph = self.vpath_to_node.get(parent_vp)
                if ph:
                    return ph
            return self.root_node

        # 1) macOS Spotlight 및 TimeMachine 백그라운드 크롤링 즉시 차단 가상 파일
        if name in SYNTHETIC_INDEX_BLOCKERS and (dir_node.vpath == "/" or self._is_volume_root(dir_node.vpath)):
            svp = f"{dir_node.vpath.rstrip('/')}/{name}" if dir_node.vpath != "/" else f"/{name}"
            return self._register_node(svp, "", False, 0, 0, dir_node.mtime, size_resolved=True, is_synthetic_ro=True)

        # 1-B) 호스트 피크파일(.pek) 온디맨드 가상 스트리밍 디렉토리 (/.hs_peaks)
        if dir_node.vpath == "/" and name == ".hs_peaks":
            return self.peaks_dir_node
        if dir_node.vpath == "/.hs_peaks":
            pinfo = self.peak_linker.get_virtual_pek_info(name)
            if pinfo is None:
                return None
            psz = int(pinfo.get("size") or 0)
            pmt = int(pinfo.get("mtime") or 0)
            if psz <= 0:
                try:
                    q = urllib.parse.urlencode({"id": pinfo["pek_id"]})
                    st = self._host_json(f"/api/fluid/peak-stat?{q}", timeout=6.0)
                    if not st.get("ok") or not st.get("exists"):
                        return None
                    psz = int(st.get("size") or 0)
                    pmt = int(st.get("mtime") or int(time.time()))
                except Exception:
                    return None
            return self._register_node(
                f"/.hs_peaks/{name}",
                f"{pinfo['pek_id']}|{pinfo['cs']}",
                False,
                psz,
                psz,
                pmt,
                size_resolved=True,
                is_synthetic_ro=True,
            )

        # 2) macOS AppleDouble (._*) 메타파일은 로컬 메모리에서만 즉시 응답 (0ms, 호스트 NAS 오염 및 불필요한 WAN 요청 0건)
        if name.startswith("._"):
            with self.lock:
                return self.ephemeral_apple_double.get((dir_node.vpath, name))

        # 3) 불필요한 macOS 시스템 정크 탐색 즉시 차단
        if name in MACOS_JUNK_NAMES or name.startswith(MACOS_JUNK_PREFIXES):
            return None

        # 4) .prproj 오픈 시 선행 적재된 에셋/상위폴더 맵에서 0ms 직결 매칭 (수천 개 비참조 형제 파일이 있는 폴더의 /api/fs/list 호출 생략!)
        target_nfc = unicodedata.normalize("NFC", name)
        matched: Optional[VirtualNode] = None
        has_fresh_dir_cache = False
        now_lkp = time.time()
        dir_vp_nfc = unicodedata.normalize("NFC", dir_node.vpath.rstrip("/") or "/")
        with self.lock:
            dc_hit = self.dir_cache.get(dir_node.vpath)
            if dc_hit and (now_lkp - dc_hit[0]) < DIR_CACHE_TTL_SEC:
                has_fresh_dir_cache = True
            else:
                pre_map = self.preloaded_children_by_dir.get(dir_vp_nfc)
                if pre_map:
                    pre_item = pre_map.get(target_nfc)
                    if pre_item and pre_item[0] > now_lkp:
                        matched = pre_item[1]

        if matched is None:
            children = self.list_dir(dir_node)
            for ch in children:
                cname = ch.vpath.rsplit("/", 1)[-1]
                if cname == name or unicodedata.normalize("NFC", cname) == target_nfc:
                    matched = ch
                    break

        # 숨김 점(.)으로 시작하는 실제 폴더/파일(list_dir에서 기본 숨김 처리된 항목)만 예외적으로 1회 stat 조회 후 캐싱
        if matched is None and name.startswith(".") and dir_node.vpath not in {"/", "/Volumes", "/Users"}:
            cand_vp = f"{dir_node.vpath.rstrip('/')}/{name}"
            now_ts = time.time()
            with self.lock:
                matched = self.vpath_to_node.get(cand_vp)
                neg_ts = self.neg_dot_cache.get(cand_vp, 0.0)
            if matched is None and (now_ts - neg_ts) > 30.0:
                base_hp = dir_node.host_path or dir_node.vpath
                cand_hp = f"{base_hp.rstrip('/')}/{name}"
                try:
                    q = urllib.parse.urlencode({"path": cand_hp})
                    st = self._host_json(f"/api/fs/stat?{q}", timeout=8.0)
                    if st.get("ok") and st.get("exists"):
                        actual_hp = st.get("path") or cand_hp
                        actual_name = actual_hp.rsplit("/", 1)[-1]
                        is_d = bool(st.get("is_dir"))
                        orig_sz = int(st.get("size") or 0)
                        mt = int(st.get("mtime") or now_ts)
                        is_pr = actual_name.lower().endswith(".prproj")
                        v_sz = compute_deterministic_prproj_virtual_size(orig_sz) if is_pr else orig_sz
                        matched = self._register_node(
                            f"{dir_node.vpath.rstrip('/')}/{actual_name}",
                            actual_hp,
                            is_d,
                            orig_sz,
                            v_sz,
                            mt,
                            is_fluid=self._is_fluid_video_candidate(actual_name, is_d, orig_sz),
                            size_resolved=not self._is_fluid_video_candidate(actual_name, is_d, orig_sz),
                        )
                    else:
                        with self.lock:
                            self.neg_dot_cache[cand_vp] = now_ts
                except Exception:
                    with self.lock:
                        self.neg_dot_cache[cand_vp] = now_ts

        if matched is not None and not matched.is_dir:
            if not matched.size_resolved:
                self._ensure_node_size_resolved(matched)
            elif self.peak_linker.has_deferred(matched.host_path):
                self._materialize_node_peak(matched)
        return matched

    # ---------- 파일 읽기 / 쓰기 / 생성 / 삭제 / 이름변경 ----------

    def read_node(self, node: VirtualNode, offset: int, count: int) -> bytes:
        if node.is_dir or count <= 0:
            return b""
        if node.vpath.startswith("/.hs_peaks/") and "|" in node.host_path:
            pek_id, target_cs = node.host_path.split("|", 1)
            host_url, token = self.get_conn_fn()
            return self.fluid_cache.read_virtual_peak(
                host_url=host_url,
                token=token,
                pek_id=pek_id,
                target_cs=target_cs,
                total_size=node.virtual_size,
                offset=offset,
                count=count,
            )
        if node.is_synthetic_ro:
            return b""

        if node.is_ephemeral:
            with self.lock:
                buf = self.ephemeral_bytes.get(node.fh)
                if not buf or offset >= len(buf):
                    return b""
                return bytes(buf[offset : offset + count])

        with self.lock:
            wbuf = self.write_buffers.get(node.fh)
        if wbuf and wbuf[0].is_file():
            with wbuf[0].open("rb") as sf:
                sf.seek(offset)
                return sf.read(count)

        cname = node.vpath.rsplit("/", 1)[-1]
        if cname.lower().endswith(".prproj"):
            target_vsz = node.virtual_size if node.size_resolved and node.virtual_size > 0 else compute_deterministic_prproj_virtual_size(node.orig_size)
            data = self._load_translated_prproj(node.host_path, node.orig_size, node.mtime, target_virtual_size=target_vsz)
            with self.lock:
                node.virtual_size = len(data)
                node.size_resolved = True
            if offset >= len(data):
                return b""
            return data[offset : offset + count]

        host_url, token = self.get_conn_fn()
        if self._is_fluid_video_candidate(cname, False, node.orig_size):
            if not node.size_resolved:
                self._ensure_node_size_resolved(node)
            return self.fluid_cache.read_virtual_video(
                host_url=host_url,
                token=token,
                host_path=node.host_path,
                orig_size=node.orig_size,
                mtime=node.mtime,
                offset=offset,
                count=count,
            )

        if cname.lower().endswith(".wav") and node.orig_size >= FLUID_WAV_MIN_BYTES:
            return self.fluid_cache.read_virtual_wav(
                host_url=host_url,
                token=token,
                host_path=node.host_path,
                orig_size=node.orig_size,
                mtime=node.mtime,
                offset=offset,
                count=count,
            )

        return self.fluid_cache.read_raw_range(
            host_url=host_url,
            token=token,
            host_path=node.host_path,
            orig_size=node.orig_size,
            mtime=node.mtime,
            offset=offset,
            count=count,
        )

    def _ensure_staging_file(self, node: VirtualNode, truncate_zero: bool = False) -> Path:
        with self.lock:
            existing = self.write_buffers.get(node.fh)
            if existing and existing[0].is_file():
                if truncate_zero:
                    existing[0].write_bytes(b"")
                    self.write_buffers[node.fh] = (existing[0], True)
                    node.orig_size = 0
                    node.virtual_size = 0
                return existing[0]

        stg = self.fluid_cache.staging_dir / f"stg_{node.fileid}.bin"
        if truncate_zero or node.orig_size == 0:
            stg.write_bytes(b"")
        else:
            try:
                cur_bytes = self.read_node(node, 0, min(node.virtual_size, 64 * 1024 * 1024))
                stg.write_bytes(cur_bytes)
            except Exception:
                stg.write_bytes(b"")

        with self.lock:
            self.write_buffers[node.fh] = (stg, True)
        return stg

    def _upsert_dir_cache_child(self, dir_vpath: str, child: VirtualNode) -> None:
        cname = child.vpath.rsplit("/", 1)[-1]
        p_nfc = unicodedata.normalize("NFC", dir_vpath.rstrip("/") or "/")
        c_nfc = unicodedata.normalize("NFC", cname)
        with self.lock:
            if p_nfc in self.preloaded_children_by_dir:
                self.preloaded_children_by_dir[p_nfc][c_nfc] = (time.time() + 240.0, child)
            cached = self.dir_cache.get(dir_vpath)
            if not cached:
                return
            ts, items = cached
            filtered = [x for x in items if x.vpath.rsplit("/", 1)[-1] != cname]
            filtered.append(child)
            self.dir_cache[dir_vpath] = (ts, filtered)

    def _remove_dir_cache_child(self, dir_vpath: str, name: str) -> None:
        target_nfc = unicodedata.normalize("NFC", name)
        p_nfc = unicodedata.normalize("NFC", dir_vpath.rstrip("/") or "/")
        with self.lock:
            pre_map = self.preloaded_children_by_dir.get(p_nfc)
            if pre_map:
                pre_map.pop(target_nfc, None)
            cached = self.dir_cache.get(dir_vpath)
            if not cached:
                return
            ts, items = cached
            filtered = [
                x
                for x in items
                if x.vpath.rsplit("/", 1)[-1] != name
                and unicodedata.normalize("NFC", x.vpath.rsplit("/", 1)[-1]) != target_nfc
            ]
            self.dir_cache[dir_vpath] = (ts, filtered)

    def create_file(self, dir_node: VirtualNode, name: str) -> VirtualNode:
        if dir_node.vpath in {"/", "/Volumes", "/Users", "/.hs_peaks"}:
            raise PermissionError("루트 가상 폴더에는 파일을 직접 생성할 수 없습니다.")

        now = int(time.time())
        child_vp = f"{dir_node.vpath.rstrip('/')}/{name}"

        # AppleDouble (._*) 사이드카는 호스트로 전송하지 않고 로컬 메모리에서만 초고속 처리
        if name.startswith("._"):
            node = self._register_node(child_vp, "", False, 0, 0, now, size_resolved=True, is_ephemeral=True)
            with self.lock:
                self.ephemeral_apple_double[(dir_node.vpath, name)] = node
                self.ephemeral_bytes[node.fh] = bytearray()
            return node

        base_hp = dir_node.host_path or dir_node.vpath
        child_hp = f"{base_hp.rstrip('/')}/{name}"
        self._host_json(
            "/api/fs/touch",
            method="POST",
            body=json.dumps({"path": child_hp, "truncate": True}).encode("utf-8"),
        )
        node = self._register_node(child_vp, child_hp, False, 0, 0, now, is_fluid=False, size_resolved=True)
        self._ensure_staging_file(node, truncate_zero=True)
        with self.lock:
            self.prproj_read_cache.pop(child_hp, None)
        self._upsert_dir_cache_child(dir_node.vpath, node)
        return node

    def write_file_chunk(self, node: VirtualNode, offset: int, data: bytes, sync_immediately: bool = False) -> int:
        if node.is_dir or node.is_synthetic_ro:
            raise PermissionError("읽기 전용 항목입니다.")

        if node.is_ephemeral:
            with self.lock:
                buf = self.ephemeral_bytes.setdefault(node.fh, bytearray())
                end = offset + len(data)
                if end > len(buf):
                    buf.extend(b"\x00" * (end - len(buf)))
                buf[offset:end] = data
                node.orig_size = len(buf)
                node.virtual_size = len(buf)
                node.mtime = int(time.time())
            return len(data)

        if self._is_fluid_video_candidate(node.vpath.rsplit("/", 1)[-1], False, node.orig_size) and node.fh not in self.write_buffers:
            raise PermissionError("스트리밍 원본 영상은 읽기 전용으로 보호됩니다.")

        stg = self._ensure_staging_file(node, truncate_zero=False)
        with self.lock:
            with stg.open("r+b" if stg.is_file() else "wb") as f:
                f.seek(offset)
                f.write(data)
            sz = stg.stat().st_size
            node.orig_size = sz
            node.virtual_size = sz
            node.size_resolved = True
            node.mtime = int(time.time())
            self.write_buffers[node.fh] = (stg, True)

        if sync_immediately:
            self.commit_node(node)
        return len(data)

    def truncate_node(self, node: VirtualNode, new_size: int) -> None:
        if node.is_dir or node.is_synthetic_ro:
            return
        if node.is_ephemeral:
            with self.lock:
                buf = self.ephemeral_bytes.setdefault(node.fh, bytearray())
                if new_size < len(buf):
                    del buf[new_size:]
                elif new_size > len(buf):
                    buf.extend(b"\x00" * (new_size - len(buf)))
                node.orig_size = len(buf)
                node.virtual_size = len(buf)
            return

        stg = self._ensure_staging_file(node, truncate_zero=(new_size == 0))
        if new_size > 0:
            with self.lock:
                with stg.open("r+b") as f:
                    f.truncate(new_size)
                node.orig_size = new_size
                node.virtual_size = new_size
                node.size_resolved = True
        self.commit_node(node)

    def commit_node(self, node: VirtualNode) -> None:
        if node.is_ephemeral or node.is_synthetic_ro:
            return
        with self.lock:
            wbuf = self.write_buffers.get(node.fh)
            if not wbuf or not wbuf[1] or not wbuf[0].is_file():
                return
            stg_path = wbuf[0]
            raw = stg_path.read_bytes()

        should_restore = node.host_path.lower().endswith(".prproj")
        if not should_restore and len(raw) > 32:
            if raw[:2] == b"\x1f\x8b" or b"<PremiereData" in raw[:512]:
                should_restore = True

        upload_bytes = restore_prproj_bytes_on_write(raw, self.get_mount_point_fn()) if should_restore else raw

        total_len = len(upload_bytes)
        if total_len == 0:
            self._host_json(
                "/api/fs/touch",
                method="POST",
                body=json.dumps({"path": node.host_path, "truncate": True}).encode("utf-8"),
            )
        else:
            sent = 0
            idx = 0
            while sent < total_len:
                chunk = upload_bytes[sent : sent + UPLOAD_CHUNK_SIZE]
                q = urllib.parse.urlencode(
                    {
                        "path": node.host_path,
                        "offset": str(sent),
                        "truncate": "1" if idx == 0 else "0",
                    }
                )
                self._host_json(
                    f"/api/fs/write-bytes?{q}",
                    method="POST",
                    body=chunk,
                    extra_headers={"Content-Type": "application/octet-stream"},
                    timeout=60.0,
                )
                sent += len(chunk)
                idx += 1

        with self.lock:
            self.write_buffers[node.fh] = (stg_path, False)
            self.prproj_read_cache.pop(node.host_path, None)

    def mkdir(self, dir_node: VirtualNode, name: str) -> VirtualNode:
        base_hp = dir_node.host_path or dir_node.vpath
        res = self._host_json(
            "/api/fs/mkdir",
            method="POST",
            body=json.dumps({"parent_path": base_hp, "folder_name": name}).encode("utf-8"),
        )
        created_hp = res.get("created_path") or f"{base_hp.rstrip('/')}/{name}"
        child_vp = f"{dir_node.vpath.rstrip('/')}/{name}"
        node = self._register_node(child_vp, created_hp, True, 4096, 4096, int(time.time()), size_resolved=True)
        self._upsert_dir_cache_child(dir_node.vpath, node)
        return node

    def remove(self, dir_node: VirtualNode, name: str) -> None:
        if name.startswith("._"):
            with self.lock:
                eph = self.ephemeral_apple_double.pop((dir_node.vpath, name), None)
                if eph:
                    self.ephemeral_bytes.pop(eph.fh, None)
                    self.fh_to_node.pop(eph.fh, None)
                    self.vpath_to_node.pop(eph.vpath, None)
            return

        target = self.lookup(dir_node, name)
        if target and target.fh in self.write_buffers:
            with self.lock:
                stg, _ = self.write_buffers.pop(target.fh)
                stg.unlink(missing_ok=True)
        base_hp = dir_node.host_path or dir_node.vpath
        target_hp = target.host_path if target else f"{base_hp.rstrip('/')}/{name}"
        self._host_json(
            "/api/fs/remove",
            method="POST",
            body=json.dumps({"path": target_hp}).encode("utf-8"),
        )
        self._remove_dir_cache_child(dir_node.vpath, name)
        with self.lock:
            self.prproj_read_cache.pop(target_hp, None)
            if target:
                self.vpath_to_node.pop(target.vpath, None)
                self.fh_to_node.pop(target.fh, None)

    def rename(self, from_dir: VirtualNode, from_name: str, to_dir: VirtualNode, to_name: str) -> None:
        if from_name.startswith("._") or to_name.startswith("._"):
            with self.lock:
                eph = self.ephemeral_apple_double.pop((from_dir.vpath, from_name), None)
                if eph and to_name.startswith("._"):
                    self.ephemeral_apple_double[(to_dir.vpath, to_name)] = eph
                elif eph:
                    self.ephemeral_bytes.pop(eph.fh, None)
            return

        src_node = self.lookup(from_dir, from_name)
        if src_node:
            self.commit_node(src_node)
            with self.lock:
                wbuf = self.write_buffers.pop(src_node.fh, None)
                if wbuf:
                    wbuf[0].unlink(missing_ok=True)

        from_base = from_dir.host_path or from_dir.vpath
        to_base = to_dir.host_path or to_dir.vpath
        src_hp = src_node.host_path if src_node else f"{from_base.rstrip('/')}/{from_name}"
        dst_hp = f"{to_base.rstrip('/')}/{to_name}"

        self._host_json(
            "/api/fs/rename",
            method="POST",
            body=json.dumps({"src_path": src_hp, "dst_path": dst_hp}).encode("utf-8"),
        )
        self._remove_dir_cache_child(from_dir.vpath, from_name)
        with self.lock:
            self.dir_cache.pop(to_dir.vpath, None)
            self.prproj_read_cache.pop(src_hp, None)
            self.prproj_read_cache.pop(dst_hp, None)
            if src_node:
                self.vpath_to_node.pop(src_node.vpath, None)
                self.fh_to_node.pop(src_node.fh, None)


# ==================== 로컬 루프백 NFSv3 + MOUNTv3 TCP 서버 (이중 우선순위 풀 & RPC XID 캐시) ====================


class LocalLoopbackNFSServer:
    def __init__(self, vfs: HostBidirectionalFS):
        self.vfs = vfs
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port: int = self.sock.getsockname()[1]
        self._stop_event = threading.Event()

        # 메타데이터 요청(파인더 탐색, GETATTR, LOOKUP)과 대용량 데이터 읽기(READ/WRITE)를 완전히 분리하여 탐색 멈춤 0% 보장
        self._meta_pool = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="nfs_meta")
        self._io_pool = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="nfs_io")

        # 변경 RPC(CREATE/MKDIR/REMOVE/RENAME/SETATTR) 중복 재전송 보호 캐시
        self._xid_lock = threading.Lock()
        self._xid_cache: "collections.OrderedDict[int, bytes]" = collections.OrderedDict()

        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._meta_pool.shutdown(wait=False)
        self._io_pool.shutdown(wait=False)

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()
            except OSError:
                break

    def _recv_exact(self, conn: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = conn.recv(n - len(buf))
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_rpc_record(self, conn: socket.socket) -> Optional[bytes]:
        parts: List[bytes] = []
        while True:
            hdr = self._recv_exact(conn, 4)
            if not hdr:
                return None
            val = struct.unpack(">I", hdr)[0]
            last_frag = bool(val & 0x80000000)
            frag_len = val & 0x7FFFFFFF
            if frag_len > 32 * 1024 * 1024:
                return None
            frag = self._recv_exact(conn, frag_len)
            if frag is None:
                return None
            parts.append(frag)
            if last_frag:
                return b"".join(parts)

    def _peek_proc(self, rec: bytes) -> Tuple[int, int]:
        if len(rec) < 24:
            return 0, 0
        prog, _vers, proc = struct.unpack(">III", rec[12:24])
        return prog, proc

    def _client_loop(self, conn: socket.socket) -> None:
        write_lock = threading.Lock()
        try:
            while not self._stop_event.is_set():
                rec = self._read_rpc_record(conn)
                if rec is None:
                    break
                prog, proc = self._peek_proc(rec)
                if prog == NFS_PROG and proc in (NFSPROC3_READ, NFSPROC3_WRITE, NFSPROC3_COMMIT):
                    self._io_pool.submit(self._dispatch_and_send, conn, write_lock, rec)
                else:
                    self._meta_pool.submit(self._dispatch_and_send, conn, write_lock, rec)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch_and_send(self, conn: socket.socket, write_lock: threading.Lock, rec: bytes) -> None:
        try:
            reply = self._handle_rpc_call(rec)
            if not reply:
                return
            framed = struct.pack(">I", 0x80000000 | len(reply)) + reply
            with write_lock:
                conn.sendall(framed)
        except OSError:
            pass
        except Exception:
            pass

    def _pack_fattr3(self, w: XDRWriter, node: VirtualNode) -> None:
        w.pack_uint(NF3DIR if node.is_dir else NF3REG)
        is_readonly_root = node.vpath in {"/", "/Volumes", "/Users", "/.hs_peaks"}
        if node.is_dir:
            mode = 0o555 if is_readonly_root else 0o775
        else:
            ro_file = node.is_synthetic_ro or (node.is_fluid_candidate and node.fh not in self.vfs.write_buffers)
            mode = 0o444 if ro_file else 0o664
        w.pack_uint(mode)
        w.pack_uint(2 if node.is_dir else 1)
        w.pack_uint(self.vfs.uid)
        w.pack_uint(self.vfs.gid)
        w.pack_uint64(node.virtual_size)
        w.pack_uint64(node.virtual_size)
        w.pack_uint(0)
        w.pack_uint(0)
        w.pack_uint64(self.vfs.fsid)
        w.pack_uint64(node.fileid)
        for _ in range(3):
            w.pack_uint(node.mtime)
            w.pack_uint(0)

    def _pack_post_op_attr(self, w: XDRWriter, node: Optional[VirtualNode]) -> None:
        if node is None:
            w.pack_bool(False)
        else:
            w.pack_bool(True)
            self._pack_fattr3(w, node)

    def _pack_wcc_data(self, w: XDRWriter, dir_node: Optional[VirtualNode]) -> None:
        w.pack_bool(False)
        self._pack_post_op_attr(w, dir_node)

    def _handle_rpc_call(self, rec: bytes) -> bytes:
        r = XDRReader(rec)
        xid = r.unpack_uint()
        msg_type = r.unpack_uint()
        if msg_type != RPC_CALL:
            return b""
        _rpcvers = r.unpack_uint()
        prog = r.unpack_uint()
        _vers = r.unpack_uint()
        proc = r.unpack_uint()
        _cred_flavor = r.unpack_uint()
        _cred_body = r.unpack_opaque()
        _verf_flavor = r.unpack_uint()
        _verf_body = r.unpack_opaque()

        is_mutating = prog == NFS_PROG and proc in {
            NFSPROC3_SETATTR,
            NFSPROC3_CREATE,
            NFSPROC3_MKDIR,
            NFSPROC3_REMOVE,
            NFSPROC3_RENAME,
        }
        if is_mutating:
            with self._xid_lock:
                dup = self._xid_cache.get(xid)
                if dup is not None:
                    return dup

        w = XDRWriter()
        w.pack_uint(xid)
        w.pack_uint(RPC_REPLY)
        w.pack_uint(MSG_ACCEPTED)
        w.pack_uint(0)
        w.pack_opaque(b"")

        if prog == MOUNT_PROG:
            w.pack_uint(SUCCESS)
            self._handle_mount(proc, r, w)
            return w.getvalue()

        if prog == NFS_PROG:
            if proc not in {
                NFSPROC3_NULL,
                NFSPROC3_GETATTR,
                NFSPROC3_SETATTR,
                NFSPROC3_LOOKUP,
                NFSPROC3_ACCESS,
                NFSPROC3_READ,
                NFSPROC3_WRITE,
                NFSPROC3_CREATE,
                NFSPROC3_MKDIR,
                NFSPROC3_REMOVE,
                NFSPROC3_RENAME,
                NFSPROC3_READDIR,
                NFSPROC3_READDIRPLUS,
                NFSPROC3_FSSTAT,
                NFSPROC3_FSINFO,
                NFSPROC3_PATHCONF,
                NFSPROC3_COMMIT,
            }:
                w.pack_uint(PROC_UNAVAIL)
                return w.getvalue()
            w.pack_uint(SUCCESS)
            self._handle_nfs3(proc, r, w)
            out = w.getvalue()
            if is_mutating:
                with self._xid_lock:
                    self._xid_cache[xid] = out
                    while len(self._xid_cache) > 512:
                        self._xid_cache.popitem(last=False)
            return out

        w.pack_uint(PROG_UNAVAIL)
        return w.getvalue()

    def _handle_mount(self, proc: int, r: XDRReader, w: XDRWriter) -> None:
        if proc == MNTPROC_NULL:
            return
        if proc == MNTPROC_MNT:
            _dirpath = r.unpack_string()
            w.pack_uint(0)
            w.pack_opaque(self.vfs.root_node.fh)
            w.pack_uint(1)
            w.pack_uint(1)
            return
        if proc == MNTPROC_UMNT:
            _ = r.unpack_string()
            return

    def _handle_nfs3(self, proc: int, r: XDRReader, w: XDRWriter) -> None:
        if proc == NFSPROC3_NULL:
            return

        if proc == NFSPROC3_GETATTR:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                return
            if not node.is_dir and not node.size_resolved:
                self.vfs._ensure_node_size_resolved(node)
            w.pack_uint(NFS3_OK)
            self._pack_fattr3(w, node)
            return

        if proc == NFSPROC3_SETATTR:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            new_size = r.skip_sattr3()
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                if new_size is not None and not node.is_dir:
                    self.vfs.truncate_node(node, new_size)
                w.pack_uint(NFS3_OK)
                self._pack_wcc_data(w, node)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, node)
            return

        if proc == NFSPROC3_ACCESS:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            requested = r.unpack_uint()
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_post_op_attr(w, None)
                return
            is_ro = (
                node.vpath in {"/", "/Volumes", "/Users", "/.hs_peaks"}
                or node.is_synthetic_ro
                or (not node.is_dir and node.is_fluid_candidate and node.fh not in self.vfs.write_buffers)
            )
            allowed_mask = 0x23 if is_ro else 0x3F
            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, node)
            w.pack_uint(requested & allowed_mask)
            return

        if proc == NFSPROC3_LOOKUP:
            dir_node = self.vfs.get_node_by_fh(r.unpack_opaque())
            name = r.unpack_string()
            if not dir_node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_post_op_attr(w, None)
                return
            if not dir_node.is_dir:
                w.pack_uint(NFS3ERR_NOTDIR)
                self._pack_post_op_attr(w, dir_node)
                return
            try:
                child = self.vfs.lookup(dir_node, name)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_post_op_attr(w, dir_node)
                return
            except FileNotFoundError:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_post_op_attr(w, dir_node)
                return
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_post_op_attr(w, dir_node)
                return
            if not child:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_post_op_attr(w, dir_node)
                return
            w.pack_uint(NFS3_OK)
            w.pack_opaque(child.fh)
            self._pack_post_op_attr(w, child)
            self._pack_post_op_attr(w, dir_node)
            return

        if proc == NFSPROC3_READ:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            offset = r.unpack_uint64()
            count = min(r.unpack_uint(), 1048576)
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_post_op_attr(w, None)
                return
            if node.is_dir:
                w.pack_uint(NFS3ERR_ISDIR)
                self._pack_post_op_attr(w, node)
                return
            try:
                data = self.vfs.read_node(node, offset, count)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_post_op_attr(w, node)
                return
            except FileNotFoundError:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_post_op_attr(w, node)
                return
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_post_op_attr(w, node)
                return
            eof = (offset + len(data)) >= node.virtual_size
            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, node)
            w.pack_uint(len(data))
            w.pack_bool(eof)
            w.pack_opaque(data)
            return

        if proc == NFSPROC3_WRITE:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            offset = r.unpack_uint64()
            _count = r.unpack_uint()
            stable = r.unpack_uint()
            data = r.unpack_opaque()
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                written = self.vfs.write_file_chunk(node, offset, data, sync_immediately=(stable != 0))
                w.pack_uint(NFS3_OK)
                self._pack_wcc_data(w, node)
                w.pack_uint(written)
                w.pack_uint(2 if stable != 0 else 0)
                w.pack_fixed(b"HSFLUID3")
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, node)
            return

        if proc == NFSPROC3_COMMIT:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            _offset = r.unpack_uint64()
            _count = r.unpack_uint()
            if not node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                self.vfs.commit_node(node)
                w.pack_uint(NFS3_OK)
                self._pack_wcc_data(w, node)
                w.pack_fixed(b"HSFLUID3")
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, node)
            return

        if proc == NFSPROC3_CREATE:
            dir_node = self.vfs.get_node_by_fh(r.unpack_opaque())
            name = r.unpack_string()
            create_mode = r.unpack_uint()
            if create_mode in (0, 1):
                r.skip_sattr3()
            else:
                r.pos += 8
            if not dir_node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                created = self.vfs.create_file(dir_node, name)
                w.pack_uint(NFS3_OK)
                w.pack_bool(True)
                w.pack_opaque(created.fh)
                self._pack_post_op_attr(w, created)
                self._pack_wcc_data(w, dir_node)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, dir_node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, dir_node)
            return

        if proc == NFSPROC3_MKDIR:
            dir_node = self.vfs.get_node_by_fh(r.unpack_opaque())
            name = r.unpack_string()
            r.skip_sattr3()
            if not dir_node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                created = self.vfs.mkdir(dir_node, name)
                w.pack_uint(NFS3_OK)
                w.pack_bool(True)
                w.pack_opaque(created.fh)
                self._pack_post_op_attr(w, created)
                self._pack_wcc_data(w, dir_node)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, dir_node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, dir_node)
            return

        if proc == NFSPROC3_REMOVE:
            dir_node = self.vfs.get_node_by_fh(r.unpack_opaque())
            name = r.unpack_string()
            if not dir_node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, None)
                return
            try:
                self.vfs.remove(dir_node, name)
                w.pack_uint(NFS3_OK)
                self._pack_wcc_data(w, dir_node)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, dir_node)
            except FileNotFoundError:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_wcc_data(w, dir_node)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, dir_node)
            return

        if proc == NFSPROC3_RENAME:
            from_dir = self.vfs.get_node_by_fh(r.unpack_opaque())
            from_name = r.unpack_string()
            to_dir = self.vfs.get_node_by_fh(r.unpack_opaque())
            to_name = r.unpack_string()
            if not from_dir or not to_dir:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_wcc_data(w, from_dir)
                self._pack_wcc_data(w, to_dir)
                return
            try:
                self.vfs.rename(from_dir, from_name, to_dir, to_name)
                w.pack_uint(NFS3_OK)
                self._pack_wcc_data(w, from_dir)
                self._pack_wcc_data(w, to_dir)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_wcc_data(w, from_dir)
                self._pack_wcc_data(w, to_dir)
            except FileNotFoundError:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_wcc_data(w, from_dir)
                self._pack_wcc_data(w, to_dir)
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_wcc_data(w, from_dir)
                self._pack_wcc_data(w, to_dir)
            return

        if proc in (NFSPROC3_READDIR, NFSPROC3_READDIRPLUS):
            is_plus = proc == NFSPROC3_READDIRPLUS
            dir_node = self.vfs.get_node_by_fh(r.unpack_opaque())
            cookie = r.unpack_uint64()
            r.pos += 8
            if is_plus:
                _dircount = r.unpack_uint()
            maxcount = max(4096, r.unpack_uint())

            if not dir_node:
                w.pack_uint(NFS3ERR_STALE)
                self._pack_post_op_attr(w, None)
                return
            if not dir_node.is_dir:
                w.pack_uint(NFS3ERR_NOTDIR)
                self._pack_post_op_attr(w, dir_node)
                return

            try:
                children = self.vfs.list_dir(dir_node)
            except PermissionError:
                w.pack_uint(NFS3ERR_ACCES)
                self._pack_post_op_attr(w, dir_node)
                return
            except FileNotFoundError:
                w.pack_uint(NFS3ERR_NOENT)
                self._pack_post_op_attr(w, dir_node)
                return
            except Exception:
                w.pack_uint(NFS3ERR_IO)
                self._pack_post_op_attr(w, dir_node)
                return

            parent_node = self.vfs.root_node if dir_node.vpath == "/" else (
                self.vfs.vpath_to_node.get(str(Path(dir_node.vpath).parent)) or self.vfs.root_node
            )
            entries: List[Tuple[int, str, VirtualNode]] = [
                (1, ".", dir_node),
                (2, "..", parent_node),
            ]
            for idx, ch in enumerate(children, start=3):
                entries.append((idx, ch.vpath.rsplit("/", 1)[-1], ch))

            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, dir_node)
            w.pack_fixed(b"\x00" * 8)

            budget = maxcount - 256
            used = 0
            eof = True
            for ck, ename, enode in entries:
                if ck <= cookie:
                    continue
                est = 160 + len(ename.encode("utf-8", errors="surrogateescape"))
                if used > 0 and (used + est) > budget:
                    eof = False
                    break
                w.pack_bool(True)
                w.pack_uint64(enode.fileid)
                w.pack_string(ename)
                w.pack_uint64(ck)
                if is_plus:
                    # RFC 1813 표준: 이미 크기가 확정된 항목만 즉시 fattr3+fh를 포함하고,
                    # 아직 가상 크기가 미확정인 영상/.prproj는 LOOKUP 시점에 정확한 가상 크기로 최초 1회 등록되게 함!
                    if enode.size_resolved:
                        self._pack_post_op_attr(w, enode)
                        w.pack_bool(True)
                        w.pack_opaque(enode.fh)
                    else:
                        w.pack_bool(False)
                        w.pack_bool(False)
                used += est

            w.pack_bool(False)
            w.pack_bool(eof)
            return

        if proc == NFSPROC3_FSSTAT:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, node or self.vfs.root_node)
            total_b = 32 * (1024**4)
            free_b = 16 * (1024**4)
            w.pack_uint64(total_b)
            w.pack_uint64(free_b)
            w.pack_uint64(free_b)
            w.pack_uint64(10_000_000)
            w.pack_uint64(9_000_000)
            w.pack_uint64(9_000_000)
            w.pack_uint(0)
            return

        if proc == NFSPROC3_FSINFO:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, node or self.vfs.root_node)
            io_sz = 131072
            w.pack_uint(io_sz)
            w.pack_uint(io_sz)
            w.pack_uint(4096)
            w.pack_uint(io_sz)
            w.pack_uint(io_sz)
            w.pack_uint(4096)
            w.pack_uint(32768)
            w.pack_uint64(0x7FFFFFFFFFFFFFFF)
            w.pack_uint(1)
            w.pack_uint(0)
            w.pack_uint(0x001B)
            return

        if proc == NFSPROC3_PATHCONF:
            node = self.vfs.get_node_by_fh(r.unpack_opaque())
            w.pack_uint(NFS3_OK)
            self._pack_post_op_attr(w, node or self.vfs.root_node)
            w.pack_uint(32767)
            w.pack_uint(255)
            w.pack_bool(True)
            w.pack_bool(False)
            w.pack_bool(True)
            w.pack_bool(True)
            return


# ==================== 가상 로컬 드라이브 마운트 매니저 ====================


class VirtualDriveManager:
    def __init__(self, state_dir: Path, mount_base_dir: Optional[Path] = None):
        self.state_dir = state_dir
        self.mount_base_dir = mount_base_dir or (Path.home() / "Movies" / "HS_HostDrive")
        self.lock = threading.RLock()

        self.host_url: str = ""
        self.token: str = ""
        self.host_label: str = ""
        self.mount_point: Optional[Path] = None
        self.exact_mirrors: List[str] = []

        self.http_pool = HostKeepAlivePool()
        self.fluid_cache = RemoteFluidCache(self.state_dir / "fluid_cache_v35", self.http_pool)
        self.vfs = HostBidirectionalFS(
            get_conn_fn=lambda: (self.host_url, self.token),
            get_mount_point_fn=lambda: self.mount_point or self.mount_base_dir,
            fluid_cache=self.fluid_cache,
            http_pool=self.http_pool,
        )
        self.server: Optional[LocalLoopbackNFSServer] = None
        self.last_error: str = ""

    def set_quality_policy(self, policy: str) -> Dict[str, Any]:
        if policy in {"auto", "high", "balanced", "turbo", "ultra_low"}:
            self.fluid_cache.quality_policy = policy
        return self.get_status()

    def _is_os_mounted(self, mp: Optional[Path]) -> bool:
        if mp is None:
            return False
        try:
            res = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=3)
            mp_str = str(mp.resolve())
            mp_raw = str(mp)
            for line in res.stdout.splitlines():
                if f" on {mp_str} (" in line or f" on {mp_raw} (" in line:
                    return True
        except Exception:
            pass
        return False

    def _detect_existing_exact_mirrors(self, mp: Optional[Path]) -> List[str]:
        if mp is None:
            return []
        found: List[str] = []
        vol_dir = mp / "Volumes"
        if vol_dir.is_dir():
            try:
                for ch in vol_dir.iterdir():
                    sys_vol = Path("/Volumes") / ch.name
                    if sys_vol.is_symlink():
                        try:
                            if sys_vol.resolve() == ch.resolve():
                                found.append(str(sys_vol))
                        except OSError:
                            pass
            except OSError:
                pass
        return found

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            mounted = self.server is not None and self._is_os_mounted(self.mount_point)
            mirrors = self._detect_existing_exact_mirrors(self.mount_point) if mounted else []
            return {
                "mounted": mounted,
                "mount_point": str(self.mount_point) if (mounted and self.mount_point) else "",
                "host_url": self.host_url if mounted else "",
                "host_label": self.host_label if mounted else "",
                "exact_mirrors": mirrors,
                "nfs_port": self.server.port if (mounted and self.server) else 0,
                "last_error": self.last_error,
                "cache": self.fluid_cache.get_metrics(),
                "peak_links": self.vfs.peak_linker.get_metrics(),
            }

    def mount_host_drive(self, host_url: str, token: str = "") -> Dict[str, Any]:
        clean_url = host_url.strip().rstrip("/")
        if not clean_url:
            raise ValueError("호스트 주소가 비어 있습니다.")

        with self.lock:
            if self.server is not None and self.mount_point is not None and self._is_os_mounted(self.mount_point):
                if self.host_url == clean_url:
                    self.token = token
                    return self.get_status()
                self.unmount()

            self.host_url = clean_url
            self.token = token
            self.http_pool.close_all()
            self.vfs.reset_caches()

            host_slug = "HostMac"
            try:
                _, _, raw_info = self.http_pool.request(clean_url, "/api/auth/info", token=token, timeout=8.0)
                info = json.loads(raw_info.decode("utf-8"))
                raw_name = (info.get("hostname") or "").replace(".local", "").strip()
                if raw_name:
                    host_slug = re.sub(r"[^\w가-힣\-]+", "_", raw_name)
            except Exception:
                pass

            self.host_label = host_slug
            mp = self.mount_base_dir / host_slug
            if self._is_os_mounted(mp):
                subprocess.run(["/sbin/umount", "-f", str(mp)], capture_output=True)
            mp.mkdir(parents=True, exist_ok=True)
            self.mount_point = mp

            nfs_srv = LocalLoopbackNFSServer(self.vfs)
            # soft 옵션을 제거하고 intr(인터럽트 가능 하드 마운트) + 넉넉한 타임아웃/속성 캐시를 부여하여
            # 대용량 프로젝트 로딩 시 파인더 창 끊김이나 ETIMEDOUT/EIO 발생을 원천 차단한다.
            opts_candidates = [
                (
                    f"rw,vers=3,tcp,port={nfs_srv.port},mountport={nfs_srv.port},"
                    f"nolocks,locallocks,rsize=131072,wsize=131072,readahead=0,"
                    f"acregmin=30,acregmax=120,acdirmin=20,acdirmax=90,"
                    f"intr,timeo=600,retrans=5,noatime"
                ),
                (
                    f"rw,vers=3,tcp,port={nfs_srv.port},mountport={nfs_srv.port},"
                    f"nolocks,locallocks,rsize=131072,wsize=131072,readahead=0,"
                    f"acregmin=30,acregmax=120,acdirmin=20,acdirmax=90,"
                    f"intr,timeo=600,retrans=5"
                ),
            ]
            proc = None
            for opts in opts_candidates:
                proc = subprocess.run(
                    ["/sbin/mount_nfs", "-o", opts, "127.0.0.1:/", str(mp)],
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                if proc.returncode == 0:
                    break

            if not proc or proc.returncode != 0:
                nfs_srv.stop()
                err = ((proc.stderr if proc else "") or (proc.stdout if proc else "") or "mount_nfs 실행 실패").strip()
                self.last_error = err
                raise RuntimeError(f"가상 로컬 드라이브 마운트 실패: {err}")

            self.server = nfs_srv
            self.last_error = ""
            return self.get_status()

    def enable_exact_path_mirrors(self) -> Dict[str, Any]:
        st = self.get_status()
        if not st["mounted"] or not self.mount_point:
            raise RuntimeError("먼저 호스트 드라이브를 마운트해 주세요.")

        roots = self.vfs._get_roots_info()
        cmds: List[str] = []
        for r in roots.get("roots", []):
            rpath = r.get("path", "")
            if rpath.startswith("/Volumes/"):
                vname = Path(rpath).name
                local_vol = Path("/Volumes") / vname
                mapped_target = self.mount_point / "Volumes" / vname
                if local_vol.is_symlink():
                    try:
                        if local_vol.resolve() == mapped_target.resolve():
                            continue
                    except OSError:
                        pass
                if local_vol.exists() and not local_vol.is_symlink():
                    continue
                esc_src = str(mapped_target).replace('"', '\\"')
                esc_dst = str(local_vol).replace('"', '\\"')
                cmds.append(f'ln -sfn "{esc_src}" "{esc_dst}"')

        if cmds:
            joined = " && ".join(cmds)
            apple_script = f'do shell script "{joined.replace(chr(34), chr(92) + chr(34))}" with administrator privileges'
            res = subprocess.run(["/usr/bin/osascript", "-e", apple_script], capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError("동일 경로(/Volumes) 미러 생성이 취소되었거나 권한 승인에 실패했습니다.")
            # 미러가 새로 활성화되었으므로 기존 .prproj 경로 변환 캐시를 즉시 비워 다음 열기부터 /Volumes/NAS 네이티브 경로로 노출!
            self.vfs.reset_caches()

        return self.get_status()

    def unmount(self) -> Dict[str, Any]:
        with self.lock:
            if self.mount_point and self._is_os_mounted(self.mount_point):
                subprocess.run(["/sbin/umount", str(self.mount_point)], capture_output=True)
                if self._is_os_mounted(self.mount_point):
                    subprocess.run(["/usr/sbin/diskutil", "unmount", "force", str(self.mount_point)], capture_output=True)
            if self.server is not None:
                self.server.stop()
                self.server = None
            self.http_pool.close_all()
            return self.get_status()

    def clear_cache(self) -> Dict[str, Any]:
        self.fluid_cache.clear()
        return self.get_status()
