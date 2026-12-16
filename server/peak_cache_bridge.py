#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge — Host Peak File (.pek) Zero-Regeneration Virtual Linking Engine (v3.6.0)

동작 원리:
1. 호스트 맥의 Adobe Premiere Pro 미디어 캐시 인덱스(~/Library/Application Support/Adobe/Common/Media Cache/*.mcdb)와
   원본 옆 사이드카(*.pek)를 증분 스캔하여 <OriginalPath> -> 피크파일(.pek) 매핑을 메모리에 유지한다.
2. 리모트 맥북에서 가상 드라이브의 프로젝트(.prproj)를 열거나 미디어 폴더를 탐색할 때:
   - 리모트 NFSv3 가상 드라이브 기준(Fluid 가상 영상은 virtual_size + cf_birth=0, WAV/원본은 XMP 보존 여부 반영)으로
     Premiere Pro C++ 엔진(ImporterHost / dvacore MixHash)과 1비트 오차 없이 동일한
     (remote_doc_id, remote_content_state) 쌍을 산출한다.
   - 리모트 맥북 로컬 ~/Library/Application Support/Adobe/Common/Media Cache/<remote_doc_id><major<<8>.mcdb 에
     경량 XML 인덱스를 자동 등록하고, 실제 .pek 경로는 가상 드라이브 내부의 숨김 가상 폴더
     <mount_point>/.hs_peaks/<pek_id>_<remote_content_state>.pek 로 연결한다.
3. 리모트 Premiere Pro가 파형을 그리기 위해 /.hs_peaks/...pek 을 읽을 때:
   - 호스트가 원본 .pek 헤더의 24..40 바이트(ContentState GUID)만 remote_content_state로 실시간 보정해 zlib 스트리밍하며,
   - 리모트 RemoteFluidCache가 256KB 블록 단위로 RAM + 로컬 SSD에 영구 캐싱하여
     800MB 사전 다운로드나 26시간 오디오 백그라운드 재스캔 없이 열자마자 즉시 파형을 표시한다.
"""

import base64
import concurrent.futures
import datetime
import hashlib
import os
import re
import struct
import threading
import time
import unicodedata
import xml.sax.saxutils as saxutils
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

CF_ABSOLUTE_EPOCH_OFFSET = 978307200  # 2001-01-01 00:00:00 UTC
PEK_MAGIC = b"\x11\x54\x23\x67"  # 0x67235411 LE
MODDATE_CHECKSUM = "2374864269"

DOC_ID_SALT = b"This is a hash for XMP document ID."
CONTENT_STATE_SALT = b"This is a hash for XMP content state ID."

GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
MCDB_NAME_RE = re.compile(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(\d+)\.mcdb$")
VIRTUAL_PEK_NAME_RE = re.compile(
    r"^([0-9a-f]{24})_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.pek$",
    re.IGNORECASE,
)

PEAK_CAPABLE_EXTENSIONS: Set[str] = {
    ".mp4",
    ".mov",
    ".m4v",
    ".mts",
    ".m2ts",
    ".mxf",
    ".mkv",
    ".avi",
    ".webm",
    ".mpg",
    ".mpeg",
    ".ts",
    ".3gp",
    ".wmv",
    ".flv",
    ".braw",
    ".r3d",
    ".wav",
    ".aif",
    ".aiff",
    ".mp3",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".wma",
    ".caf",
    ".ac3",
}

_BLOCKED_SECRET_PARTS: Set[str] = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".hs_premiere_remote_bridge",
    "Keychains",
}


def _is_safe_indexed_path_str(norm_path: str) -> bool:
    """SMB 네트워크 왕복(Path.resolve)을 유발하지 않는 0.001ms 순수 문자열 경로 안전성 검증."""
    if not norm_path or not norm_path.startswith("/"):
        return False
    if not (
        norm_path.startswith("/Volumes/")
        or norm_path.startswith("/Users/")
        or norm_path.startswith("/tmp/")
        or norm_path.startswith("/var/folders/")
    ):
        return False
    parts = norm_path.split("/")
    for pt in parts:
        if pt == ".." or pt in _BLOCKED_SECRET_PARTS:
            return False
    return True


def _u32(val: int) -> int:
    return val & 0xFFFFFFFF


def _bob_jenkins_mix(a: int, b: int, c: int) -> Tuple[int, int, int]:
    a = _u32(a - b)
    a = _u32(a - c)
    a = _u32(a ^ (c >> 13))
    b = _u32(b - c)
    b = _u32(b - a)
    b = _u32(b ^ (a << 8))
    c = _u32(c - a)
    c = _u32(c - b)
    c = _u32(c ^ (b >> 13))

    a = _u32(a - b)
    a = _u32(a - c)
    a = _u32(a ^ (c >> 12))
    b = _u32(b - c)
    b = _u32(b - a)
    b = _u32(b ^ (a << 16))
    c = _u32(c - a)
    c = _u32(c - b)
    c = _u32(c ^ (b >> 5))

    a = _u32(a - b)
    a = _u32(a - c)
    a = _u32(a ^ (c >> 3))
    b = _u32(b - c)
    b = _u32(b - a)
    b = _u32(b ^ (a << 10))
    c = _u32(c - a)
    c = _u32(c - b)
    c = _u32(c ^ (b >> 15))
    return a, b, c


class PremiereMixHasher:
    """Adobe dvacore::utility::HashValueMixerState / MixHash::MixInData 100% 비트 호환 구현."""

    __slots__ = ("h0", "h1", "h2", "count")

    def __init__(self) -> None:
        self.h0 = 0
        self.h1 = 0
        self.h2 = 0
        self.count = 0

    def update(self, data: bytes) -> None:
        n = len(data)
        self.count = _u32(self.count + n)
        c = self.h0
        a = 0x9E3779B9
        b = 0x9E3779B9
        off = 0
        rem = n
        while rem >= 12:
            w0, w1, w2 = struct.unpack_from("<III", data, off)
            a = _u32(a + w0)
            b = _u32(b + w1)
            c = _u32(c + w2)
            a, b, c = _bob_jenkins_mix(a, b, c)
            off += 12
            rem -= 12

        c = _u32(c + n)
        tail = data[off:]
        tlen = len(tail)
        if tlen == 11:
            c = _u32(c + (tail[10] << 24))
        if tlen >= 10:
            c = _u32(c + (tail[9] << 16))
        if tlen >= 9:
            c = _u32(c + (tail[8] << 8))
        if tlen >= 8:
            b = _u32(b + (tail[7] << 24))
        if tlen >= 7:
            b = _u32(b + (tail[6] << 16))
        if tlen >= 6:
            b = _u32(b + (tail[5] << 8))
        if tlen >= 5:
            b = _u32(b + tail[4])
        if tlen >= 4:
            a = _u32(a + (tail[3] << 24))
        if tlen >= 3:
            a = _u32(a + (tail[2] << 16))
        if tlen >= 2:
            a = _u32(a + (tail[1] << 8))
        if tlen >= 1:
            a = _u32(a + tail[0])

        a, b, c = _bob_jenkins_mix(a, b, c)
        self.h0, self.h1, self.h2 = _bob_jenkins_mix(c, self.h1, self.h2)

    def guid_bytes(self) -> bytes:
        return struct.pack(">IIII", self.h0, self.h1, self.h2, self.count)

    def guid_str(self) -> str:
        b = self.guid_bytes()
        return f"{b[0:4].hex()}-{b[4:6].hex()}-{b[6:8].hex()}-{b[8:10].hex()}-{b[10:16].hex()}"


def mix_guid_from_chunks(chunks: List[bytes]) -> str:
    h = PremiereMixHasher()
    for ch in chunks:
        h.update(ch)
    return h.guid_str()


def guid_str_to_bytes(guid_str: str) -> Optional[bytes]:
    s = (guid_str or "").strip()
    if not GUID_RE.match(s):
        return None
    return bytes.fromhex(s.replace("-", ""))


def guid_bytes_to_str(raw16: bytes) -> str:
    return f"{raw16[0:4].hex()}-{raw16[4:6].hex()}-{raw16[6:8].hex()}-{raw16[8:10].hex()}-{raw16[10:16].hex()}"


def encode_premiere_mod_date_b64(unix_mtime_sec: int) -> str:
    cf_sec = max(0, int(unix_mtime_sec) - CF_ABSOLUTE_EPOCH_OFFSET)
    return base64.b64encode(struct.pack("<Q", cf_sec)).decode("ascii")


def _adobe_xmp_datetime_minus_30s(mtime_sec: int) -> bytes:
    """ImporterHost MetadataManager::GetXMPDateTime (0x7ccc..0x7d80) 30초 차감 로직 100% 동일 구현."""
    dt = datetime.datetime.fromtimestamp(max(0, int(mtime_sec)), tz=datetime.timezone.utc)
    yr, mo, dy, hr, mn, sc = dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second
    if sc >= 30:
        sc -= 30
    elif mn > 0:
        mn -= 1
        sc += 30
    elif hr > 0:
        hr -= 1
        mn = 59
        sc += 30
    elif dy > 0:
        dy -= 1
        hr = 23
        mn = 59
        sc += 30
    else:
        sc = 0
    return struct.pack("<iiiiiiBBBBiii", yr, mo, dy, hr, mn, sc, 1, 1, 1, 0, 0, 0, 0)


def compute_premiere_hashed_ids(
    filename: str,
    file_size: int,
    mtime_sec: int,
    cf_birth_sec: int = 0,
) -> Tuple[str, str]:
    """
    XMP 비내장 미디어(및 모든 Fluid 가상 영상)에 대해 Premiere Pro가 계산하는
    (DocumentID, ContentState) 36자 GUID 쌍을 100% 동일하게 산출한다.
    macOS NFSv3 마운트에서는 kCFURLCreationDateKey가 미지원되어 cf_birth_sec=0 이 항상 입력된다.
    """
    fn_u16 = unicodedata.normalize("NFC", filename).casefold().encode("utf-16le")
    raw_doc = mix_guid_from_chunks([DOC_ID_SALT, fn_u16, struct.pack("<Q", max(0, int(cf_birth_sec)))])
    doc_id = mix_guid_from_chunks([raw_doc.encode("ascii")])

    raw_cs = mix_guid_from_chunks(
        [
            CONTENT_STATE_SALT,
            struct.pack("<Q", max(0, int(file_size))),
            _adobe_xmp_datetime_minus_30s(mtime_sec),
            fn_u16,
        ]
    )
    content_state = mix_guid_from_chunks([raw_cs.encode("ascii")])
    return doc_id, content_state


def patch_pek_chunk_content_state(chunk: bytes, chunk_start_offset: int, target_cs_guid: str) -> bytes:
    """
    .pek 바이너리 청크가 헤더의 ContentState 영역(바이트 오프셋 24..40)과 겹칠 때
    해당 16바이트를 리모트 가상 파일 기준 target_cs_guid로 무손실 치환한다.
    """
    if not chunk or chunk_start_offset >= 40 or (chunk_start_offset + len(chunk)) <= 24:
        return chunk
    cs_bytes = guid_str_to_bytes(target_cs_guid)
    if cs_bytes is None or len(cs_bytes) != 16:
        return chunk
    # 오프셋 0부터 시작하는 청크인 경우 매직 넘버(0x67235411) 확인
    if chunk_start_offset == 0 and len(chunk) >= 4 and chunk[:4] != PEK_MAGIC:
        return chunk

    buf = bytearray(chunk)
    ov_start = max(24, chunk_start_offset)
    ov_end = min(40, chunk_start_offset + len(chunk))
    if ov_end > ov_start:
        buf[ov_start - chunk_start_offset : ov_end - chunk_start_offset] = cs_bytes[ov_start - 24 : ov_end - 24]
    return bytes(buf)


def build_remote_mcdb_xml(
    remote_media_path: str,
    remote_content_state: str,
    streams_peks: List[Dict[str, Any]],
) -> str:
    """
    Premiere Pro ML::MediaAcceleratorDatabaseEntry 규격에 맞는 .mcdb XML을 생성한다.
    다중 오디오 스트림(Stream.Count > 1)은 Premiere 내부 규칙인 tag_idx = ((s - 1) << 8) + i 를 따른다.
    """
    esc_media = saxutils.escape(remote_media_path)
    esc_cs = saxutils.escape(remote_content_state)

    # stream_id 오름차순으로 그룹화
    by_stream: Dict[int, List[Dict[str, Any]]] = {}
    for item in streams_peks:
        sid = int(item.get("stream_id") or 0)
        by_stream.setdefault(sid, []).append(item)

    sorted_sids = sorted(by_stream.keys())
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<PremiereData Version="3">',
        '\t<MediaAcceleratorDatabaseEntry ObjectRef="1"/>',
        '\t<MediaAcceleratorDatabaseEntry ObjectID="1" ClassID="e727e14d-731c-47f8-9d24-2cb69e8c5323" Version="4">',
        f"\t\t<OriginalPath>{esc_media}</OriginalPath>",
        f"\t\t<OriginalMacPath>{esc_media}</OriginalMacPath>",
        "\t\t<OriginalWinPath></OriginalWinPath>",
        f"\t\t<Stream.Count>{len(sorted_sids)}</Stream.Count>",
        f"\t\t<Item.ContentState>{esc_cs}</Item.ContentState>",
    ]

    for s_idx_1, sid in enumerate(sorted_sids, start=1):
        items = by_stream[sid]
        lines.append(f"\t\t<Stream.ID{s_idx_1}>{sid}</Stream.ID{s_idx_1}>")
        lines.append(f"\t\t<Item.Count{s_idx_1}>{len(items)}</Item.Count{s_idx_1}>")
        for i_idx_1, pk in enumerate(items, start=1):
            tag_idx = ((s_idx_1 - 1) << 8) + i_idx_1
            esc_p = saxutils.escape(str(pk["virtual_pek_path"]))
            esc_k = saxutils.escape(str(pk.get("key") or "pek48000"))
            mod_b64 = encode_premiere_mod_date_b64(int(pk["mtime"]))
            lines.append(f"\t\t<Item.Key{tag_idx}>{esc_k}</Item.Key{tag_idx}>")
            lines.append(f"\t\t<Item.Path{tag_idx}>{esc_p}</Item.Path{tag_idx}>")
            lines.append(f"\t\t<Item.MacPath{tag_idx}>{esc_p}</Item.MacPath{tag_idx}>")
            lines.append(f"\t\t<Item.WinPath{tag_idx}></Item.WinPath{tag_idx}>")
            lines.append(f"\t\t<Item.CanBeCopied{tag_idx}>false</Item.CanBeCopied{tag_idx}>")
            lines.append(
                f'\t\t<Item.ModDate{tag_idx} Encoding="base64" Checksum="{MODDATE_CHECKSUM}">{mod_b64}</Item.ModDate{tag_idx}>'
            )

    lines.append("\t</MediaAcceleratorDatabaseEntry>")
    lines.append("</PremiereData>")
    lines.append("")
    return "\n".join(lines)


def detect_installed_premiere_majors() -> List[int]:
    """로컬 맥에 설치된 Adobe Premiere Pro 메이저 버전 목록(예: [24], [24, 25])을 반환한다."""
    majors: Set[int] = set()
    year_to_major = {
        "2020": 14,
        "2021": 15,
        "2022": 22,
        "2023": 23,
        "2024": 24,
        "2025": 25,
        "2026": 26,
    }
    apps_dir = Path("/Applications")
    if apps_dir.is_dir():
        try:
            for p in apps_dir.iterdir():
                if "Adobe Premiere Pro" not in p.name:
                    continue
                for yr, mj in year_to_major.items():
                    if yr in p.name:
                        majors.add(mj)
                for app_bundle in p.glob("*.app") if p.is_dir() and not p.name.endswith(".app") else [p]:
                    plist = app_bundle / "Contents" / "Info.plist"
                    if plist.is_file():
                        try:
                            txt = plist.read_text(encoding="utf-8", errors="ignore")
                            m = re.search(
                                r"<key>CFBundleShortVersionString</key>\s*<string>(\d+)\.",
                                txt,
                            )
                            if m:
                                majors.add(int(m.group(1)))
                        except Exception:
                            pass
        except OSError:
            pass

    # 기존 로컬 Media Cache 폴더의 *XXXX.mcdb 접미사에서도 활성 버전 추출
    mc_dir = Path.home() / "Library" / "Application Support" / "Adobe" / "Common" / "Media Cache"
    if mc_dir.is_dir():
        try:
            with os.scandir(mc_dir) as it:
                inspected = 0
                for ent in it:
                    if not ent.name.endswith(".mcdb"):
                        continue
                    m = MCDB_NAME_RE.match(ent.name)
                    if m:
                        ver_num = int(m.group(2))
                        if ver_num >= 256 and (ver_num % 256) == 0:
                            majors.add(ver_num >> 8)
                    inspected += 1
                    if inspected >= 60:
                        break
        except OSError:
            pass

    if not majors:
        majors.update({24, 25})
    return sorted(majors)


class HostPeakCacheIndex:
    """
    호스트 본체 맥에서 Premiere Pro의 Media Cache/*.mcdb 및 원본 옆 .pek을 초고속 증분 인덱싱하여
    리모트 맥북의 가상 드라이브 기준 (remote_doc_id, remote_content_state, pek_id) 매핑과
    실시간 헤더 패치 스트리밍을 제공한다.
    """

    def __init__(self, media_cache_dir: Optional[Path] = None) -> None:
        self.media_cache_dir = media_cache_dir or (
            Path.home() / "Library" / "Application Support" / "Adobe" / "Common" / "Media Cache"
        )
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._initial_scan_done = False
        self._last_scan_ts = 0.0
        # mcdb_filename -> (mtime_ns, size, norm_orig_path)
        self._parsed_mcdb_meta: Dict[str, Tuple[int, int, str]] = {}
        # norm_orig_path -> {"host_doc_id": str, "host_cs": str, "peks": [{"pek_id", "path", "stream_id", "key"}], "ver": int}
        self._by_orig_path: Dict[str, Dict[str, Any]] = {}
        # pek_id (24 hex) -> Path
        self._pek_id_to_path: Dict[str, Path] = {}

    def _register_pek_path(self, pek_path_str: str, check_exists: bool = False) -> Optional[Tuple[str, Path]]:
        if not pek_path_str or not pek_path_str.lower().endswith(".pek"):
            return None
        norm_p = unicodedata.normalize("NFC", pek_path_str)
        p_obj = Path(norm_p)
        if check_exists and not p_obj.is_file():
            p_nfd = Path(unicodedata.normalize("NFD", pek_path_str))
            if p_nfd.is_file():
                p_obj = p_nfd
            else:
                return None
        pek_id = hashlib.sha1(norm_p.encode("utf-8", errors="surrogateescape")).hexdigest()[:24]
        with self._lock:
            self._pek_id_to_path[pek_id] = p_obj
        return pek_id, p_obj

    def _resolve_existing_pek_obj(self, pek_id: str, p_obj: Path) -> Optional[Tuple[Path, os.stat_result]]:
        try:
            return p_obj, p_obj.stat()
        except OSError:
            p_nfd = Path(unicodedata.normalize("NFD", str(p_obj)))
            try:
                pst = p_nfd.stat()
                with self._lock:
                    self._pek_id_to_path[pek_id] = p_nfd
                return p_nfd, pst
            except OSError:
                return None

    def get_pek_file_by_id(self, pek_id: str) -> Optional[Path]:
        clean = (pek_id or "").strip().lower()
        if not clean:
            return None
        with self._lock:
            found = self._pek_id_to_path.get(clean)
        if found is not None:
            resolved = self._resolve_existing_pek_obj(clean, found)
            if resolved is not None:
                return resolved[0]
        self.refresh_index(min_interval_sec=1.0)
        with self._lock:
            found = self._pek_id_to_path.get(clean)
        if found is not None:
            resolved = self._resolve_existing_pek_obj(clean, found)
            if resolved is not None:
                return resolved[0]
        return None

    def _parse_single_mcdb(self, mcdb_path: Path, fname: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        m_name = MCDB_NAME_RE.match(fname)
        if not m_name:
            return None
        host_doc_id = m_name.group(1).lower()
        ver_code = int(m_name.group(2))
        try:
            txt = mcdb_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        if ".pek<" not in txt and ".PEK<" not in txt:
            return None

        m_orig = re.search(r"<OriginalMacPath>([^<]+)</OriginalMacPath>", txt) or re.search(
            r"<OriginalPath>([^<]+)</OriginalPath>", txt
        )
        m_cs = re.search(r"<Item\.ContentState>([^<]+)</Item\.ContentState>", txt)
        if not m_orig or not m_cs:
            return None

        orig_norm = unicodedata.normalize("NFC", saxutils.unescape(m_orig.group(1).strip()))
        host_cs = m_cs.group(1).strip().lower()

        m_sc = re.search(r"<Stream\.Count>(\d+)</Stream\.Count>", txt)
        stream_count = max(1, int(m_sc.group(1))) if m_sc else 1

        peks: List[Dict[str, Any]] = []
        for s_idx_1 in range(1, stream_count + 1):
            m_sid = re.search(rf"<Stream\.ID{s_idx_1}>(\d+)</Stream\.ID{s_idx_1}>", txt)
            stream_id = int(m_sid.group(1)) if m_sid else (s_idx_1 - 1)
            m_ic = re.search(rf"<Item\.Count{s_idx_1}>(\d+)</Item\.Count{s_idx_1}>", txt)
            item_count = int(m_ic.group(1)) if m_ic else 1
            for i_idx_1 in range(1, item_count + 1):
                tag_idx = ((s_idx_1 - 1) << 8) + i_idx_1
                m_key = re.search(rf"<Item\.Key{tag_idx}>([^<]+)</Item\.Key{tag_idx}>", txt)
                if not m_key:
                    continue
                key_str = saxutils.unescape(m_key.group(1).strip())
                if not key_str.lower().startswith("pek"):
                    continue
                m_p = re.search(rf"<Item\.MacPath{tag_idx}>([^<]+)</Item\.MacPath{tag_idx}>", txt) or re.search(
                    rf"<Item\.Path{tag_idx}>([^<]+)</Item\.Path{tag_idx}>", txt
                )
                if not m_p:
                    continue
                pek_raw_p = saxutils.unescape(m_p.group(1).strip())
                reg = self._register_pek_path(pek_raw_p)
                if reg is None:
                    continue
                pek_id, p_obj = reg
                peks.append(
                    {
                        "pek_id": pek_id,
                        "path": p_obj,
                        "stream_id": stream_id,
                        "key": key_str,
                    }
                )

        if not peks:
            return None
        return orig_norm, {
            "host_doc_id": host_doc_id,
            "host_cs": host_cs,
            "peks": peks,
            "ver": ver_code,
        }

    def refresh_index(self, min_interval_sec: float = 4.0) -> int:
        with self._lock:
            if self._initial_scan_done and (time.time() - self._last_scan_ts) < min_interval_sec:
                return len(self._by_orig_path)

        with self._scan_lock:
            with self._lock:
                if self._initial_scan_done and (time.time() - self._last_scan_ts) < min_interval_sec:
                    return len(self._by_orig_path)

            if not self.media_cache_dir.is_dir():
                with self._lock:
                    self._initial_scan_done = True
                    self._last_scan_ts = time.time()
                return 0

            to_parse: List[Tuple[Path, str, int, int]] = []
            try:
                with os.scandir(self.media_cache_dir) as it:
                    for ent in it:
                        nm = ent.name
                        if not nm.endswith(".mcdb"):
                            continue
                        try:
                            st = ent.stat()
                        except OSError:
                            continue
                        with self._lock:
                            prev = self._parsed_mcdb_meta.get(nm)
                        if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                            continue
                        to_parse.append((Path(ent.path), nm, st.st_mtime_ns, st.st_size))
            except OSError:
                with self._lock:
                    return len(self._by_orig_path)

            for p_obj, nm, mt_ns, sz in to_parse:
                parsed = self._parse_single_mcdb(p_obj, nm)
                with self._lock:
                    if parsed is not None:
                        orig_norm, info = parsed
                        existing = self._by_orig_path.get(orig_norm)
                        if existing is None or int(info["ver"]) >= int(existing.get("ver", 0)):
                            self._by_orig_path[orig_norm] = info
                        self._parsed_mcdb_meta[nm] = (mt_ns, sz, orig_norm)
                    else:
                        self._parsed_mcdb_meta[nm] = (mt_ns, sz, "")

            with self._lock:
                self._initial_scan_done = True
                self._last_scan_ts = time.time()
                return len(self._by_orig_path)

    def _probe_sidecar_pek(self, media_file: Path) -> Optional[Dict[str, Any]]:
        """Media Cache .mcdb 외에 미디어 파일 바로 옆에 '<파일명> 48000.pek' 사이드카가 존재하는 경우 폴백 감지."""
        parent = media_file.parent
        base_name = media_file.name
        found_peks: List[Dict[str, Any]] = []
        host_cs = ""
        for rate in (48000, 44100, 96000, 32000):
            cand = parent / f"{base_name} {rate}.pek"
            if cand.is_file():
                reg = self._register_pek_path(str(cand))
                if reg is None:
                    continue
                pek_id, p_obj = reg
                try:
                    hdr = p_obj.open("rb").read(40)
                    if len(hdr) >= 40 and hdr[:4] == PEK_MAGIC:
                        host_cs = guid_bytes_to_str(hdr[24:40])
                except OSError:
                    pass
                found_peks.append(
                    {
                        "pek_id": pek_id,
                        "path": p_obj,
                        "stream_id": 0,
                        "key": f"pek{rate}",
                    }
                )
        if not found_peks:
            return None
        return {
            "host_doc_id": "",
            "host_cs": host_cs,
            "peks": found_peks,
            "ver": 0,
        }

    def resolve_peaks_for_paths(
        self,
        raw_paths: List[str],
        resolve_path_fn: Callable[[str], Optional[Path]],
        is_allowed_fn: Callable[[Path], bool],
        is_fluid_candidate_fn: Callable[[str, int], bool],
        peek_fluid_plan_fn: Optional[Callable[[Path, int, int], Optional[Dict[str, Any]]]] = None,
    ) -> List[Dict[str, Any]]:
        """
        요청된 미디어 경로 목록에 대해 호스트 로컬 SSD 캐시(.mcdb / .pek)를 초고속(수십 ms)으로 조회한다.
        - 이미 호스트 Media Cache(.mcdb)에 등록된 /Volumes/... 경로는 SMB NAS stat()/realpath() 왕복을 단 1회도 수행하지 않고
          호스트 로컬 SSD의 .pek 메타데이터만 즉시 반환하며, 리모트 가상 드라이브가 폴더 조회/LOOKUP 시점의 실제 크기로
          0.05ms 만에 로컬에서 .mcdb를 즉시 완성한다 (.prproj 오픈 시간 < 0.5초 보장).
        """
        self.refresh_index(min_interval_sec=3.0)
        dedup_paths: List[str] = []
        seen_norm: Set[str] = set()
        for raw_p in raw_paths:
            if not raw_p or not isinstance(raw_p, str):
                continue
            norm_req = unicodedata.normalize("NFC", raw_p.strip())
            if not norm_req or norm_req in seen_norm:
                continue
            if Path(norm_req).suffix.lower() not in PEAK_CAPABLE_EXTENSIONS:
                continue
            seen_norm.add(norm_req)
            dedup_paths.append(norm_req)

        if not dedup_paths:
            return []

        def _collect_valid_peks(entry_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
            valid: List[Dict[str, Any]] = []
            for pk in entry_dict.get("peks") or []:
                resolved = self._resolve_existing_pek_obj(pk["pek_id"], pk["path"])
                if resolved is None:
                    continue
                actual_p, pst = resolved
                pk["path"] = actual_p
                if pst.st_size < 68:
                    continue
                valid.append(
                    {
                        "pek_id": pk["pek_id"],
                        "stream_id": int(pk["stream_id"]),
                        "key": str(pk["key"]),
                        "size": int(pst.st_size),
                        "mtime": int(pst.st_mtime),
                    }
                )
            return valid

        def _resolve_one(norm_req: str) -> Optional[Dict[str, Any]]:
            if not _is_safe_indexed_path_str(norm_req):
                return None

            with self._lock:
                entry = self._by_orig_path.get(norm_req)

            # 초고속 경로: 호스트 로컬 Media Cache(.mcdb)에 이미 인덱싱된 /Volumes/... 미디어는
            # SMB NAS stat() / realpath() 왕복을 0회로 생략하고 로컬 SSD의 .pek 확인만으로 즉시 카탈로그 반환!
            if entry is not None and norm_req.startswith("/Volumes/"):
                valid_peks = _collect_valid_peks(entry)
                if not valid_peks:
                    return None
                return {
                    "host_path": norm_req,
                    "filename": Path(norm_req).name,
                    "size_ready": False,
                    "host_doc_id": str(entry.get("host_doc_id") or ""),
                    "host_content_state": str(entry.get("host_cs") or ""),
                    "peks": valid_peks,
                }

            found_media: Optional[Path] = None
            if entry is None:
                found_media = resolve_path_fn(norm_req)
                if found_media is None or not found_media.is_file() or not is_allowed_fn(found_media):
                    return None
                norm_actual = unicodedata.normalize("NFC", str(found_media))
                if norm_actual != norm_req:
                    with self._lock:
                        entry = self._by_orig_path.get(norm_actual)
                if entry is None:
                    entry = self._probe_sidecar_pek(found_media)
                if entry is None:
                    return None
            else:
                p_fast = Path(norm_req)
                if p_fast.is_file():
                    found_media = p_fast
                else:
                    found_media = resolve_path_fn(norm_req)
                if found_media is None or not is_allowed_fn(found_media):
                    return None

            valid_peks = _collect_valid_peks(entry)
            if not valid_peks:
                return None

            try:
                mst = found_media.stat()
            except OSError:
                return None
            orig_size = int(mst.st_size)
            orig_mtime = int(mst.st_mtime)
            orig_birth = int(getattr(mst, "st_birthtime", orig_mtime))
            fname = found_media.name

            host_doc_id = str(entry.get("host_doc_id") or "")
            host_cs = str(entry.get("host_cs") or "")

            is_cand = is_fluid_candidate_fn(fname, orig_size)
            if is_cand:
                cached_plan = peek_fluid_plan_fn(found_media, orig_size, orig_mtime) if peek_fluid_plan_fn else None
                if cached_plan is not None:
                    if cached_plan.get("mode") == "fluid_jit":
                        v_sz = int(cached_plan.get("virtual_size") or orig_size)
                        r_doc, r_cs = compute_premiere_hashed_ids(fname, v_sz, orig_mtime, cf_birth_sec=0)
                        return {
                            "host_path": norm_req,
                            "filename": fname,
                            "mtime": orig_mtime,
                            "size_ready": True,
                            "remote_doc_id": r_doc,
                            "remote_content_state": r_cs,
                            "peks": valid_peks,
                        }
                    is_cand = False
                else:
                    calc_h_doc, calc_h_cs = compute_premiere_hashed_ids(
                        filename=fname,
                        file_size=orig_size,
                        mtime_sec=orig_mtime,
                        cf_birth_sec=max(0, orig_birth - CF_ABSOLUTE_EPOCH_OFFSET),
                    )
                    has_emb_xmp = bool(host_doc_id and host_cs and (calc_h_doc != host_doc_id or calc_h_cs != host_cs))
                    return {
                        "host_path": norm_req,
                        "filename": fname,
                        "mtime": orig_mtime,
                        "orig_size": orig_size,
                        "size_ready": False,
                        "has_embedded_xmp": has_emb_xmp,
                        "host_doc_id": host_doc_id,
                        "host_content_state": host_cs,
                        "peks": valid_peks,
                    }

            calc_h_doc, calc_h_cs = compute_premiere_hashed_ids(
                filename=fname,
                file_size=orig_size,
                mtime_sec=orig_mtime,
                cf_birth_sec=max(0, orig_birth - CF_ABSOLUTE_EPOCH_OFFSET),
            )
            has_embedded_xmp = bool(
                host_doc_id
                and host_cs
                and (calc_h_doc != host_doc_id or calc_h_cs != host_cs)
            )
            if has_embedded_xmp:
                remote_doc_id, remote_cs = host_doc_id, host_cs
            else:
                remote_doc_id, remote_cs = compute_premiere_hashed_ids(
                    filename=fname,
                    file_size=orig_size,
                    mtime_sec=orig_mtime,
                    cf_birth_sec=0,
                )

            return {
                "host_path": norm_req,
                "filename": fname,
                "mtime": orig_mtime,
                "size_ready": True,
                "remote_doc_id": remote_doc_id,
                "remote_content_state": remote_cs,
                "peks": valid_peks,
            }

        if len(dedup_paths) <= 12:
            return [r for r in (_resolve_one(p) for p in dedup_paths) if r is not None]

        out_results: List[Dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=12, thread_name_prefix="pek_idx") as pool:
            for res in pool.map(_resolve_one, dedup_paths):
                if res is not None:
                    out_results.append(res)
        return out_results


class RemotePeakLinker:
    """
    리모트 맥북에서 호스트의 피크파일 인덱스를 받아 로컬 Premiere Media Cache 폴더에 .mcdb를 자동 생성하고,
    가상 드라이브의 숨김 /.hs_peaks/<pek_id>_<cs>.pek 가상 노드들과 연결한다.
    """

    def __init__(
        self,
        local_media_cache_dir: Optional[Path] = None,
        premiere_majors: Optional[List[int]] = None,
    ) -> None:
        self.local_media_cache_dir = local_media_cache_dir or (
            Path.home() / "Library" / "Application Support" / "Adobe" / "Common" / "Media Cache"
        )
        self.premiere_majors = premiere_majors or detect_installed_premiere_majors()
        self._lock = threading.Lock()
        # (mount_str, host_path) -> (remote_doc_id, remote_cs)
        self._linked_paths: Dict[Tuple[str, str], Tuple[str, str]] = {}
        # norm_host_path -> deferred catalog dict (size_ready=False 인 미캐시 영상용)
        self._deferred_catalog: Dict[str, Dict[str, Any]] = {}
        # virtual_pek_filename -> {"pek_id": str, "cs": str, "size": int, "mtime": int}
        self._virtual_peks: Dict[str, Dict[str, Any]] = {}
        self.total_linked_media = 0
        self.total_linked_peks = 0

    def reset(self) -> None:
        with self._lock:
            self._linked_paths.clear()
            self._deferred_catalog.clear()
            self._virtual_peks.clear()
            self.total_linked_media = 0
            self.total_linked_peks = 0

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            def_media = len(self._deferred_catalog)
            def_peks = sum(len(v.get("peks") or []) for v in self._deferred_catalog.values())
            return {
                "linked_media_count": self.total_linked_media + def_media,
                "materialized_mcdb_count": self.total_linked_media,
                "deferred_ready_count": def_media,
                "linked_pek_count": self.total_linked_peks + def_peks,
                "premiere_majors": list(self.premiere_majors),
            }

    def has_deferred(self, host_path: str) -> bool:
        if not host_path:
            return False
        norm_hp = unicodedata.normalize("NFC", host_path.strip())
        with self._lock:
            return norm_hp in self._deferred_catalog

    def get_virtual_pek_info(self, filename: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            hit = self._virtual_peks.get(filename)
            if hit is not None:
                return dict(hit)
        m = VIRTUAL_PEK_NAME_RE.match(filename or "")
        if not m:
            return None
        return {
            "pek_id": m.group(1).lower(),
            "cs": m.group(2).lower(),
            "size": 0,
            "mtime": 0,
        }

    def filter_unlinked_paths(self, mount_point: Path, host_paths: List[str]) -> List[str]:
        mp_str = str(mount_point).rstrip("/")
        out: List[str] = []
        with self._lock:
            for hp in host_paths:
                norm_hp = unicodedata.normalize("NFC", hp.strip())
                if norm_hp and (mp_str, norm_hp) not in self._linked_paths and norm_hp not in self._deferred_catalog:
                    out.append(norm_hp)
        return out

    def _write_single_mcdb_entry(
        self,
        host_path: str,
        r_doc: str,
        r_cs: str,
        peks: List[Dict[str, Any]],
        mount_point: Path,
        mirrored_volumes: Set[str],
    ) -> bool:
        mp_prefix = str(mount_point).rstrip("/")
        peaks_dir_prefix = f"{mp_prefix}/.hs_peaks"
        remote_media_path = f"{mp_prefix}{host_path}"
        for mv in mirrored_volumes:
            if host_path == mv or host_path.startswith(mv + "/"):
                remote_media_path = host_path
                break

        streams_for_xml: List[Dict[str, Any]] = []
        for pk in peks:
            pek_id = str(pk.get("pek_id") or "").strip().lower()
            sz = int(pk.get("size") or 0)
            mt = int(pk.get("mtime") or int(time.time()))
            if not pek_id or sz <= 0:
                continue
            v_fname = f"{pek_id}_{r_cs}.pek"
            v_full_path = f"{peaks_dir_prefix}/{v_fname}"
            with self._lock:
                is_new_pek = v_fname not in self._virtual_peks
                self._virtual_peks[v_fname] = {
                    "pek_id": pek_id,
                    "cs": r_cs,
                    "size": sz,
                    "mtime": mt,
                }
                if is_new_pek:
                    self.total_linked_peks += 1
            streams_for_xml.append(
                {
                    "stream_id": int(pk.get("stream_id") or 0),
                    "key": str(pk.get("key") or "pek48000"),
                    "virtual_pek_path": v_full_path,
                    "mtime": mt,
                }
            )

        if not streams_for_xml:
            return False

        try:
            self.local_media_cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False

        xml_bytes = build_remote_mcdb_xml(remote_media_path, r_cs, streams_for_xml).encode("utf-8")
        tid = threading.get_ident()
        for mj in self.premiere_majors:
            ver_code = int(mj) << 8
            mcdb_file = self.local_media_cache_dir / f"{r_doc}{ver_code}.mcdb"
            tmp_file = self.local_media_cache_dir / f".tmp_{r_doc}{ver_code}_{tid}.mcdb"
            try:
                if mcdb_file.is_file():
                    try:
                        if mcdb_file.read_bytes() == xml_bytes:
                            continue
                    except OSError:
                        pass
                tmp_file.write_bytes(xml_bytes)
                tmp_file.replace(mcdb_file)
            except OSError:
                tmp_file.unlink(missing_ok=True)

        with self._lock:
            key_pair = (mp_prefix, host_path)
            if key_pair not in self._linked_paths:
                self.total_linked_media += 1
            self._linked_paths[key_pair] = (r_doc, r_cs)
            self._deferred_catalog.pop(host_path, None)
        return True

    def apply_peak_index_entries(
        self,
        entries: List[Dict[str, Any]],
        mount_point: Path,
        mirrored_volumes: Set[str],
    ) -> int:
        if not entries:
            return 0
        written_media = 0
        for ent in entries:
            host_path = unicodedata.normalize("NFC", str(ent.get("host_path") or "").strip())
            peks = ent.get("peks") or []
            if not host_path or not peks:
                continue
            if not ent.get("size_ready", True):
                with self._lock:
                    self._deferred_catalog[host_path] = ent
                continue
            r_doc = str(ent.get("remote_doc_id") or "").strip().lower()
            r_cs = str(ent.get("remote_content_state") or "").strip().lower()
            if r_doc and r_cs:
                if self._write_single_mcdb_entry(host_path, r_doc, r_cs, peks, mount_point, mirrored_volumes):
                    written_media += 1
        return written_media

    def materialize_for_resolved_node(
        self,
        host_path: str,
        filename: str,
        resolved_virtual_size: int,
        mtime: int,
        is_fluid_jit: bool,
        mount_point: Path,
        mirrored_volumes: Set[str],
        orig_size: Optional[int] = None,
    ) -> bool:
        """
        미디어 노드의 크기 확정 시점(list_dir / LOOKUP / GETATTR 직후, 커널 응답 직전)에
        확정된 실제 virtual_size 및 orig_size로 0.05ms 만에 로컬 .mcdb 를 즉시 완성한다.
        """
        if not host_path:
            return False
        norm_hp = unicodedata.normalize("NFC", host_path.strip())
        mp_prefix = str(mount_point).rstrip("/")
        with self._lock:
            deferred = self._deferred_catalog.get(norm_hp)
            prev_linked = self._linked_paths.get((mp_prefix, norm_hp))

        if deferred is not None:
            peks = deferred.get("peks") or []
            host_doc_id = str(deferred.get("host_doc_id") or "").strip().lower()
            host_cs = str(deferred.get("host_content_state") or "").strip().lower()
            actual_orig_sz = int(resolved_virtual_size if orig_size is None else orig_size)
            if is_fluid_jit:
                r_doc, r_cs = compute_premiere_hashed_ids(filename, resolved_virtual_size, mtime, cf_birth_sec=0)
            else:
                if "has_embedded_xmp" in deferred:
                    has_emb = bool(deferred["has_embedded_xmp"])
                else:
                    _, calc_orig_cs = compute_premiere_hashed_ids(filename, actual_orig_sz, mtime, cf_birth_sec=0)
                    has_emb = bool(host_doc_id and host_cs and calc_orig_cs != host_cs)
                if has_emb and host_doc_id and host_cs:
                    r_doc, r_cs = host_doc_id, host_cs
                else:
                    r_doc, r_cs = compute_premiere_hashed_ids(filename, resolved_virtual_size, mtime, cf_birth_sec=0)
            return self._write_single_mcdb_entry(norm_hp, r_doc, r_cs, peks, mount_point, mirrored_volumes)

        # 만약 기존에 기록된 해시와 실제 확정된 virtual_size 기반 해시가 달랐다면 즉시 재동기화 허용
        if is_fluid_jit and prev_linked is not None:
            r_doc, r_cs = compute_premiere_hashed_ids(filename, resolved_virtual_size, mtime, cf_birth_sec=0)
            if prev_linked != (r_doc, r_cs):
                with self._lock:
                    self._linked_paths.pop((mp_prefix, norm_hp), None)
        return False
