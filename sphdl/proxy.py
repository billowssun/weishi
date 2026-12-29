"""本地微信视频号主页捕获代理（仅解密 channels.weixin.qq.com，其余流量直通转发）。

核心特性：
1. 支持 macOS / Windows 本机自签名 CA 证书生成与一键信任。
2. 支持 macOS 微信 4.2+ 网页兼容模式一键切换（自动备份并修改 engineConfig.json 的 handleFinder）。
3. macOS 通过原生系统授权弹窗设置/恢复系统代理，并实时校验系统代理是否真实生效。
4. 仅对 channels.weixin.qq.com 做中间人解析与脚本注入，其余 HTTPS 流量纯 TCP 直通转发。
5. 通过同源 HTTPS 端点 /__weishi_capture__ 回传捕获数据（彻底避免 Mixed Content 拦截）。
6. 在微信视频号主页内注入悬浮工具条，支持「自动翻页拉取本主页全部视频」，无需手动下滑。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import select
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from sphdl.config import CONFIG_DIR

CERT_DIR = CONFIG_DIR / "certs"
CA_KEY = CERT_DIR / "weishi-ca.key"
CA_CERT = CERT_DIR / "weishi-ca.crt"
HOSTS_DIR = CERT_DIR / "hosts"

MITM_HOSTS = {
    "channels.weixin.qq.com",
}

_HOOK_TEMPLATE = r"""<script data-weishi-hook="1">
(function(){
  if (window.__WEISHI_HOOKED__) return;
  window.__WEISHI_HOOKED__ = true;
  var PUSH_URL = "/__weishi_capture__";
  var AUTO_START = __AUTO_SCROLL__;
  var seen = Object.create(null);
  var totalCaptured = 0;
  var scrolling = false;
  var scrollTimer = null;
  var idleRounds = 0;
  var lastCount = 0;

  function extractObjects(node, depth, out) {
    if (!node || typeof node !== "object" || depth > 9) return;
    if (Array.isArray(node)) {
      for (var i = 0; i < node.length; i++) extractObjects(node[i], depth + 1, out);
      return;
    }
    var desc = node.objectDesc || node.object_desc;
    if (desc && Array.isArray(desc.media) && desc.media.length > 0) {
      var m = desc.media[0];
      var url = (m.url || "") + (m.urlToken || m.url_token || "");
      var id = String(node.id || node.exportId || node.objectId || m.url || "");
      if (url && id && !seen[id]) {
        seen[id] = 1;
        out.push({
          id: id,
          export_id: String(node.exportId || ""),
          author: String(node.nickname || (node.contact && node.contact.nickname) || ""),
          username: String(node.username || (node.contact && node.contact.username) || ""),
          avatar: String((node.contact && node.contact.headUrl) || ""),
          title: String(desc.description || "").trim(),
          cover_url: String(m.coverUrl || m.thumbUrl || m.fullThumbUrl || ""),
          video_url: url,
          decode_key: String(m.decodeKey || m.decode_key || ""),
          duration: Number(m.videoPlayLen || Math.round((m.videoPlayLenMs || 0) / 1000) || 0),
          file_size: Number(m.fileSize || 0),
          width: Number(m.width || 0),
          height: Number(m.height || 0),
          createtime: Number(node.createtime || node.createTime || 0),
          like_count: Number(node.likeCount || 0),
          comment_count: Number(node.commentCount || 0),
          forward_count: Number(node.forwardCount || 0),
          fav_count: Number(node.favCount || 0)
        });
      }
    }
    var keys = Object.keys(node);
    for (var k = 0; k < keys.length; k++) {
      var v = node[keys[k]];
      if (v && typeof v === "object") extractObjects(v, depth + 1, out);
    }
  }

  function updateBar() {
    var cnt = document.getElementById("__weishi_cnt");
    var btn = document.getElementById("__weishi_btn");
    if (cnt) cnt.textContent = "已捕获 " + totalCaptured + " 条";
    if (btn) {
      btn.textContent = scrolling ? "停止自动翻页" : "自动采集本主页";
      btn.style.background = scrolling ? "#dc2626" : "#0f6b54";
    }
  }

  function report(data) {
    try {
      var items = [];
      extractObjects(data, 0, items);
      if (!items.length) return;
      totalCaptured += items.length;
      updateBar();
      fetch(PUSH_URL, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({items: items})
      }).catch(function(){});
    } catch (e) {}
  }

  var origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    var obj = origParse.call(this, text, reviver);
    if (obj && typeof obj === "object" && typeof text === "string") {
      if (text.indexOf("objectDesc") !== -1 || text.indexOf("object_desc") !== -1 || text.indexOf("decodeKey") !== -1 || text.indexOf("decode_key") !== -1 || text.indexOf("finderUserPage") !== -1) {
        setTimeout(function(){ report(obj); }, 0);
      }
    }
    return obj;
  };

  if (window.Response && Response.prototype && Response.prototype.json) {
    var origRespJson = Response.prototype.json;
    Response.prototype.json = function() {
      return origRespJson.apply(this, arguments).then(function(data) {
        if (data && typeof data === "object") setTimeout(function(){ report(data); }, 0);
        return data;
      });
    };
  }

  if (window.XMLHttpRequest) {
    var origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function() {
      this.addEventListener("load", function() {
        try {
          if (typeof this.responseText === "string" && (this.responseText.indexOf("objectDesc") !== -1 || this.responseText.indexOf("object_desc") !== -1 || this.responseText.indexOf("decodeKey") !== -1)) {
            report(origParse(this.responseText));
          }
        } catch (e) {}
      });
      return origSend.apply(this, arguments);
    };
  }

  function findScrollTarget() {
    var best = document.scrollingElement || document.documentElement;
    var bestDiff = (best.scrollHeight || 0) - (best.clientHeight || 0);
    var all = document.querySelectorAll("div, main, section");
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      var diff = el.scrollHeight - el.clientHeight;
      if (diff > bestDiff && diff > 120) {
        var st = getComputedStyle(el);
        if (st.overflowY === "auto" || st.overflowY === "scroll" || st.overflowY === "overlay") {
          best = el;
          bestDiff = diff;
        }
      }
    }
    return best;
  }

  function stopAutoScroll() {
    scrolling = false;
    if (scrollTimer) { clearInterval(scrollTimer); scrollTimer = null; }
    updateBar();
  }

  function startAutoScroll() {
    if (scrolling) { stopAutoScroll(); return; }
    scrolling = true;
    idleRounds = 0;
    lastCount = totalCaptured;
    updateBar();
    scrollTimer = setInterval(function() {
      var target = findScrollTarget();
      if (target) {
        target.scrollTop = target.scrollHeight;
        window.scrollTo(0, document.body.scrollHeight);
      }
      if (totalCaptured > lastCount) {
        lastCount = totalCaptured;
        idleRounds = 0;
      } else {
        idleRounds += 1;
        if (idleRounds >= 5) {
          stopAutoScroll();
        }
      }
    }, 1600);
  }

  function mountBar() {
    if (document.getElementById("__weishi_bar") || !document.body) return;
    var bar = document.createElement("div");
    bar.id = "__weishi_bar";
    bar.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483647;display:flex;align-items:center;gap:10px;padding:8px 12px;border-radius:999px;background:rgba(17,24,39,.92);color:#fff;font:13px/1.2 -apple-system,BlinkMacSystemFont,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.28);backdrop-filter:blur(8px);";
    bar.innerHTML = '<span style="font-weight:700;color:#34d399">微拾</span><span id="__weishi_cnt">已捕获 0 条</span><button id="__weishi_btn" style="border:none;border-radius:999px;padding:6px 12px;background:#0f6b54;color:#fff;font-weight:600;cursor:pointer;font-size:12px">自动采集本主页</button>';
    document.body.appendChild(bar);
    document.getElementById("__weishi_btn").onclick = startAutoScroll;
    updateBar();
    if (AUTO_START && /profile|user|author/i.test(location.href)) {
      setTimeout(function(){ if (!scrolling) startAutoScroll(); }, 1800);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountBar);
  } else {
    mountBar();
  }
  setInterval(mountBar, 2000);
})();
</script>"""


def _find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        "/usr/bin/openssl",
        "/opt/homebrew/bin/openssl",
        "/usr/local/bin/openssl",
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _find_wechat_engine_configs() -> list[Path]:
    """查找本机微信 4.2+ 的 engineConfig.json 路径。"""
    results: list[Path] = []
    if sys.platform == "darwin":
        base = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/app_data/radium/users"
        if base.exists():
            results.extend(base.glob("*/xworker/liteapp/local/packages/*/engineConfig/*/dist/engineConfig.json"))
    elif os.name == "nt":
        for root in (
            Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat",
            Path.home() / "Documents" / "WeChat Files",
        ):
            if root.exists():
                results.extend(root.rglob("engineConfig.json"))
    return sorted({p.resolve() for p in results if p.is_file()})


_WECHAT_MODE_OVERRIDE: bool | None = None


def wechat_web_mode_status() -> dict:
    """检查微信 4.2+ 网页兼容模式（handleFinder=false）状态。"""
    files = _find_wechat_engine_configs()
    if not files:
        # macOS 沙箱可能禁止直接枚举 ~/Library/Containers/com.tencent.xinWeChat
        has_wechat_app = sys.platform == "darwin" and Path("/Applications/WeChat.app").exists()
        return {
            "found": has_wechat_app,
            "enabled": bool(_WECHAT_MODE_OVERRIDE),
            "files": 1 if _WECHAT_MODE_OVERRIDE is not None else 0,
            "needs_auth": has_wechat_app,
        }
    enabled_all = True
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            fs = data.get("featureSwitch") if isinstance(data, dict) else None
            if isinstance(fs, dict) and fs.get("handleFinder", True) is not False:
                enabled_all = False
        except (OSError, ValueError):
            enabled_all = False
    return {"found": True, "enabled": enabled_all, "files": len(files), "needs_auth": False}


def set_wechat_web_mode(enable: bool) -> tuple[bool, str]:
    """切换微信 4.2+ 视频号网页兼容模式（开启时将 handleFinder 设为 false，关闭时恢复 true）。"""
    files = _find_wechat_engine_configs()
    if not files and sys.platform == "darwin":
        # 通过单行 base64 + macOS 原生管理员授权执行修改，避免 AppleScript 换行转义报错
        import base64
        val = "False" if enable else "True"
        home_str = str(Path.home())
        py_inline = (
            "import json, pathlib\n"
            f"base = pathlib.Path({home_str!r}) / 'Library/Containers/com.tencent.xinWeChat/Data/Documents/app_data/radium/users'\n"
            "files = list(base.glob('*/xworker/liteapp/local/packages/*/engineConfig/*/dist/engineConfig.json'))\n"
            "n = 0\n"
            "for p in files:\n"
            " raw = p.read_text('utf-8')\n"
            " bak = p.with_name(p.name + '.weishi.bak')\n"
            " if not bak.exists(): bak.write_text(raw, 'utf-8')\n"
            " d = json.loads(raw)\n"
            f" d.setdefault('featureSwitch', {{}})['handleFinder'] = {val}\n"
            " p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + '\\n', 'utf-8')\n"
            " n += 1\n"
            "print(n)\n"
        )
        b64 = base64.b64encode(py_inline.encode("utf-8")).decode("ascii")
        cmd = f"/usr/bin/python3 -c \"import base64;exec(base64.b64decode('{b64}'))\""
        escaped = cmd.replace("\\", "\\\\").replace('"', '\\"')
        res = subprocess.run(
            ["osascript", "-e", f'do shell script "{escaped}" with administrator privileges'],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            cnt = int((res.stdout.strip() or "0").splitlines()[-1]) if res.stdout.strip().splitlines() else 0
            if cnt == 0:
                return False, "macOS 隐私限制阻止了微拾访问微信目录，请在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」勾选微拾后再试"
            global _WECHAT_MODE_OVERRIDE
            _WECHAT_MODE_OVERRIDE = enable
            if enable:
                return True, f"已为 {cnt} 处微信 4.2 配置开启网页兼容模式，请完全退出微信（Command+Q）并重新打开微信"
            return True, f"已恢复 {cnt} 处微信默认配置，重启微信后生效"
        err_detail = (res.stderr or res.stdout or "").strip()
        return False, "修改微信 4.2 配置失败：" + (err_detail[:120] if err_detail else "用户取消了授权")
    if not files:
        return False, "未找到微信 4.2 的 engineConfig.json（若你使用的是旧版微信 3.x，无需此步）"
    changed = 0
    for p in files:
        try:
            raw = p.read_text(encoding="utf-8")
            bak = p.with_name(p.name + ".weishi.bak")
            if not bak.exists():
                bak.write_text(raw, encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("featureSwitch"), dict):
                data["featureSwitch"]["handleFinder"] = (not enable)
                p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                changed += 1
        except (OSError, ValueError) as exc:
            return False, f"修改配置失败：{exc}"
    if enable:
        return True, f"已为 {changed} 处微信配置开启视频号网页兼容模式，请完全退出并重新打开微信即可生效"
    return True, f"已恢复 {changed} 处微信默认配置，重启微信后生效"


def ensure_ca_cert() -> tuple[Path, Path]:
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    HOSTS_DIR.mkdir(parents=True, exist_ok=True)
    if CA_KEY.exists() and CA_CERT.exists():
        return CA_CERT, CA_KEY
    openssl = _find_openssl()
    if not openssl:
        raise RuntimeError("未找到 openssl，无法生成本地捕获证书")
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(CA_KEY),
            "-out", str(CA_CERT),
            "-days", "3650",
            "-subj", "/CN=Weishi Local Capture CA/O=Weishi",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,digitalSignature,cRLSign,keyCertSign",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        os.chmod(CA_KEY, 0o600)
    except OSError:
        pass
    return CA_CERT, CA_KEY


def is_ca_trusted() -> bool:
    if not CA_CERT.exists():
        return False
    if sys.platform == "darwin":
        res = subprocess.run(
            ["security", "verify-cert", "-c", str(CA_CERT)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    if os.name == "nt":
        res = subprocess.run(
            ["certutil", "-user", "-verifystore", "Root", "Weishi Local Capture CA"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    return False


def install_ca_cert() -> tuple[bool, str]:
    cert, _ = ensure_ca_cert()
    if sys.platform == "darwin":
        res = subprocess.run(
            ["security", "add-trusted-cert", "-r", "trustRoot", "-k",
             str(Path.home() / "Library/Keychains/login.keychain-db"), str(cert)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, "本地捕获证书已安装并受系统信任"
        return False, (res.stderr or res.stdout or "用户取消了证书安装").strip()
    if os.name == "nt":
        res = subprocess.run(
            ["certutil", "-user", "-addstore", "Root", str(cert)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, "本地捕获证书已安装到当前用户受信任根证书"
        return False, (res.stderr or res.stdout or "证书安装失败").strip()
    return False, f"请手动信任证书文件：{cert}"


def _active_macos_services() -> list[str]:
    res = subprocess.run(["networksetup", "-listallnetworkservices"], capture_output=True, text=True)
    if res.returncode != 0:
        return ["Wi-Fi"]
    services = []
    for line in res.stdout.splitlines()[1:]:
        name = line.strip()
        if not name or name.startswith("*"):
            continue
        info = subprocess.run(["networksetup", "-getinfo", name], capture_output=True, text=True)
        if "IP address:" in info.stdout and "IP address: none" not in info.stdout:
            services.append(name)
    return services or ["Wi-Fi"]


def is_system_proxy_active(host: str = "127.0.0.1", port: int = 8899) -> bool:
    """真实查询操作系统当前网络代理是否已指向本软件。"""
    if sys.platform == "darwin":
        for svc in _active_macos_services():
            res = subprocess.run(["networksetup", "-getsecurewebproxy", svc], capture_output=True, text=True)
            out = res.stdout
            if "Enabled: Yes" in out and f"Server: {host}" in out and f"Port: {port}" in out:
                return True
        return False
    if os.name == "nt":
        key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        r1 = subprocess.run(["reg", "query", key, "/v", "ProxyEnable"], capture_output=True, text=True)
        r2 = subprocess.run(["reg", "query", key, "/v", "ProxyServer"], capture_output=True, text=True)
        return "0x1" in r1.stdout and f"{host}:{port}" in r2.stdout
    return False


def set_system_proxy(enabled: bool, host: str = "127.0.0.1", port: int = 8899) -> tuple[bool, str]:
    """开启或关闭系统 HTTP/HTTPS 代理（macOS 自动使用原生管理员授权，不静默失败）。"""
    if sys.platform == "darwin":
        services = _active_macos_services()
        cmds = []
        for svc in services:
            q = svc.replace('"', '\\"')
            if enabled:
                cmds.append(f'/usr/sbin/networksetup -setwebproxy "{q}" {host} {int(port)}')
                cmds.append(f'/usr/sbin/networksetup -setsecurewebproxy "{q}" {host} {int(port)}')
                cmds.append(f'/usr/sbin/networksetup -setwebproxystate "{q}" on')
                cmds.append(f'/usr/sbin/networksetup -setsecurewebproxystate "{q}" on')
            else:
                cmds.append(f'/usr/sbin/networksetup -setwebproxystate "{q}" off')
                cmds.append(f'/usr/sbin/networksetup -setsecurewebproxystate "{q}" off')
        shell_cmd = " && ".join(cmds)
        # 先尝试直接执行（如用户免密或已有权限）
        direct = subprocess.run(["/bin/sh", "-c", shell_cmd], capture_output=True, text=True)
        if direct.returncode == 0 and (not enabled or is_system_proxy_active(host, port)):
            return True, f"已为 {', '.join(services)} {'开启' if enabled else '关闭'}系统代理"
        # 否则弹出 macOS 原生授权弹窗
        escaped = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        osa = subprocess.run(
            ["osascript", "-e", f'do shell script "{escaped}" with administrator privileges'],
            capture_output=True,
            text=True,
        )
        if osa.returncode == 0:
            return True, f"已为 {', '.join(services)} {'开启' if enabled else '关闭'}系统代理"
        return False, "系统代理设置被取消或未获授权（也可手动将系统 HTTPS 代理设为 127.0.0.1:" + str(port) + "）"

    if os.name == "nt":
        key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        if enabled:
            subprocess.run(["reg", "add", key, "/v", "ProxyEnable", "/t", "REG_DWORD", "/d", "1", "/f"], capture_output=True)
            subprocess.run(["reg", "add", key, "/v", "ProxyServer", "/t", "REG_SZ", "/d", f"{host}:{port}", "/f"], capture_output=True)
        else:
            subprocess.run(["reg", "add", key, "/v", "ProxyEnable", "/t", "REG_DWORD", "/d", "0", "/f"], capture_output=True)
        return True, f"已{'开启' if enabled else '关闭'} Windows 系统代理"
    return False, "请手动配置系统代理"


def _extract_from_json_payload(payload: object) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    stack = [(payload, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > 10:
            continue
        if isinstance(node, list):
            for entry in node:
                if isinstance(entry, (dict, list)):
                    stack.append((entry, depth + 1))
        elif isinstance(node, dict):
            desc = node.get("objectDesc") or node.get("object_desc")
            if isinstance(desc, dict) and isinstance(desc.get("media"), list) and desc["media"]:
                m = desc["media"][0]
                if isinstance(m, dict):
                    url = str(m.get("url") or "") + str(m.get("urlToken") or m.get("url_token") or "")
                    vid = str(node.get("id") or node.get("exportId") or node.get("objectId") or "")
                    if url and (vid or url) not in seen:
                        seen.add(vid or url)
                        contact = node.get("contact") if isinstance(node.get("contact"), dict) else {}
                        items.append({
                            "id": vid or hashlib.sha1(url.encode()).hexdigest()[:16],
                            "export_id": str(node.get("exportId") or ""),
                            "author": str(node.get("nickname") or contact.get("nickname") or "").strip(),
                            "username": str(node.get("username") or contact.get("username") or "").strip(),
                            "avatar": str(contact.get("headUrl") or ""),
                            "title": str(desc.get("description") or "").strip(),
                            "cover_url": str(m.get("coverUrl") or m.get("thumbUrl") or m.get("fullThumbUrl") or ""),
                            "video_url": url,
                            "decode_key": str(m.get("decodeKey") or m.get("decode_key") or ""),
                            "duration": int(m.get("videoPlayLen") or round(int(m.get("videoPlayLenMs") or 0) / 1000) or 0),
                            "file_size": int(m.get("fileSize") or 0),
                            "width": int(m.get("width") or 0),
                            "height": int(m.get("height") or 0),
                            "createtime": int(node.get("createtime") or node.get("createTime") or 0),
                            "like_count": int(node.get("likeCount") or 0),
                            "comment_count": int(node.get("commentCount") or 0),
                            "forward_count": int(node.get("forwardCount") or 0),
                            "fav_count": int(node.get("favCount") or 0),
                        })
            for val in node.values():
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))
    return items


class CaptureProxy:
    """仅拦截 channels.weixin.qq.com 的轻量 HTTPS 代理服务器。"""

    def __init__(self, app_port: int, on_capture):
        self.app_port = app_port
        self.on_capture = on_capture
        self.port = 8899
        self.auto_scroll = True
        self.mitm_hits = 0
        self.recent_requests: list[dict] = []
        self.last_message = ""
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._system_proxy_set = False
        self._cert_lock = threading.Lock()
        self._host_certs: dict[str, tuple[Path, Path]] = {}

    @property
    def running(self) -> bool:
        return self._running

    def status(self) -> dict:
        sys_active = is_system_proxy_active("127.0.0.1", self.port) if self._running else False
        return {
            "running": self._running,
            "port": self.port,
            "ca_exists": CA_CERT.exists(),
            "ca_trusted": is_ca_trusted(),
            "ca_path": str(CA_CERT),
            "system_proxy": sys_active,
            "auto_scroll": self.auto_scroll,
            "mitm_hits": self.mitm_hits,
            "recent_requests": list(self.recent_requests[-12:]),
            "wechat_mode": wechat_web_mode_status(),
            "message": self.last_message,
        }

    def start(self, port: int = 8899, enable_system_proxy: bool = True) -> dict:
        if self._running:
            return self.status()
        ensure_ca_cert()
        self.mitm_hits = 0
        sock = None
        bound_port = port
        for candidate in list(range(port, min(port + 30, 65535))) + [0]:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", candidate))
                bound_port = s.getsockname()[1]
                sock = s
                break
            except OSError:
                s.close()
        if sock is None:
            raise RuntimeError("本机没有可用的代理端口")
        self.port = bound_port
        sock.listen(64)
        sock.settimeout(1.0)
        self._sock = sock
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        if enable_system_proxy:
            ok, msg = set_system_proxy(True, "127.0.0.1", bound_port)
            self._system_proxy_set = ok
            self.last_message = msg
        return self.status()

    def stop(self) -> dict:
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._system_proxy_set or is_system_proxy_active("127.0.0.1", self.port):
            _, msg = set_system_proxy(False)
            self._system_proxy_set = False
            self.last_message = msg
        return self.status()

    def _accept_loop(self) -> None:
        while self._running and self._sock:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _host_cert(self, host: str) -> tuple[Path, Path]:
        with self._cert_lock:
            if host in self._host_certs:
                return self._host_certs[host]
            ca_cert, ca_key = ensure_ca_cert()
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", host)
            key_path = HOSTS_DIR / f"{safe}.key"
            csr_path = HOSTS_DIR / f"{safe}.csr"
            crt_path = HOSTS_DIR / f"{safe}.crt"
            ext_path = HOSTS_DIR / f"{safe}.ext"
            if not (key_path.exists() and crt_path.exists()):
                openssl = _find_openssl()
                if not openssl:
                    raise RuntimeError("未找到 openssl")
                ext_path.write_text(f"subjectAltName=DNS:{host}\n", encoding="utf-8")
                subprocess.run(
                    [openssl, "req", "-newkey", "rsa:2048", "-nodes",
                     "-keyout", str(key_path), "-out", str(csr_path),
                     "-subj", f"/CN={host}"],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                subprocess.run(
                    [openssl, "x509", "-req", "-in", str(csr_path),
                     "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
                     "-out", str(crt_path), "-days", "825", "-extfile", str(ext_path)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            self._host_certs[host] = (crt_path, key_path)
            return crt_path, key_path

    def _handle_client(self, client: socket.socket) -> None:
        try:
            client.settimeout(20)
            header = self._read_http_head(client)
            if not header:
                return
            first_line = header.split(b"\r\n", 1)[0].decode("latin1", "replace")
            parts = first_line.split(" ")
            if len(parts) < 3:
                return
            method, target, _ = parts[0], parts[1], parts[2]
            if method.upper() == "CONNECT":
                host, _, port_s = target.partition(":")
                port = int(port_s or 443)
                if host.lower() in MITM_HOSTS:
                    self._handle_mitm(client, host, port)
                else:
                    self._handle_tunnel(client, host, port)
            else:
                self._handle_plain_http(client, method, target, header)
        except Exception:
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _read_http_head(sock: socket.socket) -> bytes:
        buf = bytearray()
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> None:
        sockets = [a, b]
        while True:
            r, _, _ = select.select(sockets, [], [], 30)
            if not r:
                break
            for s in r:
                other = b if s is a else a
                data = s.recv(16384)
                if not data:
                    return
                other.sendall(data)

    def _handle_tunnel(self, client: socket.socket, host: str, port: int) -> None:
        upstream = socket.create_connection((host, port), timeout=15)
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._relay(client, upstream)
        finally:
            upstream.close()

    def _handle_plain_http(self, client: socket.socket, method: str, target: str, raw: bytes) -> None:
        parsed = urlsplit(target)
        host = parsed.hostname
        if not host:
            return
        port = parsed.port or 80
        upstream = socket.create_connection((host, port), timeout=15)
        try:
            upstream.sendall(raw)
            self._relay(client, upstream)
        finally:
            upstream.close()

    def _handle_mitm(self, client: socket.socket, host: str, port: int) -> None:
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        crt, key = self._host_cert(host)
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(certfile=str(crt), keyfile=str(key))
        tls_client = server_ctx.wrap_socket(client, server_side=True)
        tls_client.settimeout(20)
        try:
            # 支持同一 TLS 连接上的多次 HTTP/1.1 Keep-Alive 请求
            for _ in range(32):
                keep = self._mitm_one_request(tls_client, host, port)
                if not keep:
                    break
        finally:
            try:
                tls_client.close()
            except OSError:
                pass

    def _mitm_one_request(self, tls_client: ssl.SSLSocket, host: str, port: int) -> bool:
        req_head, req_rest = self._read_headers_and_rest(tls_client)
        if not req_head:
            return False
        self.mitm_hits += 1
        req_lines = req_head.decode("latin1", "replace").split("\r\n")
        req_parts = req_lines[0].split(" ")
        req_path = req_parts[1] if len(req_parts) >= 2 else "/"

        content_len = 0
        filtered_lines = [req_lines[0]]
        for line in req_lines[1:]:
            lower = line.lower()
            if lower.startswith("content-length:"):
                try:
                    content_len = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            if lower.startswith(("if-none-match:", "if-modified-since:")):
                continue
            if lower.startswith("accept-encoding:"):
                filtered_lines.append("Accept-Encoding: gzip, identity")
                continue
            if lower.startswith("connection:"):
                filtered_lines.append("Connection: close")
                continue
            filtered_lines.append(line)

        body = bytearray(req_rest)
        while len(body) < content_len:
            chunk = tls_client.recv(min(16384, content_len - len(body)))
            if not chunk:
                break
            body.extend(chunk)

        # 拦截同源 HTTPS 回传端点 /__weishi_capture__（零 Mixed Content 问题）
        if req_path.startswith("/__weishi_capture__"):
            try:
                payload = json.loads(bytes(body).decode("utf-8", "replace"))
                items = payload.get("items") or []
                if items:
                    self.on_capture(items)
            except ValueError:
                pass
            resp_json = b'{"ok":true}'
            tls_client.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(resp_json)}\r\nConnection: keep-alive\r\n\r\n".encode("latin1")
                + resp_json
            )
            return True

        client_ctx = ssl.create_default_context()
        raw_up = socket.create_connection((host, port), timeout=15)
        tls_up = client_ctx.wrap_socket(raw_up, server_hostname=host)
        try:
            tls_up.sendall(("\r\n".join(filtered_lines) + "\r\n\r\n").encode("latin1") + bytes(body))
            resp_head, resp_rest = self._read_headers_and_rest(tls_up)
            if not resp_head:
                return False
            resp_lines = resp_head.decode("latin1", "replace").split("\r\n")
            headers_map: dict[str, str] = {}
            for line in resp_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers_map[k.strip().lower()] = v.strip()

            ctype = headers_map.get("content-type", "").lower()
            is_html = "text/html" in ctype
            is_json = "application/json" in ctype or "text/plain" in ctype or "cgi-bin" in req_path
            self.recent_requests.append({
                "path": req_path[:120],
                "status": resp_lines[0][:32] if resp_lines else "",
                "ctype": ctype[:48],
            })
            if len(self.recent_requests) > 30:
                self.recent_requests = self.recent_requests[-30:]

            if not (is_html or is_json):
                # 透传非文本内容，强制 Connection: close 保证边界清晰
                out_hdr = [resp_lines[0]]
                for line in resp_lines[1:]:
                    if not line.lower().startswith("connection:"):
                        out_hdr.append(line)
                out_hdr.append("Connection: close")
                tls_client.sendall(("\r\n".join(out_hdr) + "\r\n\r\n").encode("latin1") + resp_rest)
                while True:
                    chunk = tls_up.recv(16384)
                    if not chunk:
                        break
                    tls_client.sendall(chunk)
                return False

            raw_body = self._read_full_response_body(tls_up, resp_rest, headers_map)
            encoding = headers_map.get("content-encoding", "").lower()
            decoded_body = raw_body
            if "gzip" in encoding:
                try:
                    decoded_body = gzip.decompress(raw_body)
                except OSError:
                    pass
            elif "deflate" in encoding:
                try:
                    decoded_body = zlib.decompress(raw_body)
                except zlib.error:
                    pass

            if is_json:
                try:
                    parsed = json.loads(decoded_body.decode("utf-8", "replace"))
                    items = _extract_from_json_payload(parsed)
                    if items:
                        self.on_capture(items)
                except ValueError:
                    pass
                out_body = decoded_body
            else:
                text = decoded_body.decode("utf-8", "replace")
                hook = _HOOK_TEMPLATE.replace("__AUTO_SCROLL__", "true" if self.auto_scroll else "false")
                if "</head>" in text:
                    text = text.replace("</head>", hook + "</head>", 1)
                elif "<body" in text:
                    text = hook + text
                out_body = text.encode("utf-8")

            new_lines = [resp_lines[0]]
            for line in resp_lines[1:]:
                lower = line.lower()
                if lower.startswith((
                    "content-length:", "content-encoding:", "transfer-encoding:",
                    "content-security-policy:", "connection:",
                )):
                    continue
                new_lines.append(line)
            new_lines.append(f"Content-Length: {len(out_body)}")
            if is_html:
                new_lines.append("Cache-Control: no-store")
            new_lines.append("Connection: keep-alive")
            tls_client.sendall(("\r\n".join(new_lines) + "\r\n\r\n").encode("latin1") + out_body)
            return True
        finally:
            try:
                tls_up.close()
            except OSError:
                pass

    @staticmethod
    def _read_headers_and_rest(sock: ssl.SSLSocket) -> tuple[bytes, bytes]:
        buf = bytearray()
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
        idx = buf.find(b"\r\n\r\n")
        if idx == -1:
            return bytes(buf), b""
        return bytes(buf[:idx]), bytes(buf[idx + 4:])

    @staticmethod
    def _read_full_response_body(sock: ssl.SSLSocket, initial: bytes, headers: dict[str, str]) -> bytes:
        if "chunked" in headers.get("transfer-encoding", "").lower():
            buf = bytearray(initial)
            while True:
                chunk = sock.recv(16384)
                if not chunk:
                    break
                buf.extend(chunk)
            return _decode_chunked(bytes(buf))
        cl = headers.get("content-length")
        buf = bytearray(initial)
        if cl and cl.isdigit():
            target = int(cl)
            while len(buf) < target:
                chunk = sock.recv(min(16384, target - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            return bytes(buf)
        while len(buf) < 8 * 1024 * 1024:
            chunk = sock.recv(16384)
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)


def _decode_chunked(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    n = len(data)
    while pos < n:
        end = data.find(b"\r\n", pos)
        if end == -1:
            break
        size_str = data[pos:end].split(b";", 1)[0].strip()
        try:
            size = int(size_str, 16)
        except ValueError:
            break
        if size == 0:
            break
        pos = end + 2
        out.extend(data[pos:pos + size])
        pos += size + 2
    return bytes(out)
