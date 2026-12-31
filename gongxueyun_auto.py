import os
import sys
import argparse
import json
import smtplib
import random
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.header import Header

import requests
import compat_adapter
from modules.load_config import load_config
from modules.send_sign_in_threading import send_sign_in_threading

def setup_proxy():
    proxy_url = os.environ.get("PROXY_URL", "").strip()
    proxy_api_url = os.environ.get("PROXY_API_URL", "").strip()
    selected_proxy = None

    if proxy_api_url:
        try:
            print(f"[PROXY] Fetching dynamic proxy from API: {proxy_api_url}")
            resp = requests.get(proxy_api_url, timeout=10)
            text = resp.text.strip()
            if text:
                if text.startswith("{"):
                    try:
                        data = json.loads(text)
                        ip = data.get("ip") or (data.get("data") and data["data"][0].get("ip"))
                        port = data.get("port") or (data.get("data") and data["data"][0].get("port"))
                        if ip and port:
                            selected_proxy = f"http://{ip}:{port}"
                    except Exception:
                        pass
                else:
                    selected_proxy = text if text.startswith("http") else f"http://{text}"
                if selected_proxy:
                    print(f"[PROXY] Obtained proxy from API: {selected_proxy}")
        except Exception as e:
            print(f"[PROXY] Failed to fetch proxy from API: {e}")

    if not selected_proxy and proxy_url:
        selected_proxy = proxy_url if (proxy_url.startswith("http") or proxy_url.startswith("socks")) else f"http://{proxy_url}"
        print(f"[PROXY] Using static PROXY_URL: {selected_proxy}")

    if selected_proxy:
        os.environ["HTTP_PROXY"] = selected_proxy
        os.environ["HTTPS_PROXY"] = selected_proxy
        os.environ["http_proxy"] = selected_proxy
        os.environ["https_proxy"] = selected_proxy
        print(f"[PROXY] Proxy configured successfully: {selected_proxy}")
    else:
        print("[PROXY] 直连模式（Direct Connection，直连工学云 9000 端口）")
        try:
            from modules.network_patch import apply_network_patch
            apply_network_patch()
        except Exception as e:
            print(f"[NET_PATCH_WARN] 物理网卡补丁载入提示: {e}")

def send_email(subject, content, recipient=None):
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip()
    recipient = (recipient or os.getenv("SMTP_TO", "").strip() or smtp_user).strip()
    smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com").strip()
    try:
        smtp_port = int(os.getenv("SMTP_PORT") or "465")
    except ValueError:
        smtp_port = 465
    if not smtp_password or not smtp_user or not recipient:
        print("[CLOCK_API_RAW] SMTP not fully configured. Email notification skipped.")
        return False
    try:
        msg = MIMEText(content, 'plain', 'utf-8')
        msg['From'] = Header(smtp_user, 'utf-8')
        msg['To'] = Header(recipient, 'utf-8')
        msg['Subject'] = Header(subject, 'utf-8')
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_server, smtp_port)
        else:
            server = smtplib.SMTP(smtp_server, smtp_port)
            server.starttls()
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_user, [recipient], msg.as_string())
        server.quit()
        print(f"[CLOCK_API_RAW] Email successfully sent to {recipient}")
        return True
    except Exception as e:
        print(f"[CLOCK_API_RAW] Email send error: {e}")
        return False

def submit_reports(users):
    """
    智能周报与月报自动管理：
    自动检查历史周报与月报，无缝延续已有序号，对漏交的周报进行智能补齐提交
    """
    if not users:
        return {"status": "skipped", "message": "No user found"}
    user = users[0]
    try:
        from modules.get_login_token import get_token
        userInfo = get_token(user)
        if userInfo and userInfo.get("token") and userInfo.get("userId"):
            from modules.report_manager import auto_manage_reports
            res = auto_manage_reports(user, userInfo["token"], userInfo["userId"])
            print(f"[CLOCK_API_RAW] Report submission result: {json.dumps(res, ensure_ascii=False)}")
            return res
        err_res = {"status": "error", "message": "登录未返回有效 token/userId，跳过周月报提交"}
        print(f"[CLOCK_API_RAW] Report submission result: {json.dumps(err_res, ensure_ascii=False)}")
        return err_res
    except Exception as e:
        print(f"[REPORT_SUBMIT_WARN] 自动提交报告流程异常: {e}")
        report_res = {"status": "error", "message": f"自动提交报告异常: {e}"}
        print(f"[CLOCK_API_RAW] Report submission result: {json.dumps(report_res, ensure_ascii=False)}")
        return report_res


