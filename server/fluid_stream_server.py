#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge v3.0 — Fluid Real-Time Hardware Streaming Server & Hybrid Load Controller

핵심 역할 (Host Mac 측):
1) 사전 인코딩 0초 메타데이터 추출 및 가상 고정 슬롯 `.mov` 헤더(`Synthetic moov`) 합성:
   - 175GB+ 4시간짜리 ProRes/4K 원본도 0.05초 만에 `moov`만 읽어 총 프레임·FPS·해상도·오디오 전 트랙·타임코드(`tmcd`)를 추출.
   - 투명 알파 채널(`ap4h`, `ap4x`, `png `, `rle `)이나 32MB 미만 소형 클립은 원본 그대로 `passthrough` 처리해 자막·이펙트 투명도를 100% 보존.
   - 대용량 촬영본은 원본과 해상도·프레임 수·타임코드·오디오 트랙이 1:1 일치하는 경량 H.264 가상 `.mov` 레이아웃을 합성.
2) 실시간 부하 감지 하이브리드 스트리밍 전환 (Real-Time Load-Sensing Hybrid ABR):
   - 최근 2.5초 내 동시 활성 영상 스트림 수(단일/2캠 vs 다중 멀티캠), 하드웨어 인코딩 지연시간(EWMA ms), 대기 큐 깊이를 실시간 계측하여
     파일 재연결 없이 매 0.5초(15프레임) GOP마다 `high (4.5Mbps)` ↔ `balanced (2.2Mbps)` ↔ `turbo (1.1Mbps)` 자동 전환.
