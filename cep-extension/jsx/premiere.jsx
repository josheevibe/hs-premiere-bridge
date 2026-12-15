/*
 * HS Premiere Bridge v3.0.0 — ExtendScript Engine (ES3 100% Compatible)
 * 호환 범위: Adobe Premiere Pro CC 2018 (v12.0) ~ 2024 / 2025 / 2026+ 전 버전
 * 역할: 마운트된 양방향 가상 로컬 드라이브 기반 프로젝트 즉시 열기, 빈 임포트, 무손실 호스트 직결 저장
 */

var HSBridgeJSX = (function () {
  function escStr(s) {
    if (s === null || s === undefined) return "";
    return String(s)
      .replace(/\\/g, "\\\\")
      .replace(/"/g, '\\"')
      .replace(/\r/g, "\\r")
      .replace(/\n/g, "\\n")
      .replace(/\t/g, "\\t");
  }

  function toJson(val) {
    if (val === null || val === undefined) return "null";
    var t = typeof val;
    if (t === "number" || t === "boolean") return String(val);
    if (t === "string") return '"' + escStr(val) + '"';
    if (val instanceof Array) {
      var arr = [];
      for (var i = 0; i < val.length; i++) {
        arr.push(toJson(val[i]));
      }
      return "[" + arr.join(",") + "]";
    }
    if (t === "object") {
      var pairs = [];
      for (var k in val) {
        if (val.hasOwnProperty(k)) {
          pairs.push('"' + escStr(k) + '":' + toJson(val[k]));
        }
      }
      return "{" + pairs.join(",") + "}";
    }
    return "null";
  }

  function parseJsonString(str) {
    if (!str) return null;
    if (typeof JSON !== "undefined" && JSON.parse) {
      return JSON.parse(str);
    }
    return eval("(" + str + ")");
  }

  function getProjectInfo() {
    try {
      if (!app || !app.project || !app.project.path) {
        return toJson({
          ok: true,
          has_project: false,
          app_version: app && app.version ? String(app.version) : ""
        });
      }
      var proj = app.project;
      var seqNames = [];
      if (proj.sequences) {
        for (var i = 0; i < proj.sequences.numSequences; i++) {
          seqNames.push(String(proj.sequences[i].name));
        }
      }
      var activeSeqName = proj.activeSequence ? String(proj.activeSequence.name) : "";
      return toJson({
        ok: true,
        has_project: true,
        active_project_name: String(proj.name || ""),
        active_project_path: String(proj.path || ""),
        active_sequence: activeSeqName,
        sequences: seqNames,
        app_version: app.version ? String(app.version) : ""
      });
    } catch (e) {
      return toJson({ ok: false, error: String(e) });
    }
  }

  function saveActiveProject() {
    try {
      if (!app || !app.project || !app.project.path) {
        return toJson({ ok: false, error: "열려 있는 프로젝트가 없습니다." });
      }
      app.project.save();
      return toJson({
        ok: true,
        name: String(app.project.name || ""),
        path: String(app.project.path || "")
      });
    } catch (e) {
      return toJson({ ok: false, error: String(e) });
    }
  }

  function openMountedDocument(prprojPath) {
    try {
      if (!prprojPath || String(prprojPath).length === 0) {
        return toJson({ ok: false, error: "프로젝트 경로가 비어 있습니다." });
      }
      var projFile = new File(prprojPath);
      if (!projFile.exists) {
        return toJson({ ok: false, error: "마운트된 드라이브에서 프로젝트 파일을 찾을 수 없습니다: " + prprojPath });
      }
      if (app.project && app.project.path && String(app.project.path) !== String(projFile.fsName)) {
        try {
          app.project.save();
        } catch (eSave) {}
      }
      if (!app.project || String(app.project.path) !== String(projFile.fsName)) {
        app.openDocument(projFile.fsName, true, true, true, true);
      }
      return toJson({
        ok: true,
        project_name: app.project ? String(app.project.name || "") : "",
        project_path: app.project ? String(app.project.path || projFile.fsName) : projFile.fsName
      });
    } catch (e) {
      return toJson({ ok: false, error: String(e) });
    }
  }

  function findOrCreateBin(binName) {
    if (!binName || String(binName).length === 0 || !app.project || !app.project.rootItem) {
      return app.project.rootItem;
    }
    var root = app.project.rootItem;
    for (var i = 0; i < root.children.numItems; i++) {
      var ch = root.children[i];
      if (ch && ch.type === 2 && String(ch.name) === String(binName)) {
        return ch;
      }
    }
    return root.createBin(String(binName));
  }

  function importFilesToActiveProject(pathsJson, targetBinName) {
    try {
      if (!app || !app.project || !app.project.rootItem) {
        return toJson({ ok: false, error: "먼저 Premiere Pro 프로젝트를 열어 주세요." });
      }
      var items = parseJsonString(pathsJson);
      if (!items || !items.length) {
        return toJson({ ok: false, error: "가져올 미디어 목록이 비어 있습니다." });
      }
      var destBin = findOrCreateBin(targetBinName);
      var importPaths = [];
      for (var i = 0; i < items.length; i++) {
        var rawPath = typeof items[i] === "string" ? items[i] : items[i].local_path;
        if (!rawPath) continue;
        var f = new File(rawPath);
        if (f.exists) {
          importPaths.push(f.fsName);
        }
      }
      if (importPaths.length === 0) {
        return toJson({ ok: false, error: "마운트된 드라이브 경로에서 대상 파일을 찾을 수 없습니다." });
      }
      app.project.importFiles(importPaths, true, destBin, false);
      return toJson({
        ok: true,
        imported_count: importPaths.length,
        bin_name: targetBinName ? String(targetBinName) : ""
      });
    } catch (e) {
      return toJson({ ok: false, error: String(e) });
    }
  }

  return {
    getProjectInfo: getProjectInfo,
    saveActiveProject: saveActiveProject,
    openMountedDocument: openMountedDocument,
    importFilesToActiveProject: importFilesToActiveProject
  };
})();

function hsBridgeGetProjectInfo() {
  return HSBridgeJSX.getProjectInfo();
}

function hsBridgeSaveProject() {
  return HSBridgeJSX.saveActiveProject();
}

function hsBridgeOpenDocument(prprojPath) {
  return HSBridgeJSX.openMountedDocument(prprojPath);
}

function hsBridgeImportFilesToProject(pathsJson, targetBinName) {
  return HSBridgeJSX.importFilesToActiveProject(pathsJson, targetBinName);
}
