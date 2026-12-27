import base64
import ctypes
import json
import os
import platform
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import streamlit as st

# ===== 变量区（Streamlit Secrets / 环境变量填）=====
# UUID        哪吒和节点共用；不填不起节点（sbx）
# DOMAIN      隧道域名，源站 http://localhost:9527
# SB_PORT     节点本地端口，隧道源站端口要对上（默认 9527）
# NZ_SERVER   哪吒面板地址:端口；与 NZ_SECRET 都填才起探针（v1）
# NZ_SECRET   哪吒 client_secret
# ARGO_TOKEN  CF 隧道 token；不填不起隧道（bot）
# TG_BOT      TG bot token，不填不推送
# TG_CHAT     TG chat_id
# NODE_SUFFIX 节点名后缀，前面国家/城市/ISP 自动拼（默认 Streamlit）
# SO_BASE     .so 下载基址（默认 oyz8/nz so-files-latest）
# 旧变量名 NZ_UUID / NZ_CLIENT_SECRET / CLIENT_SECRET / SERVER 仍兼容。
# ===========================

SO_BASE_DEFAULT = "https://github.com/oyz8/nz/releases/download/so-files-latest"


def load_config():
    try:
        for key, val in st.secrets.items():
            os.environ.setdefault(str(key), str(val))
    except Exception:
        pass

    def pick(*names, default=""):
        for name in names:
            val = os.environ.get(name, "").strip()
            if val:
                return val
        return default

    return {
        "UUID": pick("UUID", "NZ_UUID"),
        "DOMAIN": pick("DOMAIN"),
        "SB_PORT": int(pick("SB_PORT", default="9527")),
        "NZ_SERVER": pick("NZ_SERVER", "SERVER"),
        "NZ_SECRET": pick("NZ_SECRET", "NZ_CLIENT_SECRET", "CLIENT_SECRET"),
        "ARGO_TOKEN": pick("ARGO_TOKEN"),
        "TG_BOT": pick("TG_BOT"),
        "TG_CHAT": pick("TG_CHAT"),
        "NODE_SUFFIX": pick("NODE_SUFFIX", default="Streamlit"),
        "SO_BASE": pick("SO_BASE", default=SO_BASE_DEFAULT).rstrip("/"),
    }


def get_arch():
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    raise RuntimeError(f"不支持的架构: {machine}")


def download(url, path):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=180) as resp, open(path, "wb") as f:
                shutil.copyfileobj(resp, f)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"[WARN] download fail try {attempt + 1}: {e}", flush=True)
            time.sleep(5)
    raise IOError(f"download failed: {last}")


def write_configs(cfg, workdir):
    ws_path = "/" + cfg["UUID"].split("-")[0] if cfg["UUID"] else "/"
    sb_json = os.path.join(workdir, "sb.json")
    with open(sb_json, "w", encoding="utf-8") as f:
        json.dump({
            "log": {"disabled": True},
            "inbounds": [{
                "tag": "vless-in", "type": "vless",
                "listen": "127.0.0.1", "listen_port": cfg["SB_PORT"],
                "users": [{"uuid": cfg["UUID"]}],
                "transport": {
                    "type": "ws", "path": ws_path,
                    "max_early_data": 2560,
                    "early_data_header_name": "Sec-WebSocket-Protocol",
                },
            }],
            "outbounds": [{"type": "direct", "tag": "direct"}],
        }, f)
    os.chmod(sb_json, 0o600)

    nz_yml = os.path.join(workdir, "config.yml")
    with open(nz_yml, "w", encoding="utf-8") as f:
        f.write(
            f"client_secret: {cfg['NZ_SECRET']}\n"
            "disable_auto_update: true\n"
            "disable_command_execute: false\n"
            "disable_force_update: true\n"
            f"server: {cfg['NZ_SERVER']}\n"
            "tls: true\n"
            f"uuid: {cfg['UUID']}\n"
        )
    os.chmod(nz_yml, 0o600)
    return sb_json, nz_yml, ws_path