def _parse_hhmm(value):
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def _pick_random_window_target(now, start_hm, end_hm, safety_seconds=180):
    """在 [start_hm, end_hm] 窗口内随机选一个时刻。

    返回 (窗口开始, 窗口结束, 随机目标时间)；若当前已超出窗口则返回 None。
    """
    sh, sm = _parse_hhmm(start_hm)
    eh, em = _parse_hhmm(end_hm)
    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = now.replace(hour=eh, minute=em, second=59, microsecond=0)
    if now > end:
        return None
    earliest = max(now, start)
    # 给登录、滑块验证和提交留出时间，别随机到窗口最后一秒才提交。
    latest = max(start, end - timedelta(seconds=safety_seconds))
    remaining = max(0, int((latest - earliest).total_seconds()))
    target = earliest + timedelta(seconds=random.randint(0, remaining))
    return start, end, target


def wait_for_scheduled_window():
    """定时触发时，在指定的北京时间窗口内随机等待。

    返回 True 表示可以继续打卡；False 表示已经错过窗口，本次直接跳过。
    """
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.hour < 12:
        # 上午主触发在 07:50，留 20 分钟给 GitHub Actions 排队
        if now.hour < 7:
            print(f"[WINDOW] 当前 {now:%H:%M:%S} 不在上午打卡窗口，跳过", flush=True)
            return False
        start_hm = os.environ.get("CHECKIN_MORNING_START", "08:10")
        end_hm = os.environ.get("CHECKIN_MORNING_END", "08:50")
    else:
        # 下午主触发在 17:45，留 15 分钟给 GitHub Actions 排队
        if now.hour < 17:
            print(f"[WINDOW] 当前 {now:%H:%M:%S} 不在下午打卡窗口，跳过", flush=True)
            return False
        start_hm = os.environ.get("CHECKIN_EVENING_START", "18:00")
        end_hm = os.environ.get("CHECKIN_EVENING_END", "18:20")

    try:
        safety_seconds = max(0, int(os.environ.get("CHECKIN_WINDOW_SAFETY_SECONDS", "180")))
    except ValueError:
        safety_seconds = 180
    picked = _pick_random_window_target(now, start_hm, end_hm, safety_seconds)
    if not picked:
        print(f"[WINDOW] 当前 {now:%H:%M:%S} 已超过 {start_hm}-{end_hm} 窗口，跳过本次", flush=True)
        return False
    window_start, window_end, target = picked
    delay_sec = max(0, int((target - now).total_seconds()))
    print(
        f"[WINDOW] 窗口 {window_start:%H:%M:%S}-{window_end:%H:%M:%S}（北京时间），"
        f"本次随机到 {target:%H:%M:%S}，等待 {delay_sec} 秒",
        flush=True,
    )
    if delay_sec > 0:
        time.sleep(delay_sec)
    return True


