/*
 * HS Premiere Bridge v3.0.0 — Premiere Pro Companion CEP Controller
 * Fluid Real-Time Hardware Streaming & Bidirectional Virtual Drive
 */
(function () {
  "use strict";

  var cs = new CSInterface();
  var nodeRequire = (window.cep_node && window.cep_node.require) || window.require || null;
  var fs = nodeRequire ? nodeRequire("fs") : null;
  var path = nodeRequire ? nodeRequire("path") : null;
  var os = nodeRequire ? nodeRequire("os") : null;
  var cp = nodeRequire ? nodeRequire("child_process") : null;
  var httpMod = nodeRequire ? nodeRequire("http") : null;
  var httpsMod = nodeRequire ? nodeRequire("https") : null;
  var urlMod = nodeRequire ? nodeRequire("url") : null;

  var HOST_DAEMON_URL = "http://127.0.0.1:19765";
  var REMOTE_AGENT_URL = "http://127.0.0.1:19766";
  var EXPECTED_DAEMON_VER = "3.5.0";

  var TIER_LABELS = {
    high: "고화질 (4.5 Mbps)",
    balanced: "균형 (2.2 Mbps)",
    turbo: "초경량 멀티캠 (1.15 Mbps)",
    ultra_low: "극초경량 극속 (0.45 Mbps)"
  };

  var state = {
    role: localStorage.getItem("hs_bridge_role") || "remote",
    tab: localStorage.getItem("hs_bridge_v3_tab") || "stream",
    hostInput: localStorage.getItem("hs_bridge_host_input") || "",
    hostUrl: localStorage.getItem("hs_bridge_host_url") || HOST_DAEMON_URL,
    hostToken: localStorage.getItem("hs_bridge_host_token") || "",
    username: localStorage.getItem("hs_bridge_username") || "",
    qualityPolicy: localStorage.getItem("hs_bridge_v3_policy") || "auto",
    premiereInfo: { has_project: false, sequences: [] },
    virtualDrive: { mounted: false, mount_point: "", exact_mirrors: [], cache: {} },
    currentBrowsePath: "",
    parentBrowsePath: "",
    currentEntries: [],
    selectedPaths: {},
    rangeSelectActive: false,
    rangeStartIdx: -1,
    lastSharedSessionMtime: 0,
    lastSharedSessionTs: 0,
    isConnectedToHost: false,
    tunnelActive: false,
    envBusy: false
  };

  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatDisplayPath(rawPath) {
    if (!rawPath) return "홈";
    var homeStr = os ? os.homedir() : "/Users/";
    var p = String(rawPath);
    if (os && p.indexOf(homeStr) === 0) {
      p = "홈" + p.substring(homeStr.length);
    }
    var parts = p.split("/").filter(Boolean);
    return parts.length ? parts.join(" › ") : "홈";
  }

  function humanBytes(bytes) {
    var n = Number(bytes || 0);
    if (n <= 0) return "0.0 MB";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  function decodePairingCodeCEP(rawInput) {
    var s = String(rawInput || "").trim();
    if (!s) return "";
    if (s.toUpperCase().indexOf("HSB-") === 0) {
      try {
        var b64 = s.slice(4).trim().replace(/-/g, "+").replace(/_/g, "/");
        while (b64.length % 4 !== 0) b64 += "=";
        var decoded = atob(b64).trim();
        if (decoded.indexOf("http://") === 0 || decoded.indexOf("https://") === 0) {
          return decoded.replace(/\/+$/, "");
        }
        if (decoded.indexOf(":") >= 0) {
          return "http://" + decoded;
        }
      } catch (e) {
        return "";
      }
      return "";
    }
    if (s.indexOf("http://") === 0 || s.indexOf("https://") === 0) {
      return s.replace(/\/+$/, "");
    }
    if (s.indexOf(".trycloudflare.com") >= 0 || s.indexOf(".pinggy") >= 0 || s.indexOf(".lhr.life") >= 0) {
      return "https://" + s.replace(/\/+$/, "");
    }
    if (s.indexOf(":") >= 0) {
      return "http://" + s.replace(/\/+$/, "");
    }
    return "http://" + s + ":19765";
  }

  function showNotice(msg, isError) {
    var bar = document.getElementById("cepNoticeBar");
    var txt = document.getElementById("cepNoticeText");
    if (!bar || !txt) return;
    txt.style.color = isError ? "var(--danger)" : "var(--text)";
    txt.innerText = String(msg || "");
    bar.classList.remove("hidden");
  }

  function hideNotice() {
    var bar = document.getElementById("cepNoticeBar");
    if (bar) bar.classList.add("hidden");
  }

  function setProgress(visible, label, pct) {
    var box = document.getElementById("globalProgress");
    if (!box) return;
    if (!visible) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    document.getElementById("globalProgressText").innerText = label || "처리 중...";
    document.getElementById("globalProgressFill").style.width = Math.max(0, Math.min(100, pct || 0)) + "%";
  }

  /* ==================== Mac App <-> CEP Real-Time Session Sync ==================== */

  function loadSharedAppSession(onlyExternalUpdates) {
    if (!fs || !path || !os) return false;
    var sessFile = path.join(os.homedir(), ".hs_premiere_remote_bridge", "client_session.json");
    if (!fs.existsSync(sessFile)) return false;
    try {
      var st = fs.statSync(sessFile);
      if (onlyExternalUpdates && st.mtimeMs <= state.lastSharedSessionMtime) {
        return false;
      }
      var data = JSON.parse(fs.readFileSync(sessFile, "utf8"));
      state.lastSharedSessionMtime = st.mtimeMs;
      var ts = Number(data.updated_at || 0);
      if (onlyExternalUpdates && data.writer === "premiere_cep") {
        return false;
      }
      if (ts > 0) state.lastSharedSessionTs = ts;

      var changed = false;
      if (data.role && data.role !== state.role) {
        state.role = data.role;
        localStorage.setItem("hs_bridge_role", state.role);
        changed = true;
      }
      if (data.host_url && data.host_url !== state.hostUrl) {
        state.hostUrl = data.host_url;
        localStorage.setItem("hs_bridge_host_url", state.hostUrl);
        changed = true;
      }
      if (data.host_input && data.host_input !== state.hostInput) {
        state.hostInput = data.host_input;
        localStorage.setItem("hs_bridge_host_input", state.hostInput);
        changed = true;
      }
      if (data.token !== undefined && data.token !== state.hostToken) {
        state.hostToken = data.token;
        localStorage.setItem("hs_bridge_host_token", state.hostToken);
        changed = true;
      }
      if (data.username && data.username !== state.username) {
        state.username = data.username;
        localStorage.setItem("hs_bridge_username", state.username);
        changed = true;
      }
      return changed;
    } catch (e) {
      return false;
    }
  }

  function saveSharedAppSession() {
    if (!fs || !path || !os) return;
    try {
      var dir = path.join(os.homedir(), ".hs_premiere_remote_bridge");
      if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
      var sessFile = path.join(dir, "client_session.json");
      var existing = {};
      if (fs.existsSync(sessFile)) {
        try { existing = JSON.parse(fs.readFileSync(sessFile, "utf8")) || {}; } catch (e0) {}
      }
      var payload = Object.assign({}, existing, {
        writer: "premiere_cep",
        role: state.role,
        host_input: state.hostInput || state.hostUrl,
        host_url: state.hostUrl,
        token: state.hostToken,
        username: state.username,
        updated_at: Math.floor(Date.now() / 1000)
      });
      fs.writeFileSync(sessFile, JSON.stringify(payload, null, 2), "utf8");
      try { state.lastSharedSessionMtime = fs.statSync(sessFile).mtimeMs; } catch (e1) {}
    } catch (e) {}
  }

  function writePremiereLiveStateFile() {
    if (!fs || !path || !os) return;
    try {
      var dir = path.join(os.homedir(), ".hs_premiere_remote_bridge");
      if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
      var liveFile = path.join(dir, "premiere_live_state.json");
      var payload = {
        has_project: Boolean(state.premiereInfo && state.premiereInfo.has_project),
        active_project_name: (state.premiereInfo && state.premiereInfo.active_project_name) || "",
        active_project_path: (state.premiereInfo && state.premiereInfo.active_project_path) || "",
        active_sequence: (state.premiereInfo && state.premiereInfo.active_sequence) || "",
        updated_at: Math.floor(Date.now() / 1000)
      };
      fs.writeFileSync(liveFile, JSON.stringify(payload, null, 2), "utf8");
    } catch (e) {}
  }

  function openMacApp() {
    if (!cp) return;
    try {
      var child = cp.spawn("/usr/bin/open", ["-a", "/Applications/HS Premiere Bridge.app"], {
        detached: true,
        stdio: "ignore"
      });
      child.unref();
    } catch (e) {}
  }

  function openLocalPathInFinder(targetPath) {
    if (!cp || !targetPath) return;
    try {
      var child = cp.spawn("/usr/bin/open", [String(targetPath)], {
        detached: true,
        stdio: "ignore"
      });
      child.unref();
    } catch (e) {}
  }

  function evalJSX(expr) {
    return new Promise(function (resolve) {
      cs.evalScript(expr, function (res) {
        try {
          resolve(JSON.parse(res));
        } catch (e) {
          resolve({ ok: false, raw: res, error: String(e) });
        }
      });
    });
  }

  function quoteJSX(s) {
    return '"' + String(s || "").replace(/\\/g, "\\\\").replace(/"/g, '\\"') + '"';
  }

  /* ==================== Node HTTP Client & Local Daemon Guardian ==================== */

  function resolveDaemonScript() {
    if (!fs || !path) return "";
    var extDir = cs.getSystemPath(window.SystemPath.EXTENSION);
    var candidates = [
      os ? path.join(os.homedir(), ".hs_premiere_remote_bridge", "server", "bridge_daemon.py") : "",
      extDir ? path.join(extDir, "backend", "bridge_daemon.py") : "",
      "/Users/admin/Documents/Gemini/HS-Premiere-Remote-Bridge/server/bridge_daemon.py"
    ];
    for (var i = 0; i < candidates.length; i++) {
      if (candidates[i] && fs.existsSync(candidates[i])) return candidates[i];
    }
    return "";
  }

  function nodeHttpJson(fullUrl, opts) {
    return new Promise(function (resolve, reject) {
      if (!httpMod || !httpsMod || !urlMod) {
        fetch(fullUrl, opts)
          .then(function (r) { return r.json(); })
          .then(resolve)
          .catch(reject);
        return;
      }
      opts = opts || {};
      var parsed = urlMod.parse(fullUrl);
      var isHttps = parsed.protocol === "https:";
      var client = isHttps ? httpsMod : httpMod;
      var bodyBuf = null;
      var headers = Object.assign(
        {
          "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) HSPremiereBridgeCEP/3.0",
          "Connection": "close"
        },
        opts.headers || {}
      );
      if (opts.body && (opts.method || "GET") !== "GET") {
        bodyBuf = Buffer.from(String(opts.body), "utf8");
        headers["Content-Length"] = String(bodyBuf.length);
      }
      var reqOpts = {
        protocol: parsed.protocol,
        hostname: parsed.hostname,
        port: parsed.port || (isHttps ? 443 : 80),
        path: parsed.path || "/",
        method: opts.method || "GET",
        headers: headers,
        timeout: opts.timeoutMs || 28000
      };
      var req = client.request(reqOpts, function (res) {
        var chunks = [];
        res.on("data", function (c) { chunks.push(c); });
        res.on("end", function () {
          var raw = Buffer.concat(chunks).toString("utf8");
          try {
            var json = JSON.parse(raw || "{}");
            json._httpStatus = res.statusCode || 200;
            resolve(json);
          } catch (parseErr) {
            reject(new Error("응답 파싱 실패 (HTTP " + (res.statusCode || 0) + ")"));
          }
        });
      });
      req.on("timeout", function () {
        req.destroy(new Error("요청 시간이 초과되었습니다."));
      });
      req.on("error", function (err) {
        reject(err);
      });
      if (bodyBuf) req.write(bodyBuf);
      req.end();
    });
  }

  async function api(baseUrl, route, opts) {
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    if (state.hostToken && !opts.skipAuth) {
      headers["X-Bridge-Token"] = state.hostToken;
    }
    var fullUrl = String(baseUrl || "").replace(/\/+$/, "") + route;
    return await nodeHttpJson(fullUrl, {
      method: opts.method || "GET",
      headers: headers,
      body: opts.body,
      timeoutMs: opts.timeoutMs || 28000
    });
  }

  async function ensureLocalDaemon(mode) {
    var baseUrl = mode === "host" ? HOST_DAEMON_URL : REMOTE_AGENT_URL;
    var port = mode === "host" ? "19765" : "19766";
    try {
      var info = await nodeHttpJson(baseUrl + "/api/auth/info", { timeoutMs: 2000 });
      if (info && info.ok && info.version === EXPECTED_DAEMON_VER) {
        return baseUrl;
      }
    } catch (e) {}

    if (cp) {
      try {
        cp.execSync("/usr/sbin/lsof -ti tcp:" + port + " | xargs kill -9 2>/dev/null || true");
        cp.execSync("/usr/bin/pkill -9 -f 'bridge_daemon.py --mode " + mode + "' 2>/dev/null || true");
      } catch (eKill) {}
      await new Promise(function (r) { setTimeout(r, 320); });

      var appExec = "/Applications/HS Premiere Bridge.app/Contents/MacOS/HSPremiereBridge";
      var logOut = "ignore";
      if (fs && os && path) {
        try {
          var appHome = path.join(os.homedir(), ".hs_premiere_remote_bridge");
          if (!fs.existsSync(appHome)) fs.mkdirSync(appHome, { recursive: true });
          var fd = fs.openSync(path.join(appHome, mode + "_daemon.log"), "a");
          logOut = ["ignore", fd, fd];
        } catch (eLog) {}
      }

      try {
        var child = null;
        if (fs && fs.existsSync(appExec)) {
          child = cp.spawn(appExec, ["--run-daemon", mode, port], { detached: true, stdio: logOut });
        } else {
          var script = resolveDaemonScript();
          if (script) {
            child = cp.spawn("/usr/bin/python3", [script, "--mode", mode, "--port", port], { detached: true, stdio: logOut });
          }
        }
        if (child) child.unref();
      } catch (eSpawn) {}

      for (var i = 0; i < 10; i++) {
        await new Promise(function (r) { setTimeout(r, 380); });
        try {
          var chk = await nodeHttpJson(baseUrl + "/api/auth/info", { timeoutMs: 2000 });
          if (chk && chk.ok && chk.version === EXPECTED_DAEMON_VER) {
            return baseUrl;
          }
        } catch (eWait) {}
      }
    }
    return baseUrl;
  }

  async function waitTask(baseUrl, taskId, onProgress) {
    setProgress(true, "작업을 시작하고 있습니다...", 5);
    try {
      while (true) {
        var t = await api(baseUrl, "/api/tasks/" + taskId, { skipAuth: true });
        setProgress(true, t.message || "처리 중...", t.percent || 0);
        if (typeof onProgress === "function") {
          try { onProgress(t); } catch (e) {}
        }
        if (t.status === "completed") return t.result || {};
        if (t.status === "failed") throw new Error(t.error || "작업 실패");
        await new Promise(function (r) { setTimeout(r, 450); });
      }
    } finally {
      setTimeout(function () { setProgress(false); }, 700);
    }
  }

  /* ==================== UI Role, Tab & Telemetry Rendering ==================== */

  function syncInputsFromState() {
    var urlEl = document.getElementById("inputHostUrl");
    var userEl = document.getElementById("inputUsername");
    var polEl = document.getElementById("selectFluidPolicy");
    if (urlEl && document.activeElement !== urlEl) {
      urlEl.value = state.hostInput || state.hostUrl || "";
    }
    if (userEl && document.activeElement !== userEl) {
      userEl.value = state.username || "";
    }
    if (polEl && document.activeElement !== polEl) {
      polEl.value = state.qualityPolicy || "auto";
    }
  }

  function setConnBadge(connected, label) {
    var dot = document.getElementById("connDot");
    var txt = document.getElementById("connText");
    if (dot) dot.className = "status-dot" + (connected ? " connected" : "");
    if (txt) txt.innerText = label || (connected ? "연결됨" : "대기 중");
  }

  function setRole(role) {
    state.role = role === "host" ? "host" : "remote";
    localStorage.setItem("hs_bridge_role", state.role);
    document.getElementById("btnModeRemote").classList.toggle("active", state.role === "remote");
    document.getElementById("btnModeHost").classList.toggle("active", state.role === "host");
    document.getElementById("viewRemote").classList.toggle("hidden", state.role !== "remote");
    document.getElementById("viewHost").classList.toggle("hidden", state.role !== "host");
    saveSharedAppSession();
    refreshAll();
  }

  function switchTab(tab) {
    if (["stream", "browse", "env"].indexOf(tab) < 0) tab = "stream";
    state.tab = tab;
    localStorage.setItem("hs_bridge_v3_tab", tab);
    document.getElementById("tabBtnStream").classList.toggle("active", tab === "stream");
    document.getElementById("tabBtnBrowse").classList.toggle("active", tab === "browse");
    document.getElementById("tabBtnEnv").classList.toggle("active", tab === "env");
    document.getElementById("tabStream").classList.toggle("hidden", tab !== "stream");
    document.getElementById("tabBrowse").classList.toggle("hidden", tab !== "browse");
    document.getElementById("tabEnv").classList.toggle("hidden", tab !== "env");

    if (tab === "browse" && state.isConnectedToHost && state.currentEntries.length === 0) {
      loadHostRootsAndDir();
    }
  }

  function renderVirtualDriveStatus(vd) {
    state.virtualDrive = vd || { mounted: false, mount_point: "", exact_mirrors: [], cache: {} };
    var mounted = Boolean(vd && vd.mounted && vd.mount_point);
    var dot = document.getElementById("cepDriveDot");
    var title = document.getElementById("cepDriveTitle");
    var desc = document.getElementById("cepDrivePathDesc");
    var btnToggle = document.getElementById("btnCepToggleDrive");
    var btnFinder = document.getElementById("btnOpenMountedFinder");
    var btnMirrors = document.getElementById("btnCepExactMirrors");

    if (dot) dot.className = "status-dot" + (mounted ? " connected" : "");
    if (title) {
      title.innerText = mounted
        ? "마운트됨 (" + (vd.host_label || "호스트") + ")"
        : "호스트 가상 드라이브 대기 중";
    }
    if (desc) {
      desc.innerText = mounted
        ? formatDisplayPath(vd.mount_point) + " · .prproj 열기 및 Cmd+S 호스트 직접 저장 활성"
        : "호스트에 로그인하거나 드라이브 마운트를 누르면 파인더 로컬 볼륨으로 즉시 연결됩니다.";
    }
    if (btnToggle) {
      btnToggle.innerText = mounted ? "마운트 해제" : "드라이브 마운트";
      btnToggle.classList.toggle("active-toggle", !mounted);
    }
    if (btnFinder) {
      btnFinder.classList.toggle("hidden", !mounted);
    }
    var mirrors = (vd && vd.exact_mirrors) || [];
    if (btnMirrors) {
      btnMirrors.innerText = mirrors.length > 0 ? "동일 경로 연결됨 (" + mirrors.length + ")" : "/Volumes 동일 경로 연결";
    }
    var cache = (vd && vd.cache) || {};
    var cacheEl = document.getElementById("cepMetricCache");
    if (cacheEl) cacheEl.innerText = humanBytes(cache.disk_cache_bytes || 0);
  }

  function renderFluidTelemetry(tel, cacheMetrics) {
    var activeTier = (tel && tel.active_tier) || (cacheMetrics && cacheMetrics.last_host_tier) || "high";
    var streams = (tel && tel.active_streams) || 0;
    var encMs = (cacheMetrics && cacheMetrics.last_encode_ms) || (tel && tel.ewma_encode_ms) || 0;
    var label = TIER_LABELS[activeTier] || TIER_LABELS.high;

    var badge = document.getElementById("cepLiveTierBadge");
    if (badge) badge.innerText = label;
    var sEl = document.getElementById("cepMetricStreams");
    if (sEl) sEl.innerText = streams + "개";
    var mEl = document.getElementById("cepMetricEncodeMs");
    if (mEl) mEl.innerText = encMs > 0 ? Math.round(encMs) + " ms" : "대기 중";

    var hTier = document.getElementById("hostMetricTier");
    if (hTier) hTier.innerText = label;
    var hStr = document.getElementById("hostMetricStreams");
    if (hStr) hStr.innerText = streams + "개";
    var hMs = document.getElementById("hostMetricEncodeMs");
    if (hMs) hMs.innerText = encMs > 0 ? Math.round(encMs) + " ms" : "대기 중";

    if (tel && tel.quality_policy) {
      state.qualityPolicy = tel.quality_policy;
      localStorage.setItem("hs_bridge_v3_policy", state.qualityPolicy);
      var polEl = document.getElementById("selectFluidPolicy");
      if (polEl && document.activeElement !== polEl) polEl.value = state.qualityPolicy;
    }
  }

  async function pollPremiereProjectState() {
    var info = await evalJSX("hsBridgeGetProjectInfo()");
    if (info && info.ok) {
      state.premiereInfo = info;
      writePremiereLiveStateFile();
      var lbl = document.getElementById("cepActiveProjLabel");
      if (lbl) {
        lbl.innerText = info.has_project
          ? "활성 프로젝트: " + (info.active_project_name || "")
          : "열린 프로젝트 없음";
      }
    }
  }

  async function refreshAll() {
    var extUpdated = loadSharedAppSession(true);
    if (extUpdated) {
      syncInputsFromState();
      document.getElementById("btnModeRemote").classList.toggle("active", state.role === "remote");
      document.getElementById("btnModeHost").classList.toggle("active", state.role === "host");
      document.getElementById("viewRemote").classList.toggle("hidden", state.role !== "remote");
      document.getElementById("viewHost").classList.toggle("hidden", state.role !== "host");
    }

    await pollPremiereProjectState();

    if (state.role === "host") {
      try {
        var hostBase = await ensureLocalDaemon("host");
        var auth = await api(hostBase, "/api/auth/info", { skipAuth: true });
        var st = await api(hostBase, "/api/status", { skipAuth: true });
        setConnBadge(true, "호스트 Fluid 실행 중");
        renderFluidTelemetry(st.fluid_telemetry || {}, null);
        renderHostPanel(auth, st);
      } catch (e) {
        setConnBadge(false, "호스트 시작 중");
      }
      return;
    }

    var localCacheMetrics = null;
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var localSt = await api(remoteBase, "/api/status", { skipAuth: true, timeoutMs: 4000 });
      if (localSt && localSt.virtual_drive) {
        renderVirtualDriveStatus(localSt.virtual_drive);
        localCacheMetrics = localSt.virtual_drive.cache || null;
      }
    } catch (eLocal) {}

    if (!state.hostUrl) {
      state.isConnectedToHost = false;
      setConnBadge(false, "미연결");
      return;
    }

    try {
      var hostSt = await api(state.hostUrl, "/api/status", { timeoutMs: 8000 });
      if (hostSt._httpStatus === 401 || hostSt.auth_required) {
        state.isConnectedToHost = false;
        setConnBadge(false, "로그인 필요");
        return;
      }
      if (hostSt && hostSt.ok) {
        var wasDisconnected = !state.isConnectedToHost;
        state.isConnectedToHost = true;
        var hostLabel = (hostSt.hostname || "호스트") + (state.username ? " · " + state.username : "");
        setConnBadge(true, hostLabel);
        renderFluidTelemetry(hostSt.fluid_telemetry || {}, localCacheMetrics);
        if (wasDisconnected && state.tab === "browse") {
          loadHostRootsAndDir();
        }
      }
    } catch (eHost) {
      state.isConnectedToHost = false;
      setConnBadge(false, "호스트 미연결");
    }
  }

  function renderHostPanel(auth, st) {
    var tun = (auth && auth.public_tunnel) || {};
    state.tunnelActive = Boolean(tun.active && tun.public_url);
    var tunBtn = document.getElementById("btnCepToggleTunnel");
    var tunLine = document.getElementById("hostTunnelStatusLine");
    if (tunBtn) tunBtn.innerText = state.tunnelActive ? "외부 터널 끄기" : "외부 터널 켜기";
    if (tunLine) {
      tunLine.innerText = state.tunnelActive
        ? "외부 보안 터널 활성: " + tun.public_url
        : "외부 망에서 Tailscale 없이 접속하려면 외부 터널을 켜 주세요.";
    }

    var codes = (auth && auth.pairing_codes) || [];
    var box = document.getElementById("hostPairingList");
    if (box) {
      if (!codes.length) {
        box.innerHTML = '<div class="row-meta">사용 가능한 네트워크 연동 코드가 없습니다.</div>';
      } else {
        box.innerHTML = codes.map(function (c) {
          return (
            '<div style="background:var(--raised);border:1px solid var(--hairline);border-radius:8px;padding:8px;">' +
            '<div class="row" style="justify-content:space-between;margin-bottom:4px;">' +
            '<span style="font-size:12px;font-weight:600;">' + escHtml(c.label) + "</span>" +
            '<button class="btn secondary auto-w" style="height:22px;padding:0 8px;" onclick="App.copyText(\'' + escHtml(c.code) + '\')">코드 복사</button>' +
            "</div>" +
            '<div class="mono row-meta" style="overflow:hidden;text-overflow:ellipsis;">' + escHtml(c.code) + "</div>" +
            "</div>"
          );
        }).join("");
      }
    }

    var counts = (st && st.env_counts) || {};
    var sumEl = document.getElementById("hostEnvSummary");
    if (sumEl) {
      sumEl.innerText =
        "공유 가능 작업 환경 · 폰트 " + (counts.fonts || 0) +
        "개 · 템플릿 " + (counts.mogrts || 0) +
        "개 · LUT " + (counts.luts || 0) +
        "개 · 프리셋 " + (counts.presets || 0) + "개";
    }
  }

  function copyText(txt) {
    if (!cp) return;
    try {
      var p = cp.spawn("/usr/bin/pbcopy");
      p.stdin.write(String(txt || ""));
      p.stdin.end();
      showNotice("연동 코드를 클립보드에 복사했습니다.");
    } catch (e) {}
  }

  async function toggleHostTunnel() {
    try {
      var hostBase = await ensureLocalDaemon("host");
      var route = state.tunnelActive ? "/api/tunnel/stop" : "/api/tunnel/start";
      showNotice(state.tunnelActive ? "외부 보안 터널을 종료하고 있습니다..." : "외부 보안 터널을 생성하고 있습니다...");
      await api(hostBase, route, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        skipAuth: true
      });
      await refreshAll();
      showNotice(state.tunnelActive ? "외부 보안 터널이 활성화되었습니다." : "외부 보안 터널을 종료했습니다.");
    } catch (e) {
      showNotice(e.message || "외부 터널 제어 실패", true);
    }
  }

  /* ==================== Remote Login, Virtual Drive & Fluid Policy ==================== */

  async function discoverHosts() {
    var box = document.getElementById("discoveredHostsBox");
    if (!box) return;
    box.classList.remove("hidden");
    box.innerHTML = '<div class="row-meta">같은 네트워크의 호스트 본체를 찾고 있습니다...</div>';
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/discover-hosts", { skipAuth: true });
      var hosts = (res && res.hosts) || [];
      if (!hosts.length) {
        box.innerHTML = '<div class="row-meta">내부망에서 발견된 호스트가 없습니다. 연동 코드(HSB-...)를 입력해 주세요.</div>';
        return;
      }
      box.innerHTML = hosts.map(function (h) {
        var url = "http://" + h.ip + ":" + (h.port || 19765);
        return (
          '<div class="row" style="justify-content:space-between;padding:4px 0;">' +
          '<span style="font-size:12px;">' + escHtml(h.hostname || h.ip) + " (" + escHtml(h.ip) + ")</span>" +
          '<button class="btn secondary auto-w" style="height:24px;" onclick="App.pickDiscoveredHost(\'' + escHtml(url) + '\')">선택</button>' +
          "</div>"
        );
      }).join("");
    } catch (e) {
      box.innerHTML = '<div class="row-meta">주변 호스트 검색에 실패했습니다.</div>';
    }
  }

  function pickDiscoveredHost(url) {
    document.getElementById("inputHostUrl").value = url;
    document.getElementById("discoveredHostsBox").classList.add("hidden");
  }

  async function loginToHost() {
    var rawCode = document.getElementById("inputHostUrl").value.trim();
    var username = document.getElementById("inputUsername").value.trim();
    var password = document.getElementById("inputPassword").value;
    var msgBox = document.getElementById("authStatusMsg");

    var resolved = decodePairingCodeCEP(rawCode);
    if (!resolved) {
      if (msgBox) msgBox.innerText = "올바른 호스트 연동 코드(HSB-...) 또는 주소를 입력해 주세요.";
      return;
    }

    if (msgBox) msgBox.innerText = "호스트 인증 및 가상 드라이브를 연결하고 있습니다...";
    try {
      var info = await nodeHttpJson(resolved + "/api/auth/info", { timeoutMs: 10000 });
      var token = state.hostToken;
      if (info.auth_required) {
        if (!username || !password) {
          if (msgBox) msgBox.innerText = "호스트 아이디와 비밀번호를 입력해 주세요.";
          return;
        }
        var loginRes = await nodeHttpJson(resolved + "/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: username,
            password: password,
            device_name: "Premiere Pro CEP (" + (os ? os.hostname() : "Mac") + ")"
          }),
          timeoutMs: 12000
        });
        if (!loginRes.ok || !loginRes.session) {
          if (msgBox) msgBox.innerText = loginRes.error || "아이디 또는 비밀번호가 일치하지 않습니다.";
          return;
        }
        token = loginRes.session.token;
      }

      state.hostInput = rawCode;
      state.hostUrl = resolved;
      state.hostToken = token || "";
      state.username = username;
      localStorage.setItem("hs_bridge_host_input", state.hostInput);
      localStorage.setItem("hs_bridge_host_url", state.hostUrl);
      localStorage.setItem("hs_bridge_host_token", state.hostToken);
      localStorage.setItem("hs_bridge_username", state.username);
      saveSharedAppSession();

      var remoteBase = await ensureLocalDaemon("remote");
      await api(remoteBase, "/api/client/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          writer: "premiere_cep",
          role: "remote",
          host_input: state.hostInput,
          host_url: state.hostUrl,
          username: state.username,
          token: state.hostToken
        }),
        skipAuth: true
      });

      var mnt = await api(remoteBase, "/api/remote/drive-mount", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_url: state.hostUrl, token: state.hostToken }),
        skipAuth: true
      });
      if (mnt && mnt.virtual_drive) {
        renderVirtualDriveStatus(mnt.virtual_drive);
      }

      document.getElementById("inputPassword").value = "";
      if (msgBox) msgBox.innerText = "호스트 연결 및 가상 로컬 드라이브 마운트가 완료되었습니다.";
      await refreshAll();
      await loadHostRootsAndDir();
    } catch (e) {
      if (msgBox) msgBox.innerText = "호스트 연결 실패: " + (e.message || "네트워크 상태를 확인해 주세요.");
    }
  }

  async function ensureMountedLocalPath(hostPath) {
    var remoteBase = await ensureLocalDaemon("remote");
    if (!state.virtualDrive || !state.virtualDrive.mounted || !state.virtualDrive.mount_point) {
      var mnt = await api(remoteBase, "/api/remote/drive-mount", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_url: state.hostUrl, token: state.hostToken }),
        skipAuth: true
      });
      if (!mnt || !mnt.ok || !mnt.virtual_drive || !mnt.virtual_drive.mount_point) {
        throw new Error("호스트 가상 드라이브 마운트에 실패했습니다.");
      }
      renderVirtualDriveStatus(mnt.virtual_drive);
    }
    var mp = String(state.virtualDrive.mount_point).replace(/\/+$/, "");
    var cleanHost = String(hostPath || "");
    return mp + (cleanHost.indexOf("/") === 0 ? cleanHost : "/" + cleanHost);
  }

  async function toggleDriveMount() {
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var mounted = Boolean(state.virtualDrive && state.virtualDrive.mounted);
      if (mounted) {
        var un = await api(remoteBase, "/api/remote/drive-unmount", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
          skipAuth: true
        });
        renderVirtualDriveStatus(un.virtual_drive);
        showNotice("호스트 가상 드라이브 마운트를 해제했습니다.");
      } else {
        setProgress(true, "호스트 양방향 가상 드라이브를 마운트하고 있습니다...", 45);
        var mnt = await api(remoteBase, "/api/remote/drive-mount", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ host_url: state.hostUrl, token: state.hostToken }),
          skipAuth: true
        });
        setProgress(false);
        if (!mnt.ok) throw new Error("호스트에 먼저 로그인해 주세요.");
        renderVirtualDriveStatus(mnt.virtual_drive);
        showNotice("파인더에 호스트 로컬 드라이브가 마운트되었습니다.");
      }
    } catch (e) {
      setProgress(false);
      showNotice(e.message || "드라이브 마운트 제어 실패", true);
    }
  }

  function openMountedDriveInFinder() {
    if (state.virtualDrive && state.virtualDrive.mount_point) {
      openLocalPathInFinder(state.virtualDrive.mount_point);
    }
  }

  async function enableExactPathMirrors() {
    try {
      await ensureMountedLocalPath("/");
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/drive-exact-mirrors", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        skipAuth: true
      });
      if (res && res.virtual_drive) {
        renderVirtualDriveStatus(res.virtual_drive);
        var mirrors = res.virtual_drive.exact_mirrors || [];
        showNotice(
          mirrors.length > 0
            ? "동일 볼륨 경로 연결 완료: " + mirrors.join(", ")
            : "마운트 드라이브 내 자동 경로 호환 레이어로 동작합니다."
        );
      }
    } catch (e) {
      showNotice(e.message || "동일 경로 연결 실패", true);
    }
  }

  async function saveActiveProjectDirect() {
    var res = await evalJSX("hsBridgeSaveProject()");
    if (!res || !res.ok) {
      showNotice((res && res.error) || "열려 있는 프로젝트가 없습니다.", true);
      return;
    }
    await pollPremiereProjectState();
    showNotice("프로젝트를 저장했습니다 (호스트 디스크에 원본 경로로 즉시 반영됨).");
  }

  async function changeFluidPolicy(policy) {
    state.qualityPolicy = policy || "auto";
    localStorage.setItem("hs_bridge_v3_policy", state.qualityPolicy);
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/fluid-policy", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          policy: state.qualityPolicy,
          host_url: state.hostUrl,
          token: state.hostToken
        }),
        skipAuth: true
      });
      if (res && res.host_telemetry) {
        renderFluidTelemetry(res.host_telemetry, null);
      }
      showNotice("Fluid 실시간 스트리밍 화질 정책을 변경했습니다.");
    } catch (e) {
      showNotice(e.message || "화질 정책 변경 실패", true);
    }
  }

  async function clearDriveCache() {
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/drive-clear-cache", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        skipAuth: true
      });
      if (res && res.virtual_drive) renderVirtualDriveStatus(res.virtual_drive);
      showNotice("로컬 Fluid 스트리밍 캐시를 비웠습니다.");
    } catch (e) {
      showNotice("캐시를 비우지 못했습니다.", true);
    }
  }

  /* ==================== Host File Browser & 0-Second Mounted Open / Import ==================== */

  async function loadHostRootsAndDir() {
    try {
      var res = await api(state.hostUrl, "/api/fs/roots");
      if (!res || !res.ok) return;
      var sel = document.getElementById("selectHostRoot");
      var roots = res.roots || [];
      if (sel) {
        sel.innerHTML = roots.map(function (r) {
          return '<option value="' + escHtml(r.path) + '">' + escHtml(r.label) + "</option>";
        }).join("");
      }
      var initial = state.currentBrowsePath || (roots[0] && roots[0].path) || "";
      if (initial) await browseHostDir(initial);
    } catch (e) {}
  }

  async function browseHostDir(dirPath) {
    if (!dirPath) return;
    try {
      var res = await api(state.hostUrl, "/api/fs/list?path=" + encodeURIComponent(dirPath));
      if (res.error) throw new Error(res.error);
      state.currentBrowsePath = res.current_path || dirPath;
      state.parentBrowsePath = res.parent_path || "";
      state.currentEntries = res.entries || [];
      state.selectedPaths = {};
      state.rangeSelectActive = false;
      state.rangeStartIdx = -1;
      updateRangeModeUI();

      var pathBox = document.getElementById("hostCurrentPathBox");
      if (pathBox) pathBox.innerText = formatDisplayPath(state.currentBrowsePath);
      renderHostFsList();
    } catch (e) {
      showNotice(e.message || "폴더를 열람하지 못했습니다.", true);
    }
  }

  function browseHostParent() {
    if (state.parentBrowsePath) browseHostDir(state.parentBrowsePath);
  }

  function toggleNewFolderBox() {
    var box = document.getElementById("newFolderInlineBox");
    if (!box) return;
    box.classList.toggle("hidden");
    if (!box.classList.contains("hidden")) {
      document.getElementById("inputNewFolderName").focus();
    }
  }

  async function submitNewHostFolder() {
    var inp = document.getElementById("inputNewFolderName");
    var name = inp ? inp.value.trim() : "";
    if (!name || !state.currentBrowsePath) return;
    try {
      var res = await api(state.hostUrl, "/api/fs/mkdir", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ parent_path: state.currentBrowsePath, folder_name: name })
      });
      if (res.error) throw new Error(res.error);
      inp.value = "";
      document.getElementById("newFolderInlineBox").classList.add("hidden");
      await browseHostDir(res.created_path || state.currentBrowsePath);
      showNotice("호스트에 새 폴더를 생성했습니다.");
    } catch (e) {
      showNotice(e.message || "폴더 생성 실패", true);
    }
  }

  async function openCurrentBrowseDirInFinder() {
    if (!state.currentBrowsePath) return;
    try {
      var localDir = await ensureMountedLocalPath(state.currentBrowsePath);
      openLocalPathInFinder(localDir);
    } catch (e) {
      showNotice(e.message || "파인더 폴더 열기 실패", true);
    }
  }

  function renderHostFsList() {
    var box = document.getElementById("hostFsList");
    if (!box) return;
    if (!state.currentEntries.length) {
      box.innerHTML = '<div class="list-row"><span class="row-meta">이 폴더에 표시할 파일이 없습니다.</span></div>';
      syncSelectionButtons();
      return;
    }

    var kindBadges = {
      dir: "폴더",
      prproj: "프로젝트",
      video: "영상",
      audio: "오디오",
      image: "이미지",
      file: "파일"
    };

    box.innerHTML = state.currentEntries.map(function (item, idx) {
      var checked = Boolean(state.selectedPaths[item.path]);
      var selectable = item.kind !== "dir" && item.kind !== "prproj";
      var rightHtml = "";
      if (item.kind === "dir") {
        rightHtml = '<span class="row-meta">열기</span>';
      } else if (item.kind === "prproj") {
        rightHtml =
          '<button class="btn secondary auto-w" style="height:24px;padding:0 8px;" onclick="event.stopPropagation();App.openHostPrprojInPremiere(' +
          idx +
          ')">바로 열기</button>';
      } else {
        rightHtml = '<span class="row-meta">' + escHtml(item.size_human || kindBadges[item.kind] || "") + "</span>";
      }

      return (
        '<div class="list-row" onclick="App.onFsRowClick(' + idx + ')">' +
        (selectable
          ? '<input type="checkbox" ' + (checked ? "checked" : "") + ' onclick="event.stopPropagation();App.toggleFileCheck(' + idx + ')" />'
          : '<span class="row-meta" style="width:38px;">' + escHtml(kindBadges[item.kind] || "") + "</span>") +
        '<span class="row-title">' + escHtml(item.name) + "</span>" +
        rightHtml +
        "</div>"
      );
    }).join("");

    syncSelectionButtons();
  }

  function onFsRowClick(idx) {
    var item = state.currentEntries[idx];
    if (!item) return;
    if (item.kind === "dir") {
      browseHostDir(item.path);
      return;
    }
    if (item.kind === "prproj") {
      openHostPrprojInPremiere(idx);
      return;
    }
    toggleFileCheck(idx);
  }

  function toggleFileCheck(idx) {
    var item = state.currentEntries[idx];
    if (!item || item.kind === "dir" || item.kind === "prproj") return;

    if (state.rangeSelectActive) {
      if (state.rangeStartIdx < 0) {
        state.rangeStartIdx = idx;
        state.selectedPaths[item.path] = true;
        updateRangeModeUI("구간 끝 항목을 클릭해 주세요.");
      } else {
        var s = Math.min(state.rangeStartIdx, idx);
        var e = Math.max(state.rangeStartIdx, idx);
        for (var i = s; i <= e; i++) {
          var cand = state.currentEntries[i];
          if (cand && cand.kind !== "dir" && cand.kind !== "prproj") {
            state.selectedPaths[cand.path] = true;
          }
        }
        state.rangeSelectActive = false;
        state.rangeStartIdx = -1;
        updateRangeModeUI();
      }
      renderHostFsList();
      return;
    }

    if (state.selectedPaths[item.path]) {
      delete state.selectedPaths[item.path];
    } else {
      state.selectedPaths[item.path] = true;
    }
    renderHostFsList();
  }

  function selectMediaOnly() {
    state.currentEntries.forEach(function (item) {
      if (item.kind === "video" || item.kind === "audio" || item.kind === "image") {
        state.selectedPaths[item.path] = true;
      }
    });
    renderHostFsList();
  }

  function toggleRangeSelect() {
    state.rangeSelectActive = !state.rangeSelectActive;
    state.rangeStartIdx = -1;
    updateRangeModeUI(state.rangeSelectActive ? "구간 시작 항목을 클릭해 주세요." : "");
  }

  function updateRangeModeUI(customHint) {
    var btn = document.getElementById("btnRangeMode");
    var hint = document.getElementById("rangeHintBox");
    if (btn) btn.classList.toggle("active-toggle", state.rangeSelectActive);
    if (hint) {
      if (state.rangeSelectActive && customHint) {
        hint.innerText = customHint;
        hint.classList.remove("hidden");
      } else {
        hint.classList.add("hidden");
      }
    }
  }

  function clearFileSelection() {
    state.selectedPaths = {};
    state.rangeSelectActive = false;
    state.rangeStartIdx = -1;
    updateRangeModeUI();
    renderHostFsList();
  }

  function syncSelectionButtons() {
    var count = Object.keys(state.selectedPaths).length;
    var btnClear = document.getElementById("btnClearSel");
    var btnImpSel = document.getElementById("btnImportSelected");
    if (btnClear) btnClear.disabled = count === 0;
    if (btnImpSel) {
      btnImpSel.disabled = count === 0;
      btnImpSel.innerText = count > 0 ? "선택 빈 연결 (" + count + "개)" : "선택 미디어 빈 연결";
    }
  }

  async function openHostPrprojInPremiere(idx) {
    var item = state.currentEntries[idx];
    if (!item || item.kind !== "prproj") return;
    try {
      setProgress(true, "가상 로컬 드라이브에서 프로젝트를 여는 중...", 50);
      var mountedPath = await ensureMountedLocalPath(item.path);
      var res = await evalJSX("hsBridgeOpenDocument(" + quoteJSX(mountedPath) + ")");
      setProgress(false);
      if (!res || !res.ok) {
        throw new Error((res && res.error) || "Premiere Pro에서 프로젝트를 열지 못했습니다.");
      }
      await pollPremiereProjectState();
      showNotice("프로젝트를 열었습니다. 타임라인 재생 시 Fluid 실시간 스트리밍이 자동 작동합니다.");
    } catch (e) {
      setProgress(false);
      showNotice(e.message || "프로젝트 열기 실패", true);
    }
  }

  async function importHostPathsIntoPremiere(hostPaths) {
    if (!hostPaths || !hostPaths.length) return;
    try {
      setProgress(true, "마운트된 드라이브 경로로 빈에 즉시 연결 중...", 45);
      var mountedItems = [];
      for (var i = 0; i < hostPaths.length; i++) {
        var mp = await ensureMountedLocalPath(hostPaths[i]);
        mountedItems.push({ local_path: mp });
      }
      var binName = (document.getElementById("inputTargetBin").value || "").trim();
      var res = await evalJSX(
        "hsBridgeImportFilesToProject(" +
          quoteJSX(JSON.stringify(mountedItems)) +
          ", " +
          quoteJSX(binName) +
          ")"
      );
      setProgress(false);
      if (!res || !res.ok) {
        throw new Error((res && res.error) || "미디어 연결에 실패했습니다.");
      }
      clearFileSelection();
      showNotice("다운로드 대기 없이 " + (res.imported_count || mountedItems.length) + "개 미디어를 빈에 즉시 연결했습니다.");
    } catch (e) {
      setProgress(false);
      showNotice(e.message || "빈 가져오기 실패", true);
    }
  }

  function importCheckedHostFiles() {
    var paths = Object.keys(state.selectedPaths);
    importHostPathsIntoPremiere(paths);
  }

  function importAllMediaInFolder() {
    var paths = state.currentEntries
      .filter(function (x) {
        return x.kind === "video" || x.kind === "audio" || x.kind === "image";
      })
      .map(function (x) {
        return x.path;
      });
    if (!paths.length) {
      showNotice("현재 폴더에 가져올 미디어 파일이 없습니다.", true);
      return;
    }
    importHostPathsIntoPremiere(paths);
  }

  /* ==================== Environment Compare & Sync ==================== */

  function getSelectedEnvCategories() {
    var cats = [];
    ["fonts", "mogrts", "luts", "presets", "extensions", "plugins"].forEach(function (k) {
      var el = document.getElementById("chk_" + k);
      if (el && el.checked) cats.push(k);
    });
    return cats;
  }

  async function compareEnvironment() {
    if (state.envBusy) return;
    var diffBox = document.getElementById("envDiffBox");
    var warnBox = document.getElementById("envPluginWarnBox");
    state.envBusy = true;
    setProgress(true, "호스트 작업 환경과 비교하고 있습니다...", 35);
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/env-compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_url: state.hostUrl, token: state.hostToken }),
        skipAuth: true
      });
      if (res.error) throw new Error(res.error);
      var s = res.summary || {};
      var labels = {
        fonts: "설치된 폰트",
        mogrts: "자막 템플릿 (.mogrt)",
        luts: "색보정 LUT",
        presets: "프리셋 및 단축키",
        extensions: "프리미어 확장 패널",
        plugins: "외부 플러그인"
      };
      var lines = Object.keys(labels).map(function (k) {
        var item = s[k] || { host_total: 0, need_auto_migrate: 0 };
        return item.need_auto_migrate > 0
          ? labels[k] + ": 동기화 필요 " + item.need_auto_migrate + "개 (호스트 총 " + item.host_total + "개)"
          : labels[k] + ": 호스트와 일치함 (" + item.host_total + "개)";
      });
      if (diffBox) diffBox.innerText = lines.join("\n");

      var manual = ((res.diff && res.diff.plugins) || []).filter(function (p) {
        return String(p.action || "").indexOf("manual") >= 0;
      });
      if (warnBox) {
        if (manual.length) {
          warnBox.classList.remove("hidden");
          warnBox.innerText = "상용 인스톨러 별도 설치 필요 플러그인: " + manual.map(function (m) { return m.name; }).join(", ");
        } else {
          warnBox.classList.add("hidden");
        }
      }
    } catch (e) {
      showNotice(e.message || "작업 환경 비교 실패", true);
    } finally {
      state.envBusy = false;
      setProgress(false);
    }
  }

  async function migrateEnvironment() {
    var cats = getSelectedEnvCategories();
    if (!cats.length || state.envBusy) return;
    state.envBusy = true;
    try {
      var remoteBase = await ensureLocalDaemon("remote");
      var res = await api(remoteBase, "/api/remote/env-migrate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          host_url: state.hostUrl,
          token: state.hostToken,
          categories: cats
        }),
        skipAuth: true
      });
      if (res.error) throw new Error(res.error);
      if (res.task_id) {
        var done = await waitTask(remoteBase, res.task_id);
        var cnt = (done && done.installed_count) || 0;
        showNotice(
          cnt > 0
            ? "작업 환경 동기화 완료 · " + cnt + "개 항목을 설치했습니다."
            : "선택한 모든 작업 환경이 이미 호스트와 일치합니다."
        );
      }
    } catch (e) {
      showNotice(e.message || "작업 환경 동기화 실패", true);
    } finally {
      state.envBusy = false;
      compareEnvironment();
    }
  }

  /* ==================== Bootstrap ==================== */

  window.App = {
    setRole: setRole,
    switchTab: switchTab,
    hideNotice: hideNotice,
    openMacApp: openMacApp,
    copyText: copyText,
    toggleHostTunnel: toggleHostTunnel,
    discoverHosts: discoverHosts,
    pickDiscoveredHost: pickDiscoveredHost,
    loginToHost: loginToHost,
    toggleDriveMount: toggleDriveMount,
    openMountedDriveInFinder: openMountedDriveInFinder,
    enableExactPathMirrors: enableExactPathMirrors,
    saveActiveProjectDirect: saveActiveProjectDirect,
    changeFluidPolicy: changeFluidPolicy,
    clearDriveCache: clearDriveCache,
    browseHostDir: browseHostDir,
    browseHostParent: browseHostParent,
    toggleNewFolderBox: toggleNewFolderBox,
    submitNewHostFolder: submitNewHostFolder,
    openCurrentBrowseDirInFinder: openCurrentBrowseDirInFinder,
    onFsRowClick: onFsRowClick,
    toggleFileCheck: toggleFileCheck,
    selectMediaOnly: selectMediaOnly,
    toggleRangeSelect: toggleRangeSelect,
    clearFileSelection: clearFileSelection,
    openHostPrprojInPremiere: openHostPrprojInPremiere,
    importCheckedHostFiles: importCheckedHostFiles,
    importAllMediaInFolder: importAllMediaInFolder,
    compareEnvironment: compareEnvironment,
    migrateEnvironment: migrateEnvironment
  };

  document.addEventListener("DOMContentLoaded", function () {
    loadSharedAppSession(false);
    syncInputsFromState();
    setRole(state.role);
    switchTab(state.tab);
    setInterval(refreshAll, 3200);
  });
})();
