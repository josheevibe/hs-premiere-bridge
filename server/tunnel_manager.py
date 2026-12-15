#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge — 원클릭 외부 인터넷 HTTPS 터널(Cloudflare Tunnel) 및 Tailscale P2P 상태 관리기
- 공유기 포트포워딩이나 별도 회원가입 없이 로컬 호스트 데몬(127.0.0.1:19765)을 외부 HTTPS 주소로 안전하게 연결
- 앱 번들 내장 cloudflared 바이너리 우선 사용, 없을 경우 아키텍처(arm64/x86_64)에 맞는 공식 바이너리 자동 설치 지원
- 맥의 Tailscale.app 설치 및 100.x.y.z 가상 네트워크 연결 상태를 실시간 진단
"""

import os
import platform
import re
import shutil
import ssl
import subprocess
import tarfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


CLOUDFLARED_RELEASES = {
    "arm64": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-arm64.tgz",
    "x86_64": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64.tgz",
}

TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download/mac"
TRYCLOUDFLARE_URL_RE = re.compile(r"(https://[a-zA-Z0-9\-]+\.trycloudflare\.com)")
PINGGY_URL_RE = re.compile(r"(https://[a-zA-Z0-9\-]+\.(?:run\.pinggy-free\.link|free\.pinggy\.net|a\.free\.pinggy\.link))")


def detect_tailscale_state(tailscale_ips: List[str]) -> Dict[str, Any]:
    """현재 맥의 Tailscale 설치 여부 및 연결 상태 진단."""
    app_bundle = Path("/Applications/Tailscale.app")
    cli_candidates = [
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/opt/homebrew/bin/tailscale",
        "/usr/local/bin/tailscale",
        shutil.which("tailscale") or "",
    ]
    installed = app_bundle.is_dir() or any(c and Path(c).is_file() for c in cli_candidates)
    connected = len(tailscale_ips) > 0

    if connected:
        status = "connected"
    elif installed:
        status = "installed_offline"
    else:
        status = "not_installed"

    return {
        "status": status,
        "installed": installed,
        "connected": connected,
        "ips": tailscale_ips,
        "app_path": str(app_bundle) if app_bundle.is_dir() else "",
        "download_url": TAILSCALE_DOWNLOAD_URL,
    }


class PublicTunnelManager:
    """Cloudflare HTTPS 보안 터널 프로세스 생명주기 관리기."""

    def __init__(self, state_dir: Path, local_port: int = 19765):
        self.state_dir = state_dir
        self.local_port = local_port
        self.bin_dir = self.state_dir / "bin"
        self.lock = threading.RLock()

        self._proc: Optional[subprocess.Popen] = None
        self._public_url: str = ""
        self._provider: str = ""  # cloudflare | ssh_443
        self._status: str = "stopped"  # stopped | downloading | starting | active | error
        self._error: str = ""
        self._started_at: int = 0
        self._recent_logs: List[str] = []

    def locate_cloudflared_binary(self) -> Optional[Path]:
        here = Path(__file__).resolve().parent
        candidates = [
            here.parent / "bin" / "cloudflared",
            here / "bin" / "cloudflared",
            self.bin_dir / "cloudflared",
            Path("/opt/homebrew/bin/cloudflared"),
            Path("/usr/local/bin/cloudflared"),
        ]
        which_p = shutil.which("cloudflared")
        if which_p:
            candidates.append(Path(which_p))

        for cand in candidates:
            try:
                if cand.is_file() and os.access(cand, os.X_OK):
                    return cand
            except OSError:
                continue
        return None

    def ensure_cloudflared_binary(self) -> Path:
        existing = self.locate_cloudflared_binary()
        if existing:
            return existing

        with self.lock:
            self._status = "downloading"
            self._error = ""

        arch = platform.machine().lower()
        dl_url = CLOUDFLARED_RELEASES.get("arm64" if "arm" in arch or "aarch64" in arch else "x86_64")
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        tgz_path = self.bin_dir / "cloudflared.tgz"
        target_bin = self.bin_dir / "cloudflared"

        req = urllib.request.Request(dl_url, headers={"User-Agent": "HSPremiereBridge/2.1"})
        cafile = "/etc/ssl/cert.pem"
        ctx = ssl.create_default_context(cafile=cafile) if os.path.isfile(cafile) else ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=90, context=ctx) as resp, tgz_path.open("wb") as out_f:
            shutil.copyfileobj(resp, out_f, length=524288)

        with tarfile.open(tgz_path, "r:gz") as tf:
            for member in tf.getmembers():
                if Path(member.name).name == "cloudflared":
                    extracted = tf.extractfile(member)
                    if extracted:
                        with target_bin.open("wb") as bf:
                            shutil.copyfileobj(extracted, bf)
                        break

        tgz_path.unlink(missing_ok=True)
        if not target_bin.is_file():
            raise RuntimeError("터널 엔진 바이너리를 압축 해제하지 못했습니다.")
        target_bin.chmod(0o755)
        return target_bin

    def get_info(self) -> Dict[str, Any]:
        with self.lock:
            proc_alive = self._proc is not None and self._proc.poll() is None
            if self._status in {"active", "starting"} and not proc_alive:
                self._status = "stopped"
                self._public_url = ""
            return {
                "status": self._status,
                "active": self._status == "active" and bool(self._public_url) and proc_alive,
                "public_url": self._public_url,
                "provider": self._provider,
                "error": self._error,
                "started_at": self._started_at,
                "binary_installed": self.locate_cloudflared_binary() is not None,
            }

    def _spawn_and_wait_url(
        self,
        cmd: List[str],
        url_regex: re.Pattern,
        provider_name: str,
        wait_timeout: float = 14.0,
    ) -> bool:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            with self.lock:
                self._error = f"터널 프로세스 실행 실패: {exc}"
            return False

        with self.lock:
            self._proc = proc
            self._provider = provider_name
            self._status = "starting"
            self._recent_logs = []

        url_ready_event = threading.Event()

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                clean = line.strip()
                if not clean:
                    continue
                with self.lock:
                    self._recent_logs.append(clean)
                    if len(self._recent_logs) > 40:
                        self._recent_logs.pop(0)
                m = url_regex.search(clean)
                if m:
                    with self.lock:
                        if not self._public_url:
                            self._public_url = m.group(1)
                            self._status = "active"
                            self._error = ""
                            self._started_at = int(time.time())
                    url_ready_event.set()

            with self.lock:
                if self._proc is proc:
                    if self._status == "starting" and not self._public_url:
                        tail_msg = self._recent_logs[-1] if self._recent_logs else "연결 응답 없음"
                        self._error = tail_msg[:140]
                    elif self._status == "active":
                        self._status = "stopped"
                        self._public_url = ""
                    url_ready_event.set()

        threading.Thread(target=_reader, daemon=True).start()
        url_ready_event.wait(timeout=wait_timeout)
        with self.lock:
            return bool(self._public_url and self._proc is proc and proc.poll() is None)

    def start_tunnel(self, custom_token: str = "") -> Dict[str, Any]:
        with self.lock:
            if self._proc is not None and self._proc.poll() is None and self._public_url:
                return self.get_info()
            self._stop_locked()
            self._status = "starting"
            self._error = ""
            self._public_url = ""
            self._recent_logs = []

        # 고정 토큰 모드(Cloudflare Zero Trust 사용자 지정 터널)
        if custom_token.strip():
            try:
                bin_path = self.ensure_cloudflared_binary()
                proc = subprocess.Popen(
                    [str(bin_path), "tunnel", "--no-autoupdate", "--protocol", "http2", "run", "--token", custom_token.strip()],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                with self.lock:
                    self._proc = proc
                    self._provider = "cloudflare_custom"
                    self._status = "active"
                    self._started_at = int(time.time())
                return self.get_info()
            except Exception as exc:
                with self.lock:
                    self._status = "error"
                    self._error = f"고정 터널 실행 실패: {exc}"
                return self.get_info()

        # 1차: Cloudflare HTTPS 보안 터널 (HTTP/2 프로토콜 고정 + 일시적 429 제한 시 최대 3회 자동 재시도)
        cf_bin: Optional[Path] = None
        try:
            cf_bin = self.ensure_cloudflared_binary()
        except Exception as exc:
            with self.lock:
                self._error = str(exc)

        if cf_bin is not None:
            cf_cmd = [
                str(cf_bin),
                "tunnel",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "--url",
                f"http://127.0.0.1:{self.local_port}",
            ]
            for attempt in range(3):
                if attempt > 0:
                    with self.lock:
                        self._stop_locked()
                        self._status = "starting"
                    time.sleep(1.4 * attempt)
                if self._spawn_and_wait_url(cf_cmd, TRYCLOUDFLARE_URL_RE, "cloudflare", wait_timeout=13.0):
                    return self.get_info()

        # 2차 자동 폴백: Cloudflare 프로비저닝 서버 일시 혼잡(429) 시 macOS 기본 SSH 포트 443 HTTPS 터널로 즉시 우회 개통
        if Path("/usr/bin/ssh").is_file():
            with self.lock:
                self._stop_locked()
                self._status = "starting"
            ssh_cmd = [
                "/usr/bin/ssh",
                "-p",
                "443",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ConnectTimeout=8",
                "-T",
                f"-R0:127.0.0.1:{self.local_port}",
                "nokey@a.pinggy.io",
            ]
            if self._spawn_and_wait_url(ssh_cmd, PINGGY_URL_RE, "ssh_443", wait_timeout=12.0):
                return self.get_info()

        with self.lock:
            last_err = self._error or "네트워크 연결을 확인해 주세요."
            self._stop_locked()
            self._status = "error"
            self._error = f"외부 터널을 열지 못했습니다 ({last_err})"
            return self.get_info()

    def stop_tunnel(self) -> Dict[str, Any]:
        with self.lock:
            self._stop_locked()
            return self.get_info()

    def _stop_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        self._public_url = ""
        self._provider = ""
        self._status = "stopped"
        self._error = ""