def main():
    parser = argparse.ArgumentParser(description="GongXueYun Pass Auto Clock & Report")
    parser.add_argument("--mode", type=str, default="auto", help="Execution mode: auto, clock, report")
    args = parser.parse_args()

    print(f"[CLOCK_API_RAW] Initializing GongXueYun Auto with mode={args.mode}")

    # 1. 节假日智能跳过（周六除外打卡）检测（报告模式不跳过）
    force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ["1", "true", "yes"]
    if args.mode != "report":
        try:
            from modules.holiday_filter import check_workday_status
            should_checkin, holiday_reason = check_workday_status()
            print(f"[HOLIDAY_CHECK] {holiday_reason}", flush=True)
            if not should_checkin and not force_checkin:
                print(f"[HOLIDAY_CHECK] 任务跳过: {holiday_reason}")
                # 推送一条休息日轻量提醒
                compat_adapter.notify_all("工学云休息日提醒", f"📅 {holiday_reason}\n今日不执行自动打卡，祝您休息愉快！")
                return
        except Exception as e:
            print(f"[HOLIDAY_CHECK_WARN] 节假日检测异常: {e}，默认继续执行打卡")

    # 2. 定时/API 触发：先按当前北京时间确认仍在窗口内，再随机等待。
    if os.environ.get("GITHUB_ACTIONS") and not force_checkin and args.mode != "report":
        if os.environ.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch"):
            if not wait_for_scheduled_window():
                return
        else:
            delay_sec = random.randint(15, 150)
            print(f"[JITTER] 手动触发，随机延迟 {delay_sec} 秒后开始打卡...", flush=True)
            time.sleep(delay_sec)

    setup_proxy()

    compat_adapter.ensure_user_env()
    users = load_config()
    if isinstance(users, dict):
        users = [users] if users else []
    print(f"[CLOCK_API_RAW] Loaded {len(users)} user configuration(s)")

    if not users:
        print("[CLOCK_API_RAW] No valid user configuration found. Skipping sign-in.")
        return

    clock_res = {}
    report_res = {}

    if args.mode == "report":
        print("[CLOCK_API_RAW] 当前为周月报专项模式，跳过打卡直接执行周月报自动管理与补齐", flush=True)
        clock_res = {"status": "skipped", "message": "Report mode"}
        report_res = submit_reports(users)
    elif args.mode == "clock":
        clock_res = send_sign_in_threading(users)
        print(f"[CLOCK_API_RAW] Clock/Sign-in result: {json.dumps(clock_res, ensure_ascii=False)}")
        report_res = {"status": "skipped", "message": "Clock only mode"}
    else:
        clock_res = send_sign_in_threading(users)
        print(f"[CLOCK_API_RAW] Clock/Sign-in result: {json.dumps(clock_res, ensure_ascii=False)}")
        report_res = submit_reports(users)

    auth_notice = ""
    try:
        from modules.save_user_info import latest_auth_info
        if latest_auth_info and latest_auth_info.get("registerUrl"):
            reg_url = latest_auth_info.get("registerUrl")
            out_no = latest_auth_info.get("outRegisterNo")
            auth_notice = (
                f"\n\n【重要：工学云 304 安全风控提示】\n"
                f"平台检测到异地/海外 IP 访问，需在手机支付宝完成一次实名验证：\n"
                f"1. 最新验证单号: {out_no}\n"
                f"2. 支付宝直跳验证链接: {reg_url}\n"
                f"（提示：若后续在 GitHub Secrets 配置国内 PROXY_URL，可避开海外 IP 风控直接打卡成功）"
            )
            print(f"[CLOCK_API_RAW] {auth_notice}")
    except Exception as e:
        print(f"[CLOCK_API_RAW] Error compiling auth notice: {e}")

    notify_content = f"工学云自动化运行结果 ({args.mode}):\n打卡结果: {json.dumps(clock_res, ensure_ascii=False)}\n报告结果: {json.dumps(report_res, ensure_ascii=False)}{auth_notice}"
    compat_adapter.notify_all("工学云打卡与周月报通知", notify_content)

    email_subject = "工学云需要安全验证提醒" if auth_notice else "工学云自动打卡与报告结果通知"
    send_email(email_subject, notify_content)

    # 3. 自动清理与归档已超时的历史 Issue，保持仓库看板清爽干净
    try:
        from modules.clean_issues import clean_old_issues
        clean_old_issues(keep_open_max=2)
    except Exception as e:
        print(f"[ISSUE_CLEAN_WARN] 清理历史 Issue 异常: {e}")

if __name__ == "__main__":
    main()
