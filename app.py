import functools
import json
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlparse

import requests
from seleniumbase import SB

# 确保 GitHub Actions 实时输出日志
print = functools.partial(print, flush=True)

LOGIN_URL = "https://app.arkya.gg/connexion"
LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 10808
LOCAL_PROXY_URL = f"http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"


def send_tg_message(text: str, image_path: str | None = None):
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    try:
        if image_path and os.path.exists(image_path):
            url = f"https://api.telegram.org/bot{token}/sendPhoto"
            with open(image_path, "rb") as f:
                requests.post(
                    url,
                    data={"chat_id": chat_id, "caption": text[:1024]},
                    files={"photo": f},
                    timeout=20,
                )
        else:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            requests.post(
                url,
                data={"chat_id": chat_id, "text": text[:4096]},
                timeout=20,
            )
    except Exception as e:
        print(f"[TG] 发送通知失败: {e}")


def save_shot(sb, path: str) -> str | None:
    """兼容 CDP Mode 与普通模式的截图函数"""
    if sb is None:
        return None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            sb.cdp.save_screenshot(path)
        except Exception:
            sb.save_screenshot(path)
        if os.path.exists(path):
            print(f"[Screenshot] 已保存截图: {path}")
            return path
    except Exception as se:
        print(f"[Screenshot] 保存截图出错: {se}")
    return None


def cdp_eval(sb, js_expr: str):
    """在 CDP Mode 下执行 JS 表达式"""
    return sb.cdp.evaluate(js_expr)


def build_singbox_config(hy2_url: str, config_path: str = "singbox.json") -> dict:
    """将 hysteria2:// 链接解析为 sing-box 客户端 JSON 配置"""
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
        outbound["obfs"] = {
            "type": obfs_type,
            "password": obfs_password,
        }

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
        "route": {
            "final": "hy2-out",
        },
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

    check = subprocess.run(
        ["sing-box", "check", "-c", config_path],
        capture_output=True,
        text=True,
    )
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
        print(f"[sing-box] 警告: 代理连通性测试异常 ({e})，将继续尝试打开页面")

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


def is_login_page_ready(sb) -> bool:
    """不注入复杂脚本，仅读取页面源码判断是否已通过整页盾进入登录页"""
    try:
        html = (sb.cdp.get_page_source() or "").lower()
        return "continue with discord" in html
    except Exception:
        return False


def wait_and_pass_cloudflare(sb, max_attempts: int = 5) -> bool:
    """在 CDP Mode 下耐心等待并调用 solve_captcha 过 Cloudflare"""
    print("[CF] 等待初始页面与验证框渲染 (8s)...")
    sb.sleep(8)

    if is_login_page_ready(sb):
        print("[CF] 无需手动过盾，已直接进入登录页！")
        return True

    for attempt in range(1, max_attempts + 1):
        print(f"[CF] 第 {attempt}/{max_attempts} 次尝试通过 Cloudflare 验证...")
        try:
            sb.solve_captcha()
        except Exception as e:
            print(f"[CF] solve_captcha 异常，尝试 uc_gui_click_captcha: {e}")
            try:
                sb.uc_gui_click_captcha()
            except Exception as e2:
                print(f"[CF] uc_gui_click_captcha 也异常: {e2}")

        # 给 Cloudflare 足够时间完成校验，避免频繁点击触发 Stuck looping
        sb.sleep(10)

        if is_login_page_ready(sb):
            print("[CF] Cloudflare 验证通过，已进入 Arkya 登录页！")
            return True

        save_shot(sb, f"screenshots/cf_attempt_{attempt}.png")

        # 第 3 次仍未通过时，重新加载一次页面重置挑战令牌
        if attempt == 3:
            print("[CF] 验证仍未通过，重新打开登录页刷新挑战...")
            try:
                sb.cdp.open(LOGIN_URL)
            except Exception:
                pass
            sb.sleep(8)
            if is_login_page_ready(sb):
                print("[CF] 刷新后直接进入登录页！")
                return True

    return is_login_page_ready(sb)


def inject_discord_token(sb, token: str):
    """在 Discord 登录页注入 Token 并刷新"""
    token_json = json.dumps(token)
    js_code = f"""
    (() => {{
        const t = {token_json};
        setInterval(() => {{
            try {{
                const iframe = document.createElement('iframe');
                document.body.appendChild(iframe);
                iframe.contentWindow.localStorage.token = `"${{t}}"`;
            }} catch (e) {{}}
        }}, 50);
        setTimeout(() => {{
            location.reload();
        }}, 1200);
        return true;
    }})()
    """
    cdp_eval(sb, js_code)
    sb.sleep(6)


