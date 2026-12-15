/**
 * Minimal Adobe CEP CSInterface compatible wrapper (CSXS 8.0 ~ 13.0+)
 */
(function (global) {
  "use strict";

  function CSInterface() {}

  CSInterface.prototype.evalScript = function (script, callback) {
    if (callback === null || callback === undefined) {
      callback = function () {};
    }
    if (global.__adobe_cep__ && typeof global.__adobe_cep__.evalScript === "function") {
      global.__adobe_cep__.evalScript(script, callback);
    } else {
      // 브라우저 단독 프리뷰/테스트 폴백
      setTimeout(function () {
        callback('{"ok":false,"error":"CEP 런타임 외부(브라우저) 모드입니다."}');
      }, 10);
    }
  };

  CSInterface.prototype.getSystemPath = function (pathType) {
    if (global.__adobe_cep__ && typeof global.__adobe_cep__.getSystemPath === "function") {
      var p = decodeURI(global.__adobe_cep__.getSystemPath(pathType));
      if (p.indexOf("file:///") === 0) {
        p = p.substring(7);
      }
      return p;
    }
    return "";
  };

  CSInterface.prototype.getHostEnvironment = function () {
    if (global.__adobe_cep__ && typeof global.__adobe_cep__.getHostEnvironment === "function") {
      try {
        return JSON.parse(global.__adobe_cep__.getHostEnvironment());
      } catch (e) {
        return null;
      }
    }
    return null;
  };

  CSInterface.prototype.openURLInDefaultBrowser = function (url) {
    if (global.cep && global.cep.util && typeof global.cep.util.openURLInDefaultBrowser === "function") {
      global.cep.util.openURLInDefaultBrowser(url);
    } else {
      global.open(url, "_blank");
    }
  };

  global.SystemPath = {
    USER_DATA: "userData",
    COMMON_FILES: "commonFiles",
    MY_DOCUMENTS: "myDocuments",
    EXTENSION: "extension",
    HOST_APPLICATION: "hostApplication"
  };

  global.CSInterface = CSInterface;
})(window);
