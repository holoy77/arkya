import functools
import json
import os
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlparse

import requests

print = functools.partial(print, flush=True)

API_BASE = "https://api.arkya.gg"
LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 10808
LOCAL_PROXY_URL = f"http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"


def send_tg_message(text: str):
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text[:4096]},
            timeout=20,
        )
    except Exception as e:
        print(f"[TG] 发送通知失败: {e}")


def build_singbox_config(hy2_url: str, config_path: str = "singbox.json") -> dict:
    parsed = urlparse(hy2_url.strip())
    if parsed.scheme not in ("hysteria2", "hy2"):
        raise ValueError(f"仅支持 hysteria2:// 或 hy2:// 协议，当前为: {parsed.scheme}")

    password = unquote(parsed.username or "")
    server = parsed.hostname
    server_port = parsed.port or 443
    qs = parse_qs(parsed.query)

    def get_param(key: str, default: str = "") -> str:
        return qs.get(key, [default])[0]

    sni = get_param("sni") or get_param("peer") or server
    insecure = get_param("insecure", "0").lower() in ("1", "true", "yes")
    alpn_raw = get_param("alpn", "")
    obfs_type = get_param("obfs", "")
    obfs_password = get_param("obfs-password", "")
    mport = get_param("mport", "")

    outbound = {
        "type": "hysteria2",
        "tag": "hy2-out",
        "server": server,
        "server_port": int(server_port),
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
        },
    }

    if alpn_raw:
        outbound["tls"]["alpn"] = [x.strip() for x in alpn_raw.split(",") if x.strip()]
    if obfs_type:
        outbound["obfs"] = {"type": obfs_type, "password": obfs_password}
    if mport:
        ports = [p.strip().replace("-", ":") for p in mport.split(",") if p.strip()]
        if ports:
            outbound["server_ports"] = ports

    config = {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": LOCAL_PROXY_HOST,
                "listen_port": LOCAL_PROXY_PORT,
            }
        ],
        "outbounds": [
            outbound,
            {"type": "direct", "tag": "direct"},
        ],
        "route": {"final": "hy2-out"},
    }

    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    return config