def extract_extend_before(page_text: str) -> str:
    """提取 Free plan 区域中的 Extend before ... 时间文本"""
    match = re.search(r"Extend before\s+([^\n\r]+?)(?:\.|Extend by|$)", page_text, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return ""


def wait_for_discord_and_authorize(sb, discord_token: str, timeout: int = 80) -> bool:
    """处理点击 Continue with Discord 后的跳转、Token 注入与授权"""
    start = time.time()
    token_injected = False
    authorized_clicked = False

    while time.time() - start < timeout:
        url = (sb.cdp.get_current_url() or "").lower()
        print(f"[OAuth] 当前 URL: {url}")

        if "app.arkya.gg" in url and "/connexion" not in url:
            print("[OAuth] 已成功跳转回 Arkya 控制台！")
            return True

        if "discord.com" in url:
            if "/login" in url and not token_injected:
                print("[OAuth] 检测到 Discord 登录页，正在注入 Token...")
                inject_discord_token(sb, discord_token)
                token_injected = True
                sb.sleep(5)
                continue

            if "oauth2/authorize" in url and not authorized_clicked:
                sb.sleep(3)
                clicked = cdp_eval(
                    sb,
                    """
                    (() => {
                        const buttons = Array.from(document.querySelectorAll('button'));
                        const target = buttons.find(b => {
                            const txt = (b.innerText || b.textContent || '').trim().toLowerCase();
                            return txt === 'authorize' || txt === '授权' || txt.includes('authorize');
                        });
                        if (target) {
                            target.scrollIntoView({block: 'center'});
                            target.click();
                            return target.innerText.trim();
                        }
                        return null;
                    })()
                    """,
                )
                if clicked:
                    print(f"[OAuth] 已点击授权按钮: {clicked}")
                    authorized_clicked = True
                    sb.sleep(6)
                    continue

        sb.sleep(2)

    final_url = (sb.cdp.get_current_url() or "").lower()
    return "app.arkya.gg" in final_url and "/connexion" not in final_url


def click_server_card(sb) -> bool:
    """点击画布中间的服务器小方框，备选点击左侧 Services 列表中的服务器"""
    clicked = cdp_eval(
        sb,
        """
        (() => {
            const allEls = Array.from(document.querySelectorAll('div, button, a, section'));
            let card = allEls.find(el => {
                const t = (el.innerText || '').trim();
                return t.includes('Game server') && /\\d+\\.\\d+\\.\\d+\\.\\d+:\\d+/.test(t)
                    && el.offsetWidth > 100 && el.offsetWidth < 450 && el.offsetHeight < 300;
            });
            if (card) {
                card.scrollIntoView({block: 'center', inline: 'center'});
                card.click();
                return 'canvas-card';
            }
            card = allEls.find(el => {
                const t = (el.innerText || '').trim();
                return (t.includes('Minecraft') || t.includes('Online for'))
                    && el.offsetWidth > 80 && el.offsetWidth < 360 && el.offsetHeight > 30 && el.offsetHeight < 120;
            });
            if (card) {
                card.scrollIntoView({block: 'center'});
                card.click();
                return 'sidebar-item';
            }
            return null;
        })()
        """,
    )
    if clicked:
        print(f"[Panel] 已点击服务器入口 ({clicked})")
        sb.sleep(4)
        return True
    return False


def main():
    discord_token = os.getenv("DISCORD_TOKEN", "").strip()
    hy2_url = os.getenv("HY2_URL", "").strip()
    target_project_url = os.getenv("ARKYA_PROJECT_URL", "").strip()

    if not discord_token:
        raise SystemExit("错误: 未设置 DISCORD_TOKEN 环境变量")

    os.makedirs("screenshots", exist_ok=True)
    singbox_proc = None
    failure_shot = None

    try:
        singbox_proc = start_singbox(hy2_url)
        proxy_arg = f"{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}" if singbox_proc else None

        print("[SB] 启动 SeleniumBase UC + CDP 模式 (xvfb 1920x1080)...")
        with SB(
            uc=True,
            xvfb=True,
            xvfb_metrics="1920,1080",
            incognito=True,
            locale="en",
            proxy=proxy_arg,
        ) as sb:
            try:
                print(f"[Arkya] 使用 CDP Mode 打开登录页: {LOGIN_URL}")
                sb.activate_cdp_mode(LOGIN_URL)
                try:
                    sb.cdp.maximize()
                except Exception:
                    pass

                # 1. 通过 Cloudflare 整页验证
                passed = wait_and_pass_cloudflare(sb, max_attempts=5)
                save_shot(sb, "screenshots/01_login.png")
                if not passed:
                    raise RuntimeError(
                        "Cloudflare 验证仍陷入循环，未能进入 Arkya 登录页（建议更换更干净的 HY2 节点 IP，或改用 Cookie 登录）"
                    )

                # 2. 点击 Continue with Discord
                print("[Arkya] 点击 Continue with Discord...")
                discord_clicked = cdp_eval(
                    sb,
                    """
                    (() => {
                        const els = Array.from(document.querySelectorAll('button, a'));
                        const btn = els.find(e => (e.innerText || '').toLowerCase().includes('continue with discord'));
                        if (btn) {
                            btn.scrollIntoView({block: 'center'});
                            btn.click();
                            return true;
                        }
                        return false;
                    })()
                    """,
                )
                if not discord_clicked:
                    sb.cdp.click('button:contains("Continue with Discord")')

                sb.sleep(5)

                # 3. 注入 Discord Token 并完成 OAuth 授权
                ok = wait_for_discord_and_authorize(sb, discord_token, timeout=80)
                save_shot(sb, "screenshots/02_after_login.png")
                if not ok:
                    raise RuntimeError(f"Discord 登录/授权未完成，当前 URL: {sb.cdp.get_current_url()}")

                if target_project_url and target_project_url not in (sb.cdp.get_current_url() or ""):
                    print(f"[Arkya] 跳转到项目页: {target_project_url}")
                    sb.cdp.open(target_project_url)
                    sb.sleep(5)

                sb.sleep(4)
                save_shot(sb, "screenshots/03_dashboard.png")

                # 4. 点击中间的服务器方框
                if not click_server_card(sb):
                    raise RuntimeError("未能找到或点击中间的服务器方框")

                sb.sleep(3)
                save_shot(sb, "screenshots/04_server_panel.png")

                body_before = cdp_eval(sb, "(document.body && document.body.innerText) || ''") or ""
                before_time = extract_extend_before(body_before)
                print(f"[Renew] 续期前剩余时间文本: {before_time or '未检测到'}")

                # 5. 点击 Extend by 7 days
                clicked_extend = cdp_eval(
                    sb,
                    """
                    (() => {
                        const btns = Array.from(document.querySelectorAll('button, a'));
                        const target = btns.find(b => (b.innerText || '').toLowerCase().includes('extend by 7 days'));
                        if (target) {
                            target.scrollIntoView({block: 'center'});
                            if (target.disabled) return 'DISABLED';
                            target.click();
                            return 'CLICKED';
                        }
                        return 'NOT_FOUND';
                    })()
                    """,
                )
                print(f"[Renew] Extend by 7 days 按钮状态: {clicked_extend}")

                if clicked_extend == "NOT_FOUND":
                    msg = f"⚠️ Arkya 未找到 Extend by 7 days 按钮\n当前到期提示: {before_time or '未知'}"
                    print(msg)
                    send_tg_message(msg, "screenshots/04_server_panel.png")
                    raise RuntimeError(msg)

                if clicked_extend == "DISABLED":
                    msg = f"ℹ️ Arkya 续期按钮当前不可点击（可能尚未进入可续期窗口）\n当前到期提示: {before_time or '未知'}"
                    print(msg)
                    send_tg_message(msg, "screenshots/04_server_panel.png")
                    return

                # 6. 验证剩余时间
                sb.sleep(5)
                save_shot(sb, "screenshots/05_after_extend.png")
                body_after = cdp_eval(sb, "(document.body && document.body.innerText) || ''") or ""
                after_time = extract_extend_before(body_after)
                print(f"[Renew] 续期后剩余时间文本: {after_time or '未检测到'}")

                if after_time and after_time != before_time:
                    msg = f"✅ Arkya 续期成功！\n续期前: {before_time or '未知'}\n续期后: {after_time}"
                    print(msg)
                    send_tg_message(msg, "screenshots/05_after_extend.png")
                else:
                    print("[Renew] 页面文案未立即变化，刷新页面进行二次确认...")
                    cdp_eval(sb, "location.reload()")
                    sb.sleep(6)
                    click_server_card(sb)
                    sb.sleep(3)
                    save_shot(sb, "screenshots/06_verify_after_refresh.png")
                    body_verify = cdp_eval(sb, "(document.body && document.body.innerText) || ''") or ""
                    verify_time = extract_extend_before(body_verify)
                    print(f"[Renew] 刷新后到期时间文本: {verify_time or '未检测到'}")

                    if verify_time and verify_time != before_time:
                        msg = f"✅ Arkya 续期成功（刷新确认）！\n续期前: {before_time or '未知'}\n续期后: {verify_time}"
                        print(msg)
                        send_tg_message(msg, "screenshots/06_verify_after_refresh.png")
                    else:
                        msg = (
                            f"⚠️ 已点击 Extend by 7 days，但到期时间未检测到变化，请检查截图。\n"
                            f"点击前: {before_time or '未知'}\n刷新后: {verify_time or '未知'}"
                        )
                        print(msg)
                        send_tg_message(msg, "screenshots/06_verify_after_refresh.png")
            except Exception:
                failure_shot = save_shot(sb, "screenshots/error_failure.png")
                raise

    except Exception as e:
        err_msg = f"❌ Arkya 续期脚本执行失败: {e}"
        print(err_msg)
        send_tg_message(err_msg, failure_shot)
        raise
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    main()
