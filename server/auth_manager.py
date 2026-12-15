#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge — 계정 생성 · 로그인 · 세션 토큰 · 주변 호스트 자동 검색(UDP Discovery) 모듈
- 비밀번호는 평문 저장 없이 PBKDF2-HMAC-SHA256 (100,000회 + 16바이트 Salt)로만 해싱 저장
- 맥 앱(HS Premiere Bridge.app)과 프리미어 플러그인(CEP)이 client_session.json 을 통해 로그인 세션을 자동 공유
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DISCOVERY_UDP_PORT = 19767
DISCOVERY_MAGIC = "HS_PREMIERE_BRIDGE_DISCOVER_V1"


def hash_password(password: str, salt_hex: Optional[str] = None) -> Tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return salt.hex(), dk.hex()


def verify_password(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    _, calc_hex = hash_password(password, salt_hex=salt_hex)
    return hmac.compare_digest(calc_hex, expected_hash_hex)


def encode_pairing_code(host_ip: str, port: int) -> str:
    """초보자도 복사·붙여넣기 한 번으로 호스트 주소를 연결할 수 있는 짧은 연동 코드 생성."""
    raw = f"{host_ip}:{port}".encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"HSB-{b64}"


def encode_pairing_url(full_url: str) -> str:
    """외부 HTTPS 보안 터널 주소(https://...)를 짧은 연동 코드(HSB-...)로 인코딩."""
    clean = full_url.strip().rstrip("/")
    b64 = base64.urlsafe_b64encode(clean.encode("utf-8")).decode("ascii").rstrip("=")
    return f"HSB-{b64}"


def decode_pairing_code(code_or_url: str) -> str:
    """연동 코드(HSB-...) 또는 IP/도메인/URL 입력을 표준 http(s):// URL로 변환."""
    val = code_or_url.strip().rstrip("/")
    if not val:
        return ""
    if val.upper().startswith("HSB-"):
        payload = val[4:].strip()
        pad = "=" * ((4 - len(payload) % 4) % 4)
        try:
            decoded = base64.urlsafe_b64decode((payload + pad).encode("ascii")).decode("utf-8").rstrip("/")
            if "://" not in decoded:
                return f"http://{decoded}"
            return decoded
        except Exception:
            pass
    if "://" not in val:
        if val.endswith(".trycloudflare.com") or (not re.match(r"^[\d\.]+(?::\d+)?$", val) and "." in val and ":" not in val and not val.endswith(".local")):
            return f"https://{val}"
        if ":" not in val:
            return f"http://{val}:19765"
        return f"http://{val}"
    return val


class AuthManager:
    """호스트 계정 관리 및 세션 토큰 검증기."""

    def __init__(self, state_dir: Path, static_token: str = ""):
        self.state_dir = state_dir
        self.users_file = self.state_dir / "users.json"
        self.sessions_file = self.state_dir / "sessions.json"
        self.client_session_file = self.state_dir / "client_session.json"
        self.static_token = static_token
        self.lock = threading.RLock()

        self.users: Dict[str, Dict[str, Any]] = self._load_json(self.users_file, {})
        self.sessions: Dict[str, Dict[str, Any]] = self._load_json(self.sessions_file, {})

    def _load_json(self, path: Path, default: Any) -> Any:
        try:
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return default

    def _save_users(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.users_file.write_text(json.dumps(self.users, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _save_sessions(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.sessions_file.write_text(json.dumps(self.sessions, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def has_accounts(self) -> bool:
        with self.lock:
            return len(self.users) > 0

    def is_auth_required(self) -> bool:
        return bool(self.static_token) or self.has_accounts()

    def list_users_public(self) -> List[Dict[str, Any]]:
        with self.lock:
            out = []
            for uname, u in sorted(self.users.items()):
                out.append(
                    {
                        "username": uname,
                        "role": u.get("role", "editor"),
                        "display_name": u.get("display_name", uname),
                        "created_at": u.get("created_at", 0),
                    }
                )
            return out

    def create_or_update_user(
        self,
        username: str,
        password: str,
        role: str = "admin",
        display_name: str = "",
    ) -> Dict[str, Any]:
        uname = username.strip().lower()
        if len(uname) < 2:
            raise ValueError("아이디는 2자 이상 입력해 주세요.")
        if len(password) < 4:
            raise ValueError("비밀번호는 4자 이상 입력해 주세요.")

        salt_hex, hash_hex = hash_password(password)
        with self.lock:
            self.users[uname] = {
                "username": uname,
                "display_name": display_name.strip() or username.strip(),
                "role": role,
                "salt": salt_hex,
                "password_hash": hash_hex,
                "created_at": int(time.time()),
            }
            self._save_users()
        return {"username": uname, "role": role, "display_name": display_name.strip() or username.strip()}

    def delete_user(self, username: str) -> bool:
        uname = username.strip().lower()
        with self.lock:
            if uname not in self.users:
                return False
            del self.users[uname]
            # 해당 사용자의 활성 세션도 함께 만료 처리
            self.sessions = {tok: s for tok, s in self.sessions.items() if s.get("username") != uname}
            self._save_users()
            self._save_sessions()
            return True

    def login(self, username: str, password: str, device_name: str = "") -> Dict[str, Any]:
        uname = username.strip().lower()
        with self.lock:
            user = self.users.get(uname)
            if not user or not verify_password(password, user["salt"], user["password_hash"]):
                raise PermissionError("아이디 또는 비밀번호가 일치하지 않습니다.")

            token = secrets.token_urlsafe(32)
            session_obj = {
                "token": token,
                "username": uname,
                "display_name": user.get("display_name", uname),
                "role": user.get("role", "editor"),
                "device_name": device_name or os.uname().nodename,
                "issued_at": int(time.time()),
            }
            self.sessions[token] = session_obj
            self._save_sessions()
            return session_obj

    def logout(self, token: str) -> None:
        if not token:
            return
        with self.lock:
            if token in self.sessions:
                del self.sessions[token]
                self._save_sessions()

    def verify_token(self, provided_token: str) -> Optional[Dict[str, Any]]:
        if self.static_token and provided_token == self.static_token:
            return {"username": "token_user", "role": "admin"}
        if not provided_token:
            return None
        with self.lock:
            return self.sessions.get(provided_token)

    def save_client_session(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """리모트 맥북에서 로그인 성공 시 맥 앱과 프리미어 CEP 플러그인이 함께 읽는 공유 세션 저장."""
        with self.lock:
            cur = self._load_json(self.client_session_file, {})
            cur.update(data)
            cur["updated_at"] = int(time.time())
            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                self.client_session_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            return cur

    def read_client_session(self) -> Dict[str, Any]:
        with self.lock:
            return self._load_json(self.client_session_file, {})


def start_udp_discovery_responder(get_announce_payload_fn: Any) -> None:
    """같은 네트워크(와이파이/사내망)에서 리모트 맥이 호스트 맥을 IP 입력 없이 자동 발견하도록 응답."""

    def _loop() -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", DISCOVERY_UDP_PORT))
        except OSError:
            sock.close()
            return

        while True:
            try:
                data, addr = sock.recvfrom(1024)
                msg = data.decode("utf-8", errors="ignore").strip()
                if msg == DISCOVERY_MAGIC:
                    payload = get_announce_payload_fn()
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    sock.sendto(raw, addr)
            except Exception:
                time.sleep(0.5)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def discover_hosts_on_lan(timeout_sec: float = 0.8) -> List[Dict[str, Any]]:
    """로컬 네트워크 브로드캐스트로 켜져 있는 호스트 맥 목록을 자동 검색."""
    found: Dict[str, Dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.25)
    probe = DISCOVERY_MAGIC.encode("utf-8")

    targets = ["255.255.255.255", "127.0.0.1"]
    try:
        for t_ip in targets:
            try:
                sock.sendto(probe, (t_ip, DISCOVERY_UDP_PORT))
            except OSError:
                continue

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            try:
                raw, addr = sock.recvfrom(4096)
                info = json.loads(raw.decode("utf-8"))
                host_ip = addr[0]
                port = int(info.get("port", 19765))
                url = f"http://{host_ip}:{port}"
                info["discovered_ip"] = host_ip
                info["url"] = url
                found[url] = info
            except socket.timeout:
                continue
            except Exception:
                continue
    finally:
        sock.close()

    return list(found.values())