def start_singbox(hy2_url: str) -> subprocess.Popen | None:
    if not hy2_url:
        print("[sing-box] 未设置 HY2_URL，使用直连网络运行")
        return None

    config_path = "singbox.json"
    build_singbox_config(hy2_url, config_path)

    check = subprocess.run(["sing-box", "check", "-c", config_path], capture_output=True, text=True)
    if check.returncode != 0:
        raise RuntimeError(f"sing-box 配置校验失败:\n{check.stderr or check.stdout}")

    proc = subprocess.Popen(
        ["sing-box", "run", "-c", config_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    time.sleep(3)

    if proc.poll() is not None:
        out = proc.stdout.read() if proc.stdout else ""
        raise RuntimeError(f"sing-box 启动失败:\n{out}")

    try:
        r = requests.get(
            "https://api.ipify.org?format=json",
            proxies={"http": LOCAL_PROXY_URL, "https": LOCAL_PROXY_URL},
            timeout=15,
        )
        print(f"[sing-box] HY2 代理启动成功，出口 IP: {r.json().get('ip')}")
    except Exception as e:
        print(f"[sing-box] 警告: 代理连通性测试异常 ({e})")

    return proc


def stop_singbox(proc: subprocess.Popen | None):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if os.path.exists("singbox.json"):
        try:
            os.remove("singbox.json")
        except OSError:
            pass


def extract_services(data) -> list[dict]:
    """兼容不同 JSON 嵌套结构提取服务列表"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("resources", "services", "data", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def extract_expiry(service: dict) -> str:
    """尝试提取到期时间字段"""
    for key in ("expiresAt", "expires_at", "extendBefore", "extend_before", "renewalDate", "expirationDate"):
        if service.get(key):
            return str(service[key])
    return ""


def get_service_list(session: requests.Session) -> list[dict]:
    url = f"{API_BASE}/api/resources"
    r = session.get(url, timeout=20)
    print(f"[API] GET {url} -> HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"获取服务列表失败 (HTTP {r.status_code}): {r.text[:500]}")

    payload = r.json()
    services = extract_services(payload)
    print(f"[API] 共获取到 {len(services)} 个服务")
    for s in services:
        print(
            f"  - id={s.get('id')} | name={s.get('name')} | "
            f"rangeCode={s.get('rangeCode')} | expiry={extract_expiry(s) or '未知'}"
        )
    return services


def main():
    api_token = os.getenv("ARKYA_API_TOKEN", "").strip()
    target_service_id = os.getenv("ARKYA_SERVICE_ID", "").strip()
    custom_extend_path = os.getenv("ARKYA_EXTEND_PATH", "").strip()
    hy2_url = os.getenv("HY2_URL", "").strip()

    if not api_token:
        raise SystemExit("错误: 未设置 ARKYA_API_TOKEN 环境变量")

    singbox_proc = None
    try:
        singbox_proc = start_singbox(hy2_url)
        session = requests.Session()
        session.headers.update(
            {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "ark-cli/0.6.0",
            }
        )
        if singbox_proc:
            session.proxies.update({"http": LOCAL_PROXY_URL, "https": LOCAL_PROXY_URL})

        # 1. 拉取服务列表并定位目标服务器
        services = get_service_list(session)
        if not services:
            raise RuntimeError("账号下未找到任何服务")

        target = None
        if target_service_id:
            target = next((s for s in services if str(s.get("id")) == target_service_id), None)
            if not target:
                raise RuntimeError(f"未找到指定的 ARKYA_SERVICE_ID: {target_service_id}")
        else:
            # 优先匹配免费/Minecraft 服务，否则取第一个
            target = next(
                (
                    s
                    for s in services
                    if "gratuit" in str(s.get("name", "")).lower()
                    or "free" in str(s.get("name", "")).lower()
                    or "free" in str(s.get("rangeCode", "")).lower()
                ),
                services[0],
            )

        service_id = str(target.get("id"))
        service_name = target.get("name") or service_id
        before_expiry = extract_expiry(target)
        print(f"[Renew] 目标服务: {service_name} (ID: {service_id}), 续期前到期: {before_expiry or '未知'}")

        # 2. 构造续期接口候选路径（如已通过 F12 抓包设置 ARKYA_EXTEND_PATH 则优先使用）
        if custom_extend_path:
            path = custom_extend_path.replace("{id}", service_id)
            candidate_urls = [path if path.startswith("http") else f"{API_BASE}{path}"]
        else:
            candidate_urls = [
                f"{API_BASE}/api/resources/{service_id}/extend",
                f"{API_BASE}/api/resources/{service_id}/renew",
                f"{API_BASE}/api/services/{service_id}/extend",
                f"{API_BASE}/api/services/{service_id}/renew",
            ]

        renew_ok = False
        last_status = None
        last_body = ""

        for url in candidate_urls:
            print(f"[API] 尝试续期接口: POST {url}")
            resp = session.post(url, json={}, timeout=20)
            last_status = resp.status_code
            last_body = resp.text[:500]
            print(f"[API] 响应 HTTP {resp.status_code}: {last_body}")

            if resp.status_code in (200, 201, 204):
                renew_ok = True
                break
            # 如果返回 400/409/429，说明接口路径是对的，但当前未到续期时间或已续期
            if resp.status_code in (400, 409, 429):
                msg = f"ℹ️ Arkya 续期接口已连通，当前状态 (HTTP {resp.status_code}): {last_body}"
                print(msg)
                send_tg_message(msg)
                return

        if not renew_ok:
            raise RuntimeError(
                f"未能通过默认 API 路径续期 (最后响应 HTTP {last_status}: {last_body})。"
                f"请用浏览器 F12 抓包点击一次 Extend by 7 days，将请求路径填入 Secret: ARKYA_EXTEND_PATH"
            )

        # 3. 再次查询服务列表，核实到期时间是否更新
        time.sleep(2)
        updated_services = get_service_list(session)
        updated = next((s for s in updated_services if str(s.get("id")) == service_id), None)
        after_expiry = extract_expiry(updated) if updated else ""

        msg = (
            f"✅ Arkya API 续期请求成功！\n"
            f"服务: {service_name} ({service_id})\n"
            f"续期前: {before_expiry or '未知'}\n"
            f"续期后: {after_expiry or '已提交（详见接口返回）'}"
        )
        print(msg)
        send_tg_message(msg)

    except Exception as e:
        err_msg = f"❌ Arkya API 续期失败: {e}"
        print(err_msg)
        send_tg_message(err_msg)
        raise
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    main()