def run_component(name, asset, symbol, payload, cfg, workdir):
    """下载 .so -> ctypes 加载后立刻删文件 -> 阻塞调用；返回/异常后退避重启。"""
    delay = 5
    while True:
        try:
            path = os.path.join(workdir, asset)
            download(f"{cfg['SO_BASE']}/{asset}", path)
            lib = ctypes.CDLL(path)
            os.unlink(path)
            fn = getattr(lib, symbol)
            fn.argtypes = [ctypes.c_char_p]
            fn.restype = ctypes.c_int
            print(f"[INFO] {name} started", flush=True)
            rc = fn(json.dumps(payload).encode())
            if name == "bot" and rc in (0, -2):
                # StartCloudflared 连通后即返回 0，隧道在后台常驻（不阻塞）；
                # -2 = 已在运行。两种都算成功，本线程停驻，不再重启。
                print("[INFO] bot connected, tunnel running in background", flush=True)
                while True:
                    time.sleep(3600)
            print(f"[WARN] {name} exited rc={rc}, restart in {delay}s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] {name} error: {e}, restart in {delay}s", flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 60)


def node_name(cfg):
    name = cfg["NODE_SUFFIX"]
    try:
        url = "http://ip-api.com/json/?lang=zh-CN&fields=country,countryCode,city,isp"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            geo = json.loads(resp.read().decode())
        if geo.get("countryCode"):
            flag = "".join(chr(127397 + ord(c)) for c in geo["countryCode"])
            isp = geo.get("isp", "").replace(" ", "_")
            name = f"{flag} {geo.get('country', '')} {geo.get('city', '')}_{isp} | {cfg['NODE_SUFFIX']}"
    except Exception:
        pass
    return name


def tg_push(cfg, ws_path):
    if not (cfg["TG_BOT"] and cfg["TG_CHAT"] and cfg["DOMAIN"] and cfg["UUID"]):
        return
    name = node_name(cfg)
    link = (
        f"vless://{cfg['UUID']}@{cfg['DOMAIN']}:443?encryption=none&security=tls"
        f"&sni={cfg['DOMAIN']}&type=ws&host={cfg['DOMAIN']}"
        f"&path={urllib.parse.quote(ws_path, safe='')}#{name}"
    )
    text = f"<b>{name} | 节点推送通知</b>\n<pre>{base64.b64encode(link.encode()).decode()}</pre>"
    data = urllib.parse.urlencode({
        "chat_id": cfg["TG_CHAT"], "text": text, "parse_mode": "HTML",
    }).encode()
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{cfg['TG_BOT']}/sendMessage", data=data)
        urllib.request.urlopen(req, timeout=20).read()
        print("[INFO] TG pushed", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] TG push fail: {e}", flush=True)


@st.cache_resource
def start_services():
    """整个进程只起一次（cache_resource 跨 session 共享），三件套各自线程常驻。"""
    cfg = load_config()
    arch = get_arch()
    workdir = tempfile.mkdtemp(prefix="run-")
    os.chmod(workdir, 0o700)
    sb_json, nz_yml, ws_path = write_configs(cfg, workdir)

    started = []
    if cfg["UUID"]:
        threading.Thread(
            target=run_component, daemon=True,
            args=("sbx", f"sbx-{arch}.so", "StartSingBox",
                  {"config": sb_json, "workingDir": workdir, "disableColor": True},
                  cfg, workdir),
        ).start()
        started.append("sbx")
    if cfg["NZ_SERVER"] and cfg["NZ_SECRET"]:
        threading.Thread(
            target=run_component, daemon=True,
            args=("v1", f"v1-{arch}.so", "StartNezhaAgent",
                  {"config": nz_yml}, cfg, workdir),
        ).start()
        started.append("v1")
    if cfg["ARGO_TOKEN"]:
        threading.Thread(
            target=run_component, daemon=True,
            args=("bot", f"bot-{arch}.so", "StartCloudflared",
                  {"args": ["tunnel", "--edge-ip-version", "auto", "--no-autoupdate",
                            "--protocol", "http2", "run", "--token", cfg["ARGO_TOKEN"]]},
                  cfg, workdir),
        ).start()
        started.append("bot")

    print(f"[INFO] components: {','.join(started) or 'none (check secrets)'}", flush=True)
    threading.Timer(8, tg_push, args=(cfg, ws_path)).start()
    return started


start_services()

st.set_page_config(page_title="Hello", layout="centered")
try:
    with open("index.html", "r", encoding="utf-8") as f:
        html_content = f.read()
    if hasattr(st, "iframe"):
        st.iframe(html_content, height=800)
    else:
        st.components.v1.html(html_content, height=800, scrolling=True)
except FileNotFoundError:
    st.write("Hello, World!")