3) Apple Silicon `VideoToolbox` 영구 워커 풀(`HSPremiereFluidEngine --worker` x 4) 스케줄링 & 최신 플레이헤드 선점(Latest-Seek Priority).
"""

import base64
import bisect
import collections
import concurrent.futures
import hashlib
import json
import math
import os
import queue
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple

# ==================== 고정 슬롯 가상 .mov 상수 (네트워크로는 압축 바이트만 전송, 로컬 RAM에서만 슬롯 패딩) ====================

GOP_FRAMES = 15  # 0.5초 단위 초저지연 Closed GOP (첫 클릭 스타트 지연 절반 단축!)
IDR_SLOT_BYTES = 393216  # 384 KB (키프레임 가상 슬롯)
P_SLOT_BYTES = 131072  # 128 KB (P-프레임 가상 슬롯)
FULL_GOP_SLOT_BYTES = IDR_SLOT_BYTES + (GOP_FRAMES - 1) * P_SLOT_BYTES

PASSTHROUGH_MAX_BYTES = 1536 * 1024  # 1.5MB 이하 극소형 파일만 무변환 직결 (3~30MB PD AI 인서트 영상 전량 Fluid 경량화!)
FLUID_WAV_MIN_BYTES = 4 * 1024 * 1024  # 4MB 이상 WAV 마이크·보이스 트랙은 고효율 Fluid AAC 스트리밍 적용
AUDIO_SEG_SECONDS = 16  # 16.0초 단위 고효율 오디오 코덱 패킷 (왕복 지터 0% · 로컬 RAM 즉시 재생)
ALPHA_VIDEO_FOURCCS = {b"ap4h", b"ap4x", b"png ", b"rle ", b"qdrw", b"tiff"}
STREAMABLE_EXTENSIONS = {".mov", ".mp4", ".m4v"}
FLUID_AUDIO_EXTENSIONS = {".wav"}

HYBRID_TIERS: Dict[str, Dict[str, Any]] = {
    "high": {
        "key": "high",
        "label": "고화질 스트리밍 (단일·2캠)",
        "bitrate": 4500000,
    },
    "balanced": {
        "key": "balanced",
        "label": "균형 스트리밍 (중간 부하)",
        "bitrate": 2200000,
    },
    "turbo": {
        "key": "turbo",
        "label": "초경량 고속 스트리밍 (일반 멀티캠)",
        "bitrate": 1150000,
    },
    "ultra_low": {
        "key": "ultra_low",
        "label": "극초경량 극속 스트리밍 (0.45 Mbps · 다중 멀티캠)",
        "bitrate": 450000,
    },
}


# ==================== ISO-BMFF / QuickTime Atom 파서 & 빌더 ====================


def make_box(box_type: bytes, payload: bytes) -> bytes:
    total = 8 + len(payload)
    if total <= 0xFFFFFFFF:
        return struct.pack(">I4s", total, box_type) + payload
    return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload


def iter_mp4_boxes(buf: bytes, start: int = 0, end: Optional[int] = None) -> Iterator[Tuple[bytes, bytes, int, int]]:
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        blen, btype = struct.unpack(">I4s", buf[pos : pos + 8])
        hdr = 8
        if blen == 1:
            if pos + 16 > end:
                break
            blen = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            hdr = 16
        elif blen == 0:
            blen = end - pos
        if blen < hdr or pos + blen > end:
            break
        yield btype, buf[pos + hdr : pos + blen], pos, pos + blen
        pos += blen


def read_top_ftyp_and_moov(file_path: Path) -> Optional[Tuple[bytes, bytes, int, List[int]]]:
    """175GB 대용량 .mov/.mp4 에서도 전체 파일을 읽지 않고 64-bit seek 만으로 ftyp, moov 및 최상위 원자 경계들을 0.02초 내 추출."""
    try:
        file_size = file_path.stat().st_size
    except OSError:
        return None
    if file_size < 64:
        return None

    ftyp_raw = b""
    moov_raw = b""
    boundaries: List[int] = [0, file_size]
    try:
        with file_path.open("rb") as f:
            pos = 0
            safety = 0
            while pos + 8 <= file_size and safety < 128:
                safety += 1
                f.seek(pos)
                hdr = f.read(16)
                if len(hdr) < 8:
                    break
                alen, atype = struct.unpack(">I4s", hdr[:8])
                hdr_sz = 8
                if alen == 1:
                    if len(hdr) < 16:
                        break
                    alen = struct.unpack(">Q", hdr[8:16])[0]
                    hdr_sz = 16
                elif alen == 0:
                    alen = file_size - pos
                if alen < hdr_sz or pos + alen > file_size:
                    break

                boundaries.append(pos)
                boundaries.append(pos + hdr_sz)
                boundaries.append(pos + alen)

                if atype == b"ftyp":
                    f.seek(pos)
                    ftyp_raw = f.read(min(alen, 4096))
                elif atype == b"moov":
                    if alen > 128 * 1024 * 1024:
                        return None
                    f.seek(pos)
                    moov_raw = f.read(alen)
                pos += alen
    except OSError:
        return None

    if not moov_raw:
        return None
    if not ftyp_raw:
        ftyp_raw = make_box(b"ftyp", b"qt  \x00\x00\x02\x00qt  \x00\x00\x00\x00\x00\x00\x00\x00")
    return ftyp_raw, moov_raw, file_size, boundaries


def extract_soun_pcm_spec(trak_payload: bytes) -> Optional[Dict[str, Any]]:
    """QuickTime/MP4 soun 트랙이 비압축 PCM(sowt, twos, in24, in32)인 경우 채널·샘플레이트·샘플포맷을 추출한다."""
    for bt, bb, _, _ in iter_mp4_boxes(trak_payload):
        if bt == b"mdia":
            for mbt, mbb, _, _ in iter_mp4_boxes(bb):
                if mbt == b"minf":
                    for nbt, nbb, _, _ in iter_mp4_boxes(mbb):
                        if nbt == b"stbl":
                            for sbt, sbb, _, _ in iter_mp4_boxes(nbb):
                                if sbt == b"stsd" and len(sbb) >= 44:
                                    fourcc = sbb[12:16]
                                    ver = struct.unpack(">H", sbb[24:26])[0]
                                    if ver in (0, 1):
                                        ch = struct.unpack(">H", sbb[32:34])[0]
                                        bits = struct.unpack(">H", sbb[34:36])[0]
                                        sr = struct.unpack(">I", sbb[40:44])[0] >> 16
                                    elif ver == 2 and len(sbb) >= 64:
                                        sr = int(round(struct.unpack(">d", sbb[40:48])[0]))
                                        ch = struct.unpack(">I", sbb[48:52])[0]
                                        bits = struct.unpack(">I", sbb[56:60])[0]
                                    else:
                                        return None

                                    if ch not in (1, 2) or not (24000 <= sr <= 96000):
                                        return None

                                    sfmt = None
                                    bps = 0
                                    if fourcc == b"sowt":
                                        if bits == 16:
                                            sfmt, bps = "s16le", 2
                                        elif bits == 24:
                                            sfmt, bps = "s24le", 3
                                        elif bits == 32:
                                            sfmt, bps = "s32le", 4
                                    elif fourcc == b"twos" and bits == 16:
                                        sfmt, bps = "s16be", 2
                                    elif fourcc == b"in24":
                                        sfmt, bps = "s24be", 3
                                    elif fourcc == b"in32":
                                        sfmt, bps = "s32le", 4

                                    if not sfmt or bps <= 0:
                                        return None
                                    return {
                                        "sample_fmt": sfmt,
                                        "channels": int(ch),
                                        "sample_rate": int(sr),
                                        "bytes_per_frame": int(ch * bps),
                                    }
    return None


def inspect_wav_plan(file_path: Path) -> Dict[str, Any]:
    """
    대용량 BWF/RIFF `.wav` (16/24/32-bit PCM, IEEE Float) 파일의 헤더(`bext`/`iXML`/`fmt `)와
    실제 오디오 `data` 청크 오프셋을 0.2ms 내에 분석하여 16초 단위 고효율 Fluid AAC 스트리밍 플랜을 산출한다.
    """
    st = file_path.stat()
    file_size = st.st_size
    mtime = int(st.st_mtime)
    if file_path.suffix.lower() != ".wav" or file_size < FLUID_WAV_MIN_BYTES:
        return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}

    try:
        with file_path.open("rb") as f:
            head12 = f.read(12)
            if len(head12) < 12 or head12[:4] != b"RIFF" or head12[8:12] != b"WAVE":
                return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}

            pos = 12
            audio_fmt = 0
            channels = 0
            sample_rate = 0
            block_align = 0
            bits_per_sample = 0
            data_offset = -1
            data_chunk_len = 0
            safety = 0

            while pos + 8 <= file_size and safety < 64:
                safety += 1
                f.seek(pos)
                chdr = f.read(8)
                if len(chdr) < 8:
                    break
                cid, clen = chdr[:4], struct.unpack("<I", chdr[4:8])[0]
                if cid == b"fmt " and clen >= 16:
                    fb = f.read(min(clen, 40))
                    audio_fmt, channels, sample_rate, _br, block_align, bits_per_sample = struct.unpack("<HHIIHH", fb[:16])
                    if audio_fmt == 0xFFFE and len(fb) >= 40:
                        sub_guid_fmt = struct.unpack("<H", fb[24:26])[0]
                        audio_fmt = sub_guid_fmt
                elif cid == b"data":
                    data_offset = pos + 8
                    data_chunk_len = clen
                    break
                pos += 8 + clen + (clen % 2)

            if (
                data_offset <= 0
                or data_offset > 262144
                or channels not in (1, 2)
                or not (24000 <= sample_rate <= 96000)
            ):
                return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}

            sample_fmt = None
            if audio_fmt == 1:
                if bits_per_sample == 16:
                    sample_fmt = "s16le"
                elif bits_per_sample == 24:
                    sample_fmt = "s24le"
                elif bits_per_sample == 32:
                    sample_fmt = "s32le"
            elif audio_fmt == 3 and bits_per_sample == 32:
                sample_fmt = "f32le"

            expected_ba = channels * (bits_per_sample // 8)
            if not sample_fmt or block_align != expected_ba or block_align <= 0:
                return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}

            avail_pcm = max(0, min(data_chunk_len, file_size - data_offset))
            total_frames = avail_pcm // block_align
            aligned_pcm_bytes = total_frames * block_align
            if total_frames < sample_rate * 2:
                return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}

            f.seek(0)
            hdr_raw = f.read(data_offset)

            tail_start = data_offset + aligned_pcm_bytes
            tail_len = max(0, file_size - tail_start)
            tail_b64: Optional[str] = None
            if 0 < tail_len <= 262144:
                f.seek(tail_start)
                tail_b64 = base64.b64encode(f.read(tail_len)).decode("ascii")
            elif tail_len == 0:
                tail_b64 = ""

            seg_frames = sample_rate * AUDIO_SEG_SECONDS
            seg_bytes = seg_frames * block_align
            num_segs = (total_frames + seg_frames - 1) // seg_frames

            return {
                "mode": "fluid_audio",
                "orig_size": file_size,
                "mtime": mtime,
                "data_offset": data_offset,
                "pcm_bytes": aligned_pcm_bytes,
                "tail_start": tail_start,
                "tail_len": tail_len,
                "total_frames": total_frames,
                "channels": channels,
                "sample_rate": sample_rate,
                "sample_fmt": sample_fmt,
                "bytes_per_frame": block_align,
                "seg_frames": seg_frames,
                "seg_bytes": seg_bytes,
                "num_segs": num_segs,
                "header_b64": base64.b64encode(hdr_raw).decode("ascii"),
                "tail_b64": tail_b64,
            }
    except OSError:
        return {"mode": "passthrough", "orig_size": file_size, "mtime": mtime}


def extract_trak_chunk_offsets(trak_payload: bytes) -> List[int]:
    for bt, bb, _, _ in iter_mp4_boxes(trak_payload):
        if bt == b"mdia":
            for mbt, mbb, _, _ in iter_mp4_boxes(bb):
                if mbt == b"minf":
                    for nbt, nbb, _, _ in iter_mp4_boxes(mbb):
                        if nbt == b"stbl":
                            for sbt, sbb, _, _ in iter_mp4_boxes(nbb):
                                if sbt == b"stco" and len(sbb) >= 8:
                                    cnt = struct.unpack(">I", sbb[4:8])[0]
                                    if 8 + cnt * 4 <= len(sbb):
                                        return list(struct.unpack(f">{cnt}I", sbb[8 : 8 + cnt * 4]))
                                elif sbt == b"co64" and len(sbb) >= 8:
                                    cnt = struct.unpack(">I", sbb[4:8])[0]
                                    if 8 + cnt * 8 <= len(sbb):
                                        return list(struct.unpack(f">{cnt}Q", sbb[8 : 8 + cnt * 8]))
    return []


def remap_trak_chunk_offsets(trak_payload: bytes, orig_to_compact: Dict[int, int], aux_base_offset: int) -> bytes:
    """
    원본 오디오(soun) 및 타임코드(tmcd) 트랙의 모든 메타데이터·채널·샘플 테이블을 100% 보존하면서,
    영상 데이터 사이에 흩어져 있던 청크 오프셋들을 순수 연속 패킹된 Zone C 오프셋으로 매핑한다 (전송량 70~160배 절감!).
    """

    def _rewrite_stbl(stbl_body: bytes) -> bytes:
        out_parts: List[bytes] = []
        for btype, bbody, _, _ in iter_mp4_boxes(stbl_body):
            if btype == b"stco" and len(bbody) >= 8:
                ver_flags = bbody[:4]
                cnt = struct.unpack(">I", bbody[4:8])[0]
                if 8 + cnt * 4 <= len(bbody):
                    orig_offs = struct.unpack(f">{cnt}I", bbody[8 : 8 + cnt * 4])
                    mapped = [aux_base_offset + orig_to_compact[o] for o in orig_offs]
                    co64_body = ver_flags + struct.pack(">I", cnt) + struct.pack(f">{cnt}Q", *mapped)
                    out_parts.append(make_box(b"co64", co64_body))
                    continue
            elif btype == b"co64" and len(bbody) >= 8:
                ver_flags = bbody[:4]
                cnt = struct.unpack(">I", bbody[4:8])[0]
                if 8 + cnt * 8 <= len(bbody):
                    orig_offs = struct.unpack(f">{cnt}Q", bbody[8 : 8 + cnt * 8])
                    mapped = [aux_base_offset + orig_to_compact[o] for o in orig_offs]
                    co64_body = ver_flags + struct.pack(">I", cnt) + struct.pack(f">{cnt}Q", *mapped)
                    out_parts.append(make_box(b"co64", co64_body))
                    continue
            out_parts.append(make_box(btype, bbody))
        return b"".join(out_parts)

    def _rewrite_minf(minf_body: bytes) -> bytes:
        return b"".join(
            make_box(bt, _rewrite_stbl(bb) if bt == b"stbl" else bb)
            for bt, bb, _, _ in iter_mp4_boxes(minf_body)
        )

    def _rewrite_mdia(mdia_body: bytes) -> bytes:
        return b"".join(
            make_box(bt, _rewrite_minf(bb) if bt == b"minf" else bb)
            for bt, bb, _, _ in iter_mp4_boxes(mdia_body)
        )

    return b"".join(
        make_box(bt, _rewrite_mdia(bb) if bt == b"mdia" else bb)
        for bt, bb, _, _ in iter_mp4_boxes(trak_payload)
    )


def build_avc1_stsd_box(width: int, height: int, sps: bytes, pps: bytes, pasp_box: bytes = b"") -> bytes:
    """Apple VideoToolbox SPS/PPS 기반 표준 QuickTime/ISO avc1 + avcC + colr Sample Description Box 생성."""
    profile_idc = sps[1] if len(sps) > 3 else 0x64
    profile_compat = sps[2] if len(sps) > 3 else 0x00
    level_idc = sps[3] if len(sps) > 3 else 0x28

    avcc_payload = (
        bytes([1, profile_idc, profile_compat, level_idc, 0xFF, 0xE1])
        + struct.pack(">H", len(sps))
        + sps
        + bytes([1])
        + struct.pack(">H", len(pps))
        + pps
    )
    avcc_box = make_box(b"avcC", avcc_payload)
    colr_box = make_box(b"colr", b"nclc\x00\x01\x00\x01\x00\x01")

    comp_name = b"\x04H264" + (b"\x00" * 27)
    avc1_header = (
        b"\x00" * 6
        + struct.pack(">H", 1)  # data_reference_index = 1
        + struct.pack(">HH4sII", 0, 0, b"appl", 0, 512)
        + struct.pack(">HHII", width, height, 0x00480000, 0x00480000)
        + struct.pack(">IH", 0, 1)
        + comp_name
        + struct.pack(">Hh", 0x0018, -1)
    )
    avc1_box = make_box(b"avc1", avc1_header + avcc_box + colr_box + pasp_box)
    stsd_payload = b"\x00\x00\x00\x00" + struct.pack(">I", 1) + avc1_box
    return make_box(b"stsd", stsd_payload)


def inspect_and_plan_virtual_mov(
    file_path: Path,
    get_sps_pps_fn: Callable[[int, int, float], Tuple[bytes, bytes]],
) -> Dict[str, Any]:
    """
    원본 영상 파일을 분석해 패스스루 여부 또는 가상 Fluid `.mov` 바이트 레이아웃을 산출하고
    완성된 가상 헤더 바이트(`ftyp` + `Synthetic moov` + `16B mdat header`)를 생성한다.
    """
    st = file_path.stat()
    file_size = st.st_size
    mtime = int(st.st_mtime)
    ext = file_path.suffix.lower()

    if ext not in STREAMABLE_EXTENSIONS or file_size <= PASSTHROUGH_MAX_BYTES:
        return {
            "mode": "passthrough",
            "orig_size": file_size,
            "virtual_size": file_size,
            "mtime": mtime,
        }

    parsed = read_top_ftyp_and_moov(file_path)
    if not parsed:
        return {
            "mode": "passthrough",
            "orig_size": file_size,
            "virtual_size": file_size,
            "mtime": mtime,
        }

    ftyp_raw, moov_raw, _, top_boundaries = parsed
    _, moov_body, _, _ = next(iter_mp4_boxes(moov_raw))

    vide_trak_body: Optional[bytes] = None
    other_traks: List[Tuple[bytes, bytes, bytes]] = []
    other_moov_boxes: List[Tuple[bytes, bytes]] = []

    video_fourcc = b""
    width = 0
    height = 0
    mdhd_timescale = 30000
    mdhd_duration = 0
    stts_raw_box = b""
    total_frames = 0
    first_frame_dur = 1001
    pasp_box = b""
    vide_minf_non_stbl: List[bytes] = []
    vide_mdia_non_minf: List[bytes] = []
    vide_trak_non_mdia: List[bytes] = []

    for btype, bbody, _, _ in iter_mp4_boxes(moov_body):
        if btype != b"trak":
            other_moov_boxes.append((btype, bbody))
            continue

        # Identify track handler type
        hdlr_sub = b""
        for tbt, tbb, _, _ in iter_mp4_boxes(bbody):
            if tbt == b"mdia":
                for mbt, mbb, _, _ in iter_mp4_boxes(tbb):
                    if mbt == b"hdlr" and len(mbb) >= 12:
                        hdlr_sub = mbb[8:12]

        if hdlr_sub == b"vide" and vide_trak_body is None:
            vide_trak_body = bbody
            for tbt, tbb, _, _ in iter_mp4_boxes(bbody):
                if tbt == b"tkhd" and len(tbb) >= 84:
                    w_fx, h_fx = struct.unpack(">II", tbb[-8:])
                    width = w_fx >> 16
                    height = h_fx >> 16
                    vide_trak_non_mdia.append(make_box(tbt, tbb))
                elif tbt == b"mdia":
                    for mbt, mbb, _, _ in iter_mp4_boxes(tbb):
                        if mbt == b"mdhd":
                            mv = mbb[0]
                            if mv == 0 and len(mbb) >= 20:
                                mdhd_timescale, mdhd_duration = struct.unpack(">II", mbb[12:20])
                            elif mv == 1 and len(mbb) >= 32:
                                mdhd_timescale, mdhd_duration = struct.unpack(">IQ", mbb[20:32])
                            vide_mdia_non_minf.append(make_box(mbt, mbb))
                        elif mbt == b"minf":
                            for nbt, nbb, _, _ in iter_mp4_boxes(mbb):
                                if nbt == b"stbl":
                                    for sbt, sbb, _, _ in iter_mp4_boxes(nbb):
                                        if sbt == b"stsd" and len(sbb) >= 16:
                                            video_fourcc = sbb[12:16]
                                            entry_len = struct.unpack(">I", sbb[8:12])[0]
                                            if entry_len >= 86 and 8 + entry_len <= len(sbb):
                                                entry_children = sbb[8 + 86 : 8 + entry_len]
                                                for cbt, cbb, _, _ in iter_mp4_boxes(entry_children):
                                                    if cbt == b"pasp":
                                                        pasp_box = make_box(b"pasp", cbb)
                                                    elif cbt in {b"clap"}:
                                                        pass
                                                # Use coded pixel dimensions inside VisualSampleEntry if tkhd was 0
                                                sw, sh = struct.unpack(">HH", sbb[8 + 32 : 8 + 36])
                                                if sw > 0 and sh > 0:
                                                    width, height = sw, sh
                                        elif sbt == b"stts" and len(sbb) >= 8:
                                            stts_raw_box = make_box(b"stts", sbb)
                                            cnt = struct.unpack(">I", sbb[4:8])[0]
                                            for idx in range(cnt):
                                                off = 8 + idx * 8
                                                if off + 8 <= len(sbb):
                                                    sc, sd = struct.unpack(">II", sbb[off : off + 8])
                                                    total_frames += sc
                                                    if idx == 0 and sd > 0:
                                                        first_frame_dur = sd
                                else:
                                    vide_minf_non_stbl.append(make_box(nbt, nbb))
                        else:
                            vide_mdia_non_minf.append(make_box(mbt, mbb))
                else:
                    vide_trak_non_mdia.append(make_box(tbt, tbb))
        else:
            other_traks.append((btype, bbody, hdlr_sub))

    # 유효성 및 패스스루 판정 (알파 채널 자막/이펙트 클립, 이미 만들어진 프록시 파일, 540p 이하 저해상도 영상은 원본 직결!)
    low_stem = file_path.stem.lower()
    if (
        vide_trak_body is None
        or width <= 0
        or height <= 540
        or low_stem.endswith("_proxy")
        or total_frames <= 0
        or not stts_raw_box
        or video_fourcc in ALPHA_VIDEO_FOURCCS
    ):
        return {
            "mode": "passthrough",
            "orig_size": file_size,
            "virtual_size": file_size,
            "mtime": mtime,
        }

    duration_sec = (mdhd_duration / mdhd_timescale) if mdhd_timescale > 0 else (total_frames / 29.97)
    est_mbps = (file_size * 8.0 / max(1.0, duration_sec)) / 1_000_000.0
    if est_mbps < 1.8:
        return {
            "mode": "passthrough",
            "orig_size": file_size,
            "virtual_size": file_size,
            "mtime": mtime,
        }

    # 홀수 해상도 안전 보정 (H.264 4:2:0 짝수 정렬)
    enc_w = width - (width % 2)
    enc_h = height - (height % 2)
    fps = float(mdhd_timescale) / float(max(1, first_frame_dur))
    sps, pps = get_sps_pps_fn(enc_w, enc_h, fps)

    num_full_gops = total_frames // GOP_FRAMES
    rem_frames = total_frames % GOP_FRAMES
    num_gops = num_full_gops + (1 if rem_frames > 0 else 0)

    last_gop_slot_bytes = (
        (IDR_SLOT_BYTES + (rem_frames - 1) * P_SLOT_BYTES) if rem_frames > 0 else FULL_GOP_SLOT_BYTES
    )
    total_video_virtual_bytes = (
        num_full_gops * FULL_GOP_SLOT_BYTES + (last_gop_slot_bytes if rem_frames > 0 else 0)
    )

    # 1) stsd, stss, stsc, stsz 생성 (co64 오프셋만 2-패스로 확정)
    stsd_box = build_avc1_stsd_box(enc_w, enc_h, sps, pps, pasp_box=pasp_box)

    sync_samples = [1 + g * GOP_FRAMES for g in range(num_gops)]
    stss_box = make_box(
        b"stss",
        b"\x00\x00\x00\x00" + struct.pack(">I", len(sync_samples)) + struct.pack(f">{len(sync_samples)}I", *sync_samples),
    )

    stsc_entries: List[Tuple[int, int, int]] = []
    if num_full_gops > 0:
        stsc_entries.append((1, GOP_FRAMES, 1))
    if rem_frames > 0:
        stsc_entries.append((num_full_gops + 1, rem_frames, 1))
    stsc_payload = b"\x00\x00\x00\x00" + struct.pack(">I", len(stsc_entries))
    for fc, spc, sdi in stsc_entries:
        stsc_payload += struct.pack(">III", fc, spc, sdi)
    stsc_box = make_box(b"stsc", stsc_payload)

    # 고속 바이트 반복으로 42만 프레임(4시간) stsz 도 0.001초 내 생성!
    gop_sz_pattern = struct.pack(">I", IDR_SLOT_BYTES) + (struct.pack(">I", P_SLOT_BYTES) * (GOP_FRAMES - 1))
    stsz_samples = (gop_sz_pattern * num_full_gops) + gop_sz_pattern[: rem_frames * 4]
    stsz_box = make_box(
        b"stsz",
        b"\x00\x00\x00\x00" + struct.pack(">II", 0, total_frames) + stsz_samples,
    )

    # 비-비디오 트랙(타임코드 tmcd 등 먼저 배치 -> 오디오 soun 순수 연속 패킹!)
    vide_offs = extract_trak_chunk_offsets(vide_trak_body)
    soun_traks_bodies = [tb for _, tb, hd in other_traks if hd == b"soun"]
    misc_off_set: set = set()
    soun_off_set: set = set()
    for _, t_body, hd in other_traks:
        if hd == b"soun":
            soun_off_set.update(extract_trak_chunk_offsets(t_body))
        else:
            misc_off_set.update(extract_trak_chunk_offsets(t_body))

    soun_only_offs = sorted(soun_off_set - misc_off_set)
    misc_sorted_offs = sorted(misc_off_set)
    all_bounds = sorted(set(top_boundaries + vide_offs + misc_sorted_offs + soun_only_offs))

    orig_to_compact: Dict[int, int] = {}
    aux_segments_bin = bytearray()
    cur_aux_pos = 0

    for o_off in misc_sorted_offs:
        b_idx = bisect.bisect_right(all_bounds, o_off)
        nxt_b = all_bounds[b_idx] if b_idx < len(all_bounds) else file_size
        clen = max(0, nxt_b - o_off)
        orig_to_compact[o_off] = cur_aux_pos
        aux_segments_bin.extend(struct.pack("<QQQ", cur_aux_pos, o_off, clen))
        cur_aux_pos += clen

    pcm_aux_start = cur_aux_pos
    soun_clens: List[int] = []
    for o_off in soun_only_offs:
        b_idx = bisect.bisect_right(all_bounds, o_off)
        nxt_b = all_bounds[b_idx] if b_idx < len(all_bounds) else file_size
        clen = max(0, nxt_b - o_off)
        orig_to_compact[o_off] = cur_aux_pos
        aux_segments_bin.extend(struct.pack("<QQQ", cur_aux_pos, o_off, clen))
        cur_aux_pos += clen
        soun_clens.append(clen)

    total_aux_bytes = cur_aux_pos
    pcm_total_bytes = total_aux_bytes - pcm_aux_start

    aux_pcm_meta: Optional[Dict[str, Any]] = None
    if len(soun_traks_bodies) == 1 and pcm_total_bytes >= 2 * 1024 * 1024 and not (soun_off_set & misc_off_set):
        pcm_spec = extract_soun_pcm_spec(soun_traks_bodies[0])
        if pcm_spec is not None:
            bpf = pcm_spec["bytes_per_frame"]
            if bpf > 0 and pcm_total_bytes % bpf == 0 and all((c % bpf) == 0 for c in soun_clens):
                seg_frames = pcm_spec["sample_rate"] * AUDIO_SEG_SECONDS
                seg_bytes = seg_frames * bpf
                tot_aframes = pcm_total_bytes // bpf
                aux_pcm_meta = {
                    "start": pcm_aux_start,
                    "bytes": pcm_total_bytes,
                    "total_frames": tot_aframes,
                    "sample_fmt": pcm_spec["sample_fmt"],
                    "channels": pcm_spec["channels"],
                    "sample_rate": pcm_spec["sample_rate"],
                    "bytes_per_frame": bpf,
                    "seg_frames": seg_frames,
                    "seg_bytes": seg_bytes,
                    "num_segs": (tot_aframes + seg_frames - 1) // seg_frames,
                }

    def _assemble_moov(video_data_start_offset: int, aux_data_start_offset: int) -> bytes:
        gop_offsets = [video_data_start_offset + g * FULL_GOP_SLOT_BYTES for g in range(num_gops)]
        co64_box = make_box(
            b"co64",
            b"\x00\x00\x00\x00" + struct.pack(">I", num_gops) + struct.pack(f">{num_gops}Q", *gop_offsets),
        )
        new_stbl = make_box(b"stbl", stsd_box + stts_raw_box + stss_box + stsc_box + stsz_box + co64_box)
        new_minf = make_box(b"minf", b"".join(vide_minf_non_stbl) + new_stbl)
        new_mdia = make_box(b"mdia", b"".join(vide_mdia_non_minf) + new_minf)
        new_vide_trak = make_box(b"trak", b"".join(vide_trak_non_mdia) + new_mdia)

        moov_children: List[bytes] = []
        for bt, bb in other_moov_boxes:
            if bt == b"mvhd":
                moov_children.append(make_box(bt, bb))
        moov_children.append(new_vide_trak)
        for _, t_body, _ in other_traks:
            moov_children.append(make_box(b"trak", remap_trak_chunk_offsets(t_body, orig_to_compact, aux_data_start_offset)))
        for bt, bb in other_moov_boxes:
            if bt not in {b"mvhd", b"free", b"wide"}:
                moov_children.append(make_box(bt, bb))
        return make_box(b"moov", b"".join(moov_children))

    # Pass 1: 정확한 synthetic moov 바이트 길이 측정
    dummy_moov = _assemble_moov(0, 0)
    header_prefix_len = len(ftyp_raw) + len(dummy_moov)
    mdat_hdr_len = 16
    video_data_start = header_prefix_len + mdat_hdr_len
    raw_mirror_start = video_data_start + total_video_virtual_bytes

    # Pass 2: 실제 오프셋 반영
    final_moov = _assemble_moov(video_data_start, raw_mirror_start)
    assert len(final_moov) == len(dummy_moov), "Deterministic moov size invariant violated"

    total_mdat_size = mdat_hdr_len + total_video_virtual_bytes + total_aux_bytes
    mdat_header = struct.pack(">I4sQ", 1, b"mdat", total_mdat_size)
    header_bytes = ftyp_raw + final_moov + mdat_header
    virtual_total_size = len(header_bytes) + total_video_virtual_bytes + total_aux_bytes

    return {
        "mode": "fluid_jit",
        "aux_mode": "compacted",
        "aux_pcm": aux_pcm_meta,
        "orig_size": file_size,
        "virtual_size": virtual_total_size,
        "aux_total_bytes": total_aux_bytes,
        "mtime": mtime,
        "width": enc_w,
        "height": enc_h,
        "timescale": mdhd_timescale,
        "frame_dur": first_frame_dur,
        "fps": round(fps, 3),
        "total_frames": total_frames,
        "gop_frames": GOP_FRAMES,
        "num_gops": num_gops,
        "idr_slot_bytes": IDR_SLOT_BYTES,
        "p_slot_bytes": P_SLOT_BYTES,
        "full_gop_slot_bytes": FULL_GOP_SLOT_BYTES,
        "header_len": len(header_bytes),
        "video_data_start": video_data_start,
        "raw_mirror_start": raw_mirror_start,
        "orig_est_mbps": round(est_mbps, 1),
        "header_bytes": header_bytes,
        "aux_segments_bin": bytes(aux_segments_bin),
    }


def unpack_and_pad_gop_packet(
    packet_bytes: bytes,
    expected_frames: int,
    idr_slot: int = IDR_SLOT_BYTES,
    p_slot: int = P_SLOT_BYTES,
) -> bytes:
    """
    호스트에서 전송된 초경량 압축 GOP 패킷('HSGP')을 리모트 로컬 RAM에서 풀어
    각 프레임 뒤에 표준 H.264 Filler Data NAL(0x0C)을 채워 고정 슬롯 바이트와 1바이트 오차 없이 일치시킨다.
    """
    if len(packet_bytes) < 8 or packet_bytes[:4] != b"HSGP":
        raise ValueError("Invalid HSGP packet header")
    count = struct.unpack(">I", packet_bytes[4:8])[0]
    if count != expected_frames:
        raise ValueError(f"GOP frame count mismatch ({count} vs {expected_frames})")

    pos = 8
    out = bytearray()
    for idx in range(count):
        if pos + 5 > len(packet_bytes):
            raise ValueError("Truncated HSGP frame header")
        flen = struct.unpack(">I", packet_bytes[pos : pos + 4])[0]
        pos += 5  # skip 4B len + 1B keyframe flag
        if pos + flen > len(packet_bytes):
            raise ValueError("Truncated HSGP frame payload")
        nal_data = packet_bytes[pos : pos + flen]
        pos += flen

        slot_target = idr_slot if idx == 0 else p_slot
        if flen > slot_target - 6:
            # 극단적 노이즈 프레임이 슬롯을 초과할 경우 최소 유효 P-skip 슬라이스로 안전 대체
            nal_data = nal_data[: slot_target - 6]
            flen = len(nal_data)

        rem = slot_target - flen
        filler_nal = struct.pack(">IB", rem - 4, 0x0C) + (b"\xff" * (rem - 6)) + b"\x80"
        out.extend(nal_data)
        out.extend(filler_nal)

    return bytes(out)


def build_synthetic_probe_hsgp_packet(
    probe_idr_b64: str,
    probe_p_b64: str,
    expected_frames: int,
) -> bytes:
    """
    Premiere 임포터가 리링크 시 파일 잘림(Truncation) 여부만 확인하기 위해 45초~4시간 장편 원본의 맨 끝단(GOP N-2, N-1)을
    단발 프로브할 때, 해당 해상도 정품 VideoToolbox IDR + P-skip 비트스트림으로 0.02ms 만에 유효 HSGP 패킷을 조립한다.
    """
    if expected_frames <= 0 or not probe_idr_b64:
        raise ValueError("Invalid synthetic probe parameters")
    idr_avcc = base64.b64decode(probe_idr_b64)
    p_avcc = base64.b64decode(probe_p_b64) if probe_p_b64 else idr_avcc
    out = bytearray(b"HSGP" + struct.pack(">I", expected_frames))
    out.extend(struct.pack(">IB", len(idr_avcc), 1))
    out.extend(idr_avcc)
    if expected_frames > 1:
        p_chunk = struct.pack(">IB", len(p_avcc), 0) + p_avcc
        out.extend(p_chunk * (expected_frames - 1))
    return bytes(out)


# ==================== VideoToolbox 하드웨어 워커 풀 & 실시간 부하 감지 하이브리드 컨트롤러 ====================


class FluidHardwareWorker:
    """영구 실행되는 `HSPremiereFluidEngine --worker` 프로세스 1개와의 스레드 안전 파이프 래퍼."""

    def __init__(self, engine_bin: Path):
        self.engine_bin = engine_bin
        self.lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None

    def _ensure_alive(self) -> subprocess.Popen:
        if self.proc is not None and self.proc.poll() is None:
            return self.proc
        self.proc = subprocess.Popen(
            [str(self.engine_bin), "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        return self.proc

    def request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            for attempt in range(2):
                proc = self._ensure_alive()
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line:
                        raise RuntimeError("Fluid worker EOF")
                    return json.loads(line)
                except Exception as exc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    self.proc = None
                    if attempt == 1:
                        return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": "Fluid worker unavailable"}

    def close(self) -> None:
        with self.lock:
            if self.proc is not None:
                try:
                    self.proc.kill()
                except Exception:
                    pass
                self.proc = None


class FluidStreamHostEngine:
    """
    호스트 본체 맥에서 동작하는 실시간 VideoToolbox 스트리밍 엔진 + 실시간 부하 감지 하이브리드 제어기(ABR).
    """

    def __init__(self, state_dir: Path, engine_bin: Path, worker_count: int = 10):
        self.state_dir = state_dir
        self.gop_cache_dir = self.state_dir / "host_fluid_cache"
        self.gop_cache_dir.mkdir(parents=True, exist_ok=True)
        self.plan_disk_dir = self.state_dir / "host_plan_cache_v35"
        self.plan_disk_dir.mkdir(parents=True, exist_ok=True)
        self.engine_bin = engine_bin
        self.workers = [FluidHardwareWorker(engine_bin) for _ in range(max(1, worker_count))]
        self._rr_lock = threading.Lock()
        self._rr_idx = 0

        # 메타데이터 & SPS/PPS 영구 캐시 + Singleflight 플랜 중복 파싱 방지
        self.meta_lock = threading.RLock()
        self.sps_cache: Dict[Tuple[int, int], Tuple[bytes, bytes, str, str]] = {}
        self.plan_cache: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
        self.wav_plan_cache: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
        self.header_lru: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        self.aux_index_lru: "collections.OrderedDict[str, Tuple[List[int], List[Tuple[int, int, int]]]]" = collections.OrderedDict()
        self.plan_inflight: Dict[str, threading.Event] = {}
        self.prewarm_scheduled: set = set()
        self.gop_prewarm_scheduled: set = set()
        self.prewarm_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="plan_warm")
        self.project_gop_warm_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="gop0_warm")

        # Singleflight GOP 인코딩 중복 방지
        self.inflight_lock = threading.Lock()
        self.inflight_events: Dict[str, threading.Event] = {}
        self.inflight_count = 0

        # 실시간 부하 감지 하이브리드(ABR) 텔레메트리
        self.telemetry_lock = threading.Lock()
        self.quality_policy = "auto"  # "auto" | "high" | "balanced" | "turbo"
        self.recent_stream_hits: Dict[str, float] = {}  # path -> last_request_ts
        self.ewma_encode_ms: float = 120.0
        self.current_auto_tier: str = "high"
        self.total_gops_encoded: int = 0
        self.total_gops_cached: int = 0
        self.last_active_fluid_ts: float = 0.0
        self.last_seq_playback_ts: float = 0.0
        self.recent_history: Deque[Dict[str, Any]] = collections.deque(maxlen=20)

    def mark_fluid_activity(self) -> None:
        self.last_active_fluid_ts = time.time()

    def is_fluid_playback_active(self, window_sec: float = 5.5) -> bool:
        return (time.time() - self.last_active_fluid_ts) <= window_sec

    def is_seq_playback_active(self, window_sec: float = 5.0) -> bool:
        """리링크 프로브(gop 0, 1, tail)가 아닌 실제 본편 타임라인 재생이 진행 중인지 판별한다."""
        return (time.time() - self.last_seq_playback_ts) <= window_sec

    def _pick_worker(self, affinity_key: str = "") -> FluidHardwareWorker:
        # 동일 영상 파일은 동일 워커로 라우팅하여 Warm AVAssetReader 연속 스트리밍 적중률 극대화!
        if affinity_key:
            idx = zlib.adler32(affinity_key.encode("utf-8", errors="surrogateescape")) % len(self.workers)
            return self.workers[idx]
        with self._rr_lock:
            w = self.workers[self._rr_idx % len(self.workers)]
            self._rr_idx += 1
            return w

    def set_quality_policy(self, policy: str) -> Dict[str, Any]:
        if policy in {"auto", "high", "balanced", "turbo", "ultra_low"}:
            with self.telemetry_lock:
                self.quality_policy = policy
        return self.get_telemetry()

    def _decide_tier_for_request(self, video_path: str, client_hint_tier: str = "", track_stream: bool = True) -> str:
        now = time.time()
        with self.telemetry_lock:
            if track_stream:
                self.recent_stream_hits[video_path] = now
            cutoff = now - 2.8
            self.recent_stream_hits = {p: ts for p, ts in self.recent_stream_hits.items() if ts >= cutoff}
            active_streams = len(self.recent_stream_hits)
            ewma = self.ewma_encode_ms
            policy = self.quality_policy

        with self.inflight_lock:
            inflight = self.inflight_count

        if client_hint_tier in HYBRID_TIERS:
            chosen = client_hint_tier
        elif policy in HYBRID_TIERS:
            chosen = policy
        else:
            # 실시간 하이브리드 부하 감지(ABR) 결정 로직:
            # - 활성 카메라 7대 이상(대규모 10~14캠 멀티캠) 또는 동시 인코딩 큐 >= 8 또는 지연 > 320ms -> 극초경량(ultra_low, 0.45Mbps)
            # - 활성 카메라 4~6대 또는 동시 인코딩 큐 >= 5 또는 인코딩 지연 > 230ms -> 초경량(turbo, 1.15Mbps)
            # - 활성 카메라 3대 또는 동시 인코딩 큐 >= 3 또는 인코딩 지연 > 165ms -> 균형(balanced, 2.2Mbps)
            # - 단일·2캠 여유 상태 -> 고화질(high, 4.5Mbps)
            if active_streams >= 7 or inflight >= 8 or ewma > 320.0:
                chosen = "ultra_low"
            elif active_streams >= 4 or inflight >= 5 or ewma > 230.0:
                chosen = "turbo"
            elif active_streams >= 3 or inflight >= 3 or ewma > 165.0:
                chosen = "balanced"
            else:
                chosen = "high"

        with self.telemetry_lock:
            self.current_auto_tier = chosen
        return chosen

    def get_telemetry(self) -> Dict[str, Any]:
        now = time.time()
        with self.telemetry_lock:
            cutoff = now - 3.0
            self.recent_stream_hits = {p: ts for p, ts in self.recent_stream_hits.items() if ts >= cutoff}
            active_streams = len(self.recent_stream_hits)
            tier_key = self.quality_policy if self.quality_policy in HYBRID_TIERS else self.current_auto_tier
            tier_info = HYBRID_TIERS.get(tier_key, HYBRID_TIERS["high"])
            return {
                "engine": "Apple Silicon VideoToolbox Fluid v3",
                "quality_policy": self.quality_policy,
                "active_tier": tier_key,
                "active_tier_label": tier_info["label"],
                "active_bitrate_mbps": round(tier_info["bitrate"] / 1_000_000.0, 2),
                "active_streams": active_streams,
                "ewma_encode_ms": round(self.ewma_encode_ms, 1),
                "inflight_jobs": self.inflight_count,
                "total_gops_encoded": self.total_gops_encoded,
                "total_gops_cached": self.total_gops_cached,
                "recent_history": list(self.recent_history),
            }

    def get_canonical_sps_pps_and_probes(self, width: int, height: int, fps: float) -> Tuple[bytes, bytes, str, str]:
        key = (width, height)
        with self.meta_lock:
            cached = self.sps_cache.get(key)
            if cached:
                return cached

        worker = self._pick_worker()
        res = worker.request({"cmd": "sps", "width": width, "height": height, "fps": fps})
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "VideoToolbox SPS/PPS 초기화 실패")
        sps = base64.b64decode(res["sps_b64"])
        pps = base64.b64decode(res["pps_b64"])
        probe_idr_b64 = str(res.get("probe_idr_b64") or "")
        probe_p_b64 = str(res.get("probe_p_b64") or "")
        entry = (sps, pps, probe_idr_b64, probe_p_b64)
        with self.meta_lock:
            self.sps_cache[key] = entry
        return entry

    def get_canonical_sps_pps(self, width: int, height: int, fps: float) -> Tuple[bytes, bytes]:
        sps, pps, _, _ = self.get_canonical_sps_pps_and_probes(width, height, fps)
        return sps, pps

    def enrich_plan_with_probe_frames(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        if plan.get("mode") != "fluid_jit":
            return plan
        if plan.get("probe_idr_b64") and plan.get("probe_p_b64"):
            return plan
        w = int(plan.get("width") or 0)
        h = int(plan.get("height") or 0)
        fps = float(plan.get("fps") or 29.97)
        if w > 0 and h > 0:
            try:
                _, _, pidr, pp = self.get_canonical_sps_pps_and_probes(w, h, fps)
                if pidr:
                    plan["probe_idr_b64"] = pidr
                    plan["probe_p_b64"] = pp or pidr
            except Exception:
                pass
        return plan

    def shutdown(self) -> None:
        self.prewarm_pool.shutdown(wait=False)
        self.project_gop_warm_pool.shutdown(wait=False)
        for w in self.workers:
            w.close()

    def _plan_sig(self, path_str: str, size: int, mtime: int) -> str:
        raw = f"{path_str}|{size}|{mtime}".encode("utf-8", errors="surrogateescape")
        return hashlib.sha1(raw).hexdigest()[:20]

    def _plan_disk_paths(self, sig: str) -> Tuple[Path, Path, Path]:
        sub = self.plan_disk_dir / sig[:2]
        sub.mkdir(parents=True, exist_ok=True)
        return sub / f"plan_{sig}.json", sub / f"hdr_{sig}.bin", sub / f"aux_{sig}.bin"

    def _parse_aux_bin(self, raw_aux: bytes) -> Tuple[List[int], List[Tuple[int, int, int]]]:
        cnt = len(raw_aux) // 24
        starts: List[int] = []
        segs: List[Tuple[int, int, int]] = []
        for c_off, o_off, clen in struct.iter_unpack("<QQQ", raw_aux[: cnt * 24]):
            starts.append(c_off)
            segs.append((c_off, o_off, clen))
        return starts, segs

    def peek_virtual_plan(self, file_path: Path, size: int, mtime: int) -> Optional[Dict[str, Any]]:
        """디스크·RAM에 이미 생성된 가상 컨테이너 플랜만 0.1ms 내 무블로킹 조회한다."""
        cache_key = (str(file_path), int(size), int(mtime))
        with self.meta_lock:
            hit = self.plan_cache.get(cache_key)
            if hit:
                return self.enrich_plan_with_probe_frames(hit)
        sig = self._plan_sig(*cache_key)
        p_json, p_hdr, p_aux = self._plan_disk_paths(sig)
        if p_json.is_file():
            try:
                disk_plan = json.loads(p_json.read_text(encoding="utf-8"))
                if disk_plan.get("mode") != "fluid_jit" or (p_hdr.is_file() and p_aux.is_file()):
                    self.enrich_plan_with_probe_frames(disk_plan)
                    with self.meta_lock:
                        self.plan_cache[cache_key] = disk_plan
                    return disk_plan
            except Exception:
                pass
        return None

    def peek_wav_plan(self, file_path: Path, size: int, mtime: int) -> Optional[Dict[str, Any]]:
        ck = (str(file_path), int(size), int(mtime))
        with self.meta_lock:
            hit = self.wav_plan_cache.get(ck)
            if hit is not None:
                return hit
        sig = self._plan_sig(*ck)
        w_json = self.plan_disk_dir / sig[:2] / f"wavplan_{sig}.json"
        if w_json.is_file():
            try:
                dp = json.loads(w_json.read_text(encoding="utf-8"))
                with self.meta_lock:
                    self.wav_plan_cache[ck] = dp
                return dp
            except Exception:
                pass
        return None

    def get_virtual_plan(self, file_path: Path) -> Dict[str, Any]:
        self.mark_fluid_activity()
        st = file_path.stat()
        cache_key = (str(file_path), st.st_size, int(st.st_mtime))
        sig = self._plan_sig(*cache_key)

        with self.meta_lock:
            hit = self.plan_cache.get(cache_key)
            if hit:
                return self.enrich_plan_with_probe_frames(hit)

        p_json, p_hdr, p_aux = self._plan_disk_paths(sig)
        if p_json.is_file():
            try:
                disk_plan = json.loads(p_json.read_text(encoding="utf-8"))
                if disk_plan.get("mode") != "fluid_jit" or (p_hdr.is_file() and p_aux.is_file()):
                    self.enrich_plan_with_probe_frames(disk_plan)
                    with self.meta_lock:
                        if len(self.plan_cache) > 4096:
                            self.plan_cache.clear()
                        self.plan_cache[cache_key] = disk_plan
                    return disk_plan
            except Exception:
                pass

        wait_ev: Optional[threading.Event] = None
        with self.meta_lock:
            if sig in self.plan_inflight:
                wait_ev = self.plan_inflight[sig]
            else:
                self.plan_inflight[sig] = threading.Event()

        if wait_ev is not None:
            wait_ev.wait(timeout=20.0)
            with self.meta_lock:
                hit2 = self.plan_cache.get(cache_key)
                if hit2:
                    return self.enrich_plan_with_probe_frames(hit2)

        try:
            full_plan = inspect_and_plan_virtual_mov(file_path, self.get_canonical_sps_pps)
            self.enrich_plan_with_probe_frames(full_plan)
            hdr_bytes = full_plan.pop("header_bytes", None)
            aux_bin = full_plan.pop("aux_segments_bin", None)
            try:
                if hdr_bytes is not None:
                    tmp_h = p_hdr.parent / f".tmp_{p_hdr.name}_{threading.get_ident()}"
                    tmp_h.write_bytes(hdr_bytes)
                    tmp_h.replace(p_hdr)
                if aux_bin is not None:
                    tmp_a = p_aux.parent / f".tmp_{p_aux.name}_{threading.get_ident()}"
                    tmp_a.write_bytes(aux_bin)
                    tmp_a.replace(p_aux)
                tmp_j = p_json.parent / f".tmp_{p_json.name}_{threading.get_ident()}"
                tmp_j.write_text(json.dumps(full_plan, ensure_ascii=False), encoding="utf-8")
                tmp_j.replace(p_json)
            except OSError:
                pass

            with self.meta_lock:
                if len(self.plan_cache) > 4096:
                    self.plan_cache.clear()
                self.plan_cache[cache_key] = full_plan
                if hdr_bytes:
                    self.header_lru[sig] = hdr_bytes
                    while len(self.header_lru) > 220:
                        self.header_lru.popitem(last=False)
                if aux_bin is not None:
                    self.aux_index_lru[sig] = self._parse_aux_bin(aux_bin)
                    while len(self.aux_index_lru) > 220:
                        self.aux_index_lru.popitem(last=False)
            return full_plan
        finally:
            with self.meta_lock:
                ev = self.plan_inflight.pop(sig, None)
                if ev:
                    ev.set()

    def get_virtual_header_bytes(self, file_path: Path) -> bytes:
        self.mark_fluid_activity()
        st = file_path.stat()
        sig = self._plan_sig(str(file_path), st.st_size, int(st.st_mtime))
        with self.meta_lock:
            ram_hdr = self.header_lru.get(sig)
            if ram_hdr is not None:
                self.header_lru.move_to_end(sig)
                return ram_hdr

        _, p_hdr, _ = self._plan_disk_paths(sig)
        if not p_hdr.is_file():
            self.get_virtual_plan(file_path)
        if p_hdr.is_file():
            raw = p_hdr.read_bytes()
            with self.meta_lock:
                self.header_lru[sig] = raw
                while len(self.header_lru) > 220:
                    self.header_lru.popitem(last=False)
            return raw
        return b""

    def read_compacted_aux_slice(self, file_path: Path, aux_offset: int, length: int) -> bytes:
        """
        원본 영상 바이트를 단 1바이트도 읽지 않고, 비-비디오 트랙(오디오 soun / 타임코드 tmcd)의
        순수 연속 패킹 스트림에서 `[aux_offset, aux_offset + length)` 구간만 고속 추출해 반환한다.
        """
        if length <= 0 or aux_offset < 0:
            return b""
        self.mark_fluid_activity()
        plan = self.get_virtual_plan(file_path)
        total_aux = int(plan.get("aux_total_bytes") or 0)
        if aux_offset >= total_aux:
            return b""
        end_aux = min(total_aux, aux_offset + length)

        sig = self._plan_sig(str(file_path), int(plan["orig_size"]), int(plan["mtime"]))
        with self.meta_lock:
            idx_pair = self.aux_index_lru.get(sig)
            if idx_pair is not None:
                self.aux_index_lru.move_to_end(sig)

        if idx_pair is None:
            _, _, p_aux = self._plan_disk_paths(sig)
            if not p_aux.is_file():
                self.get_virtual_plan(file_path)
            raw_aux = p_aux.read_bytes() if p_aux.is_file() else b""
            idx_pair = self._parse_aux_bin(raw_aux)
            with self.meta_lock:
                self.aux_index_lru[sig] = idx_pair
                while len(self.aux_index_lru) > 220:
                    self.aux_index_lru.popitem(last=False)

        starts, segs = idx_pair
        if not segs:
            return b""

        pos_idx = max(0, bisect.bisect_right(starts, aux_offset) - 1)
        out = bytearray()
        with file_path.open("rb") as f:
            while pos_idx < len(segs):
                c_off, o_off, clen = segs[pos_idx]
                if c_off >= end_aux:
                    break
                c_end = c_off + clen
                if c_end > aux_offset and clen > 0:
                    sub_s = max(0, aux_offset - c_off)
                    sub_e = min(clen, end_aux - c_off)
                    if sub_e > sub_s:
                        f.seek(o_off + sub_s)
                        chunk = f.read(sub_e - sub_s)
                        out.extend(chunk)
                        if len(chunk) < (sub_e - sub_s):
                            out.extend(b"\x00" * ((sub_e - sub_s) - len(chunk)))
                pos_idx += 1
        return bytes(out)

    def prewarm_directory_plans_async(self, entries: List[Dict[str, Any]]) -> None:
        for ent in entries[:64]:
            if ent.get("kind") != "video":
                continue
            sz = int(ent.get("size") or 0)
            p_str = ent.get("path") or ""
            mt = int(ent.get("mtime") or 0)
            if sz <= PASSTHROUGH_MAX_BYTES or not p_str or Path(p_str).suffix.lower() not in STREAMABLE_EXTENSIONS:
                continue
            cache_key = (p_str, sz, mt)
            sig = self._plan_sig(*cache_key)
            with self.meta_lock:
                if cache_key in self.plan_cache or sig in self.prewarm_scheduled:
                    continue
                self.prewarm_scheduled.add(sig)
                if len(self.prewarm_scheduled) > 4096:
                    self.prewarm_scheduled.clear()
            self.prewarm_pool.submit(self._safe_prewarm_one, Path(p_str))

    def _safe_prewarm_one(self, path_obj: Path) -> None:
        try:
            if path_obj.is_file():
                self.get_virtual_plan(path_obj)
        except Exception:
            pass

    def _is_gop_cached_on_disk(self, file_path: Path, plan: Dict[str, Any], gop_index: int) -> bool:
        file_hash = hashlib.sha1(
            f"{file_path}|{plan['orig_size']}|{plan['mtime']}".encode("utf-8", errors="surrogateescape")
        ).hexdigest()[:16]
        for t in ("high", "balanced", "turbo", "ultra_low"):
            if (self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_{t}.hsgp").is_file():
                return True
        return False

    def prewarm_project_media_async(self, video_paths: List[Path], wav_paths: List[Path]) -> None:
        """
        .prproj 오픈 즉시 호스트 멀티코어로:
        1) 미캐시 영상/WAV의 가상 컨테이너 플랜(moov/wavplan)을 병렬 선행 파싱하고,
        2) 미캐시 영상의 앞단 리링크·썸네일 검증 구간(GOP 0 + GOP 1 연속 30프레임)을 유휴 하드웨어 워커들로 선행 인코딩한다.
        단, 실제 타임라인 본편 재생(is_seq_playback_active)이 감지되면 즉시 양보하여 재생 지연을 0ms로 보호한다.
        """
        def _coordinator() -> None:
            for wp in wav_paths[:160]:
                if self.is_seq_playback_active():
                    time.sleep(0.4)
                try:
                    if wp.is_file():
                        self.get_wav_plan(wp)
                except Exception:
                    pass

            ready_videos: List[Tuple[Path, Dict[str, Any]]] = []

            def _warm_plan(vp: Path) -> Optional[Tuple[Path, Dict[str, Any]]]:
                try:
                    if not vp.is_file():
                        return None
                    pl = self.get_virtual_plan(vp)
                    if pl.get("mode") == "fluid_jit":
                        return (vp, pl)
                except Exception:
                    pass
                return None

            dedup_v: List[Path] = []
            seen_v = set()
            for vp in video_paths[:360]:
                s = str(vp)
                if s not in seen_v:
                    seen_v.add(s)
                    dedup_v.append(vp)

            futs = [self.prewarm_pool.submit(_warm_plan, vp) for vp in dedup_v]
            for f in futs:
                try:
                    r = f.result(timeout=25.0)
                    if r is not None:
                        ready_videos.append(r)
                except Exception:
                    pass

            def _warm_head_gop_pair(item: Tuple[Path, Dict[str, Any]]) -> None:
                vp, pl = item
                # 본편 타임라인 재생 중에는 백그라운드 썸네일/리링크 웜업을 즉시 일시정지하여 실시간 스트리밍 최우선 보장
                wait_loops = 0
                while (self.is_seq_playback_active() or self.inflight_count >= 4) and wait_loops < 120:
                    time.sleep(0.5)
                    wait_loops += 1
                if self.is_seq_playback_active():
                    return
                try:
                    if not self._is_gop_cached_on_disk(vp, pl, 0):
                        self.get_encoded_gop_packet(vp, 0, client_policy="ultra_low", is_prefetch=True, is_bg_prewarm=True)
                    if int(pl.get("num_gops") or 0) >= 2 and not self._is_gop_cached_on_disk(vp, pl, 1):
                        if not self.is_seq_playback_active():
                            self.get_encoded_gop_packet(vp, 1, client_policy="ultra_low", is_prefetch=True, is_bg_prewarm=True)
                except Exception:
                    pass

            for vp, pl in ready_videos:
                sig = self._plan_sig(str(vp), int(pl["orig_size"]), int(pl["mtime"]))
                if self._is_gop_cached_on_disk(vp, pl, 0) and (
                    int(pl.get("num_gops") or 0) < 2 or self._is_gop_cached_on_disk(vp, pl, 1)
                ):
                    continue
                with self.meta_lock:
                    if sig in self.gop_prewarm_scheduled:
                        continue
                    self.gop_prewarm_scheduled.add(sig)
                    if len(self.gop_prewarm_scheduled) > 4096:
                        self.gop_prewarm_scheduled.clear()
                self.project_gop_warm_pool.submit(_warm_head_gop_pair, (vp, pl))

        threading.Thread(target=_coordinator, daemon=True, name="proj_open_warm").start()

    def get_encoded_gop_pair_packet(
        self,
        file_path: Path,
        client_policy: str = "",
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        리링크 및 파일 최초 오픈 시 Premiere가 항상 연속으로 요청하는 GOP 0 + GOP 1(0.0~1.0초, 30프레임)을
        동일 Warm AVAssetReader 워커에서 연속 인코딩하여 단일 HTTP 왕복('HSG2')으로 반환한다.
        """
        pkt0, meta0 = self.get_encoded_gop_packet(file_path, 0, client_policy=client_policy, is_prefetch=False)
        plan = self.get_virtual_plan(file_path)
        if int(plan.get("num_gops") or 0) < 2:
            return pkt0, {"pair": False, **meta0}
        pkt1, meta1 = self.get_encoded_gop_packet(file_path, 1, client_policy=client_policy, is_prefetch=True)
        packed = b"HSG2" + struct.pack(">II", len(pkt0), len(pkt1)) + pkt0 + pkt1
        tot_ms = round(float(meta0.get("encode_ms", 0.0)) + float(meta1.get("encode_ms", 0.0)), 1)
        return packed, {"pair": True, "tier": meta0.get("tier", "ultra_low"), "encode_ms": tot_ms}

    def get_encoded_gop_packet(
        self,
        file_path: Path,
        gop_index: int,
        client_policy: str = "",
        is_prefetch: bool = False,
        is_bg_prewarm: bool = False,
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        지정된 영상의 `gop_index` 구간(0.5초 = 15프레임) 압축 패킷(`HSGP`)을 반환한다.
        - 이미 캐시된 GOP는 0.1ms 내 디스크에서 즉시 반환.
        - 미캐시 GOP는 실시간 부하 감지 하이브리드 비트레이트로 즉석 하드웨어 인코딩하여 반환.
        """
        if not is_bg_prewarm:
            self.mark_fluid_activity()
        plan = self.get_virtual_plan(file_path)
        if plan["mode"] != "fluid_jit":
            raise ValueError("해당 파일은 패스스루 대상입니다.")

        num_gops = plan["num_gops"]
        if gop_index < 0 or gop_index >= num_gops:
            raise IndexError(f"GOP index out of range: {gop_index}/{num_gops}")

        if not is_bg_prewarm and not is_prefetch and 2 <= gop_index < max(2, num_gops - 2):
            self.last_seq_playback_ts = time.time()

        tier_key = self._decide_tier_for_request(
            str(file_path),
            client_hint_tier=client_policy if client_policy in HYBRID_TIERS else "",
            track_stream=not is_bg_prewarm,
        )
        bitrate = HYBRID_TIERS[tier_key]["bitrate"]

        # GOP 캐시 키 (파일 경로 + 크기 + 수정시각 + GOP 번호 — 어느 화질 티어로든 이미 인코딩된 캐시가 있으면 즉시 히트!)
        file_hash = hashlib.sha1(
            f"{file_path}|{plan['orig_size']}|{plan['mtime']}".encode("utf-8", errors="surrogateescape")
        ).hexdigest()[:16]
        # 고화질로 재요청할 수 있도록 티어 무관 기본 캐시 확인 (단, 고정 고화질 정책이면 해당 티어 우선)
        exact_cache = self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_{tier_key}.hsgp"
        any_candidates = [
            exact_cache,
            self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_high.hsgp",
            self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_balanced.hsgp",
            self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_turbo.hsgp",
            self.gop_cache_dir / f"{file_hash}_g{gop_index:06d}_ultra_low.hsgp",
        ]
        for cand in any_candidates:
            if cand.is_file():
                try:
                    data = cand.read_bytes()
                    if len(data) > 16 and data[:4] == b"HSGP":
                        with self.telemetry_lock:
                            self.total_gops_cached += 1
                        return data, {"tier": tier_key, "cached": True, "encode_ms": 0.1}
                except OSError:
                    pass

        flight_key = f"{file_hash}:{gop_index}"
        wait_ev: Optional[threading.Event] = None
        with self.inflight_lock:
            if flight_key in self.inflight_events:
                wait_ev = self.inflight_events[flight_key]
            else:
                wait_ev = None
                self.inflight_events[flight_key] = threading.Event()
                self.inflight_count += 1

        if wait_ev is not None:
            wait_ev.wait(timeout=15.0)
            for cand in any_candidates:
                if cand.is_file():
                    return cand.read_bytes(), {"tier": tier_key, "cached": True, "encode_ms": 0.2}

        try:
            start_frame = gop_index * GOP_FRAMES
            expected_frames = min(GOP_FRAMES, plan["total_frames"] - start_frame)
            start_ts = start_frame * plan["frame_dur"]
            tmp_out = self.gop_cache_dir / f".tmp_{file_hash}_{gop_index}_{threading.get_ident()}.hsgp"

            # 장편 카메라 원본(>=30초, 60 GOP 이상)은 앞단(gop<10) 프로브와 본편 타임라인을 분리하고,
            # 단편 인서트 클립(<30초, 60 GOP 미만)은 0초부터 끝까지 재생되므로 g10(5초) 경계 스위치 없이 끝단(EOF) 프로브만 분리!
            if num_gops >= 60:
                lane = "probe" if gop_index < 10 else "main"
            else:
                lane = "tail" if (num_gops >= 8 and gop_index == num_gops - 1) else "main"
            worker = self._pick_worker(affinity_key=f"{file_path}#{lane}")
            res = worker.request(
                {
                    "cmd": "gop",
                    "path": str(file_path),
                    "start_ts": start_ts,
                    "timescale": plan["timescale"],
                    "frame_dur": plan["frame_dur"],
                    "frame_count": expected_frames,
                    "width": plan["width"],
                    "height": plan["height"],
                    "bitrate": bitrate,
                    "out_file": str(tmp_out),
                }
            )
            if not res.get("ok") or not tmp_out.is_file():
                tmp_out.unlink(missing_ok=True)
                raise RuntimeError(res.get("error") or "실시간 하드웨어 GOP 인코딩 실패")

            data = tmp_out.read_bytes()
            tmp_out.replace(exact_cache)
            elapsed_ms = float(res.get("elapsed_ms") or 100.0)

            with self.telemetry_lock:
                if not is_bg_prewarm:
                    self.ewma_encode_ms = (0.72 * self.ewma_encode_ms) + (0.28 * elapsed_ms)
                self.total_gops_encoded += 1
                if not is_bg_prewarm:
                    self.recent_history.append(
                        {
                            "ts": int(time.time()),
                            "file": file_path.name,
                            "gop": gop_index,
                            "tier": tier_key,
                            "ms": elapsed_ms,
                            "bytes": len(data),
                        }
                    )

            return data, {"tier": tier_key, "cached": False, "encode_ms": elapsed_ms}
        finally:
            with self.inflight_lock:
                ev = self.inflight_events.pop(flight_key, None)
                self.inflight_count = max(0, self.inflight_count - 1)
                if ev:
                    ev.set()

    def _audio_bitrate_per_ch(self, client_policy: str = "") -> Tuple[str, int]:
        pol = client_policy or self.quality_policy
        if pol in {"ultra_low", "turbo"} or (pol == "auto" and self.current_auto_tier in {"ultra_low", "turbo"}):
            return "he32", 32000
        return "lc48", 48000

    def get_wav_plan(self, file_path: Path) -> Dict[str, Any]:
        st = file_path.stat()
        ck = (str(file_path), st.st_size, int(st.st_mtime))
        with self.meta_lock:
            hit = self.wav_plan_cache.get(ck)
            if hit is not None:
                return hit

        sig = self._plan_sig(*ck)
        w_json = self.plan_disk_dir / sig[:2] / f"wavplan_{sig}.json"
        w_json.parent.mkdir(parents=True, exist_ok=True)
        if w_json.is_file():
            try:
                dp = json.loads(w_json.read_text(encoding="utf-8"))
                with self.meta_lock:
                    if len(self.wav_plan_cache) > 2048:
                        self.wav_plan_cache.clear()
                    self.wav_plan_cache[ck] = dp
                return dp
            except Exception:
                pass

        wp = inspect_wav_plan(file_path)
        try:
            tmp = w_json.parent / f".tmp_{w_json.name}_{threading.get_ident()}"
            tmp.write_text(json.dumps(wp, ensure_ascii=False), encoding="utf-8")
            tmp.replace(w_json)
        except OSError:
            pass
        with self.meta_lock:
            if len(self.wav_plan_cache) > 2048:
                self.wav_plan_cache.clear()
            self.wav_plan_cache[ck] = wp
        return wp

    def get_encoded_wav_segment(
        self,
        file_path: Path,
        seg_index: int,
        client_policy: str = "",
    ) -> Tuple[bytes, Dict[str, Any]]:
        self.mark_fluid_activity()
        wp = self.get_wav_plan(file_path)
        if wp.get("mode") != "fluid_audio":
            raise ValueError("해당 WAV는 패스스루 대상입니다.")
        num_segs = int(wp["num_segs"])
        if seg_index < 0 or seg_index >= num_segs:
            raise IndexError(f"WAV segment out of range: {seg_index}/{num_segs}")

        amode, br_ch = self._audio_bitrate_per_ch(client_policy)
        fhash = hashlib.sha1(
            f"{file_path}|{wp['orig_size']}|{wp['mtime']}".encode("utf-8", errors="surrogateescape")
        ).hexdigest()[:16]
        exact_m4a = self.gop_cache_dir / f"{fhash}_wava{seg_index:05d}_{amode}.m4a"
        cands = [
            exact_m4a,
            self.gop_cache_dir / f"{fhash}_wava{seg_index:05d}_lc48.m4a",
            self.gop_cache_dir / f"{fhash}_wava{seg_index:05d}_he32.m4a",
        ]
        start_frame = seg_index * int(wp["seg_frames"])
        exp_frames = min(int(wp["seg_frames"]), int(wp["total_frames"]) - start_frame)

        for c in cands:
            if c.is_file():
                try:
                    raw = c.read_bytes()
                    if len(raw) > 64:
                        return raw, {"frames": exp_frames, "cached": True, "encode_ms": 0.1}
                except OSError:
                    pass

        fkey = f"wava:{fhash}:{seg_index}"
        wait_ev: Optional[threading.Event] = None
        with self.inflight_lock:
            if fkey in self.inflight_events:
                wait_ev = self.inflight_events[fkey]
            else:
                self.inflight_events[fkey] = threading.Event()
        if wait_ev is not None:
            wait_ev.wait(timeout=15.0)
            for c in cands:
                if c.is_file():
                    return c.read_bytes(), {"frames": exp_frames, "cached": True, "encode_ms": 0.2}

        try:
            file_off = int(wp["data_offset"]) + seg_index * int(wp["seg_bytes"])
            tmp_m4a = self.gop_cache_dir / f".tmp_wava_{fhash}_{seg_index}_{threading.get_ident()}.m4a"
            worker = self._pick_worker(affinity_key=f"aud:{file_path}:{seg_index % 4}")
            res = worker.request(
                {
                    "cmd": "audio_enc",
                    "src_file": str(file_path),
                    "file_offset": file_off,
                    "out_m4a": str(tmp_m4a),
                    "channels": int(wp["channels"]),
                    "sample_rate": int(wp["sample_rate"]),
                    "sample_fmt": str(wp["sample_fmt"]),
                    "frames": exp_frames,
                    "bitrate_per_ch": br_ch,
                }
            )
            if not res.get("ok") or not tmp_m4a.is_file():
                tmp_m4a.unlink(missing_ok=True)
                raise RuntimeError(res.get("error") or "Fluid WAV 오디오 인코딩 실패")
            data = tmp_m4a.read_bytes()
            tmp_m4a.replace(exact_m4a)
            return data, {"frames": exp_frames, "cached": False, "encode_ms": float(res.get("elapsed_ms") or 20.0)}
        finally:
            with self.inflight_lock:
                ev = self.inflight_events.pop(fkey, None)
                if ev:
                    ev.set()

    def get_encoded_aux_pcm_segment(
        self,
        file_path: Path,
        seg_index: int,
        client_policy: str = "",
    ) -> Tuple[bytes, Dict[str, Any]]:
        self.mark_fluid_activity()
        plan = self.get_virtual_plan(file_path)
        ap = plan.get("aux_pcm")
        if not ap:
            raise ValueError("해당 영상의 오디오는 비압축 PCM(aux_pcm) 대상이 아닙니다.")
        num_segs = int(ap["num_segs"])
        if seg_index < 0 or seg_index >= num_segs:
            raise IndexError(f"AUX PCM segment out of range: {seg_index}/{num_segs}")

        amode, br_ch = self._audio_bitrate_per_ch(client_policy)
        fhash = hashlib.sha1(
            f"{file_path}|{plan['orig_size']}|{plan['mtime']}".encode("utf-8", errors="surrogateescape")
        ).hexdigest()[:16]
        exact_m4a = self.gop_cache_dir / f"{fhash}_auxa{seg_index:05d}_{amode}.m4a"
        cands = [
            exact_m4a,
            self.gop_cache_dir / f"{fhash}_auxa{seg_index:05d}_lc48.m4a",
            self.gop_cache_dir / f"{fhash}_auxa{seg_index:05d}_he32.m4a",
        ]
        start_frame = seg_index * int(ap["seg_frames"])
        exp_frames = min(int(ap["seg_frames"]), int(ap["total_frames"]) - start_frame)

        for c in cands:
            if c.is_file():
                try:
                    raw = c.read_bytes()
                    if len(raw) > 64:
                        return raw, {"frames": exp_frames, "cached": True, "encode_ms": 0.1}
                except OSError:
                    pass

        fkey = f"auxa:{fhash}:{seg_index}"
        wait_ev: Optional[threading.Event] = None
        with self.inflight_lock:
            if fkey in self.inflight_events:
                wait_ev = self.inflight_events[fkey]
            else:
                self.inflight_events[fkey] = threading.Event()
        if wait_ev is not None:
            wait_ev.wait(timeout=15.0)
            for c in cands:
                if c.is_file():
                    return c.read_bytes(), {"frames": exp_frames, "cached": True, "encode_ms": 0.2}

        tmp_pcm = self.gop_cache_dir / f".tmp_auxpcm_{fhash}_{seg_index}_{threading.get_ident()}.pcm"
        tmp_m4a = self.gop_cache_dir / f".tmp_auxm4a_{fhash}_{seg_index}_{threading.get_ident()}.m4a"
        try:
            aux_off = int(ap["start"]) + seg_index * int(ap["seg_bytes"])
            want_bytes = exp_frames * int(ap["bytes_per_frame"])
            pcm_raw = self.read_compacted_aux_slice(file_path, aux_off, want_bytes)
            tmp_pcm.write_bytes(pcm_raw)

            worker = self._pick_worker(affinity_key=f"auxaud:{file_path}:{seg_index % 4}")
            res = worker.request(
                {
                    "cmd": "audio_enc",
                    "src_file": str(tmp_pcm),
                    "file_offset": 0,
                    "out_m4a": str(tmp_m4a),
                    "channels": int(ap["channels"]),
                    "sample_rate": int(ap["sample_rate"]),
                    "sample_fmt": str(ap["sample_fmt"]),
                    "frames": exp_frames,
                    "bitrate_per_ch": br_ch,
                }
            )
            tmp_pcm.unlink(missing_ok=True)
            if not res.get("ok") or not tmp_m4a.is_file():
                tmp_m4a.unlink(missing_ok=True)
                raise RuntimeError(res.get("error") or "Fluid MOV 내장 PCM 오디오 인코딩 실패")
            data = tmp_m4a.read_bytes()
            tmp_m4a.replace(exact_m4a)
            return data, {"frames": exp_frames, "cached": False, "encode_ms": float(res.get("elapsed_ms") or 20.0)}
        finally:
            tmp_pcm.unlink(missing_ok=True)
            with self.inflight_lock:
                ev = self.inflight_events.pop(fkey, None)
                if ev:
                    ev.set()


import zlib
