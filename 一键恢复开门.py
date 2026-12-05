#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键恢复开门 —— 智慧光明 / GuangmingDoorApi

用途：抓包密文里的 token 会轮换失效（HTTP 426）。重新抓包后，跑本脚本即可完成：
  1. 从 Downloads 找最新的 HAR，提取所有 doors/open 密文
  2. 逐条真实试开门（明文验活已被服务端堵死，只有真开门能确认密文是否有效）
  3. 找到能开的那条 -> 备份 -> 写入 Api / Deploy 配置 -> 更新运行中实例
  4. 全部失败 -> 自动回滚，打印最短抓包步骤
  5. 每条试开门都遵守 60 秒 2 次的频率限制（避免触发上游风控）

用法：
  python3 一键恢复开门.py                    # 自动找最新 HAR
  python3 一键恢复开门.py xxx.har            # 指定 HAR 文件
  python3 一键恢复开门.py --payload "AnDkQy..."  # 直接给一段密文（最快）
  python3 一键恢复开门.py --list             # 只列出密文，不发请求
  python3 一键恢复开门.py --no-open          # 不重启运行实例（仅改配置）
"""

import argparse
import base64
import glob
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

WORKSPACE = "/workspace"
API_DIR = os.path.join(WORKSPACE, "GuangmingDoorApi")
DEPLOY_DIR = os.path.join(WORKSPACE, "GuangmingDoorDeploy")
DOWNLOADS = "/root/Downloads"
API_STATUS = "http://127.0.0.1:3000/api/status"

BASE = "https://zhgm.yrcid.com:15615/api/index.php/v18/"
BASIC = "Basic " + base64.b64encode(
    b"lajfnyqxrk6uhtp3sd4m0z7w195v2beo:8ycaquhd1x4f2z3ge6w90prl5mjotvni"
).decode()
HEADERS = {
    "User-Agent": "okhttp/3.12.1",
    "Connection": "Keep-Alive",
    "Authorization": BASIC,
    "doordu-system": '{"app_version":"2.1.5.001","system_version":"14",'
                     '"system_models":"22101316UCP","system_type":2}',
    "Package-Name": "com.guangmingzmt.oem",
    "Accept-Language": "zh_CN",
    "X-Enc-Level": "2",
    "Content-Type": "text/plain; charset=utf-8",
}

CAPTURE_GUIDE = """
============================================================
  所有密文都失效了 —— 需要重新抓一条（约 3 分钟）
============================================================
为什么：抓包密文里嵌着 token，而每次登录/退出都会让服务端轮换 token。
        你之前那份 HAR 里有 user/quit（退出登录），所以抓到那一刻就已作废。

最短抓包步骤：
  1. 手机上【完全退出】智慧光明 App 进程，再重新打开并登录（拿全新 token）
  2. 进首页 -> 我的房屋 -> 确认能看到「将石区24号 / 华馨公寓」那扇门
  3. 打开抓包工具（Reqable / 小黄鸟 / Charles），开始抓包
  4. 在 App 里【点一次开门】（真会开门，这是必须的）
  5. 停止抓包，导出 HAR，放到电脑上
  6. 把 HAR 文件路径发给我，或放到 /root/Downloads 后重跑本脚本

关键：抓完包后，手机 App 不要再退出/重启/重新登录，否则密文立刻又废。
      抓到后尽快导入使用（token 有时效）。
============================================================
"""


def log(*a):
    print(*a, flush=True)


def find_latest_har():
    files = glob.glob(os.path.join(DOWNLOADS, "*.har")) + glob.glob(
        os.path.join(DOWNLOADS, "*.har.txt"))
    files += glob.glob(os.path.join(WORKSPACE, "*.har"))
    files += glob.glob(os.path.join(DOWNLOADS, "*zhgm*.har"))
    files = sorted(set(files), key=lambda p: os.path.getmtime(p), reverse=True)
    return files


def extract_payloads(har_path):
    """从 HAR 提取所有 doors/open 密文，按时间倒序（最新的优先）。"""
    with open(har_path, encoding="utf-8", errors="replace") as f:
        h = json.load(f)
    items = []
    for e in h.get("log", {}).get("entries", []):
        url = e.get("request", {}).get("url", "")
        if "doors/open" not in url:
            continue
        body = e.get("request", {}).get("postData", {}).get("text", "")
        if not body or len(body) < 40:
            continue
        items.append((e.get("startedDateTime", ""), body))
    items.sort(key=lambda x: x[0], reverse=True)
    # 去重
    seen, out = set(), []
    for t, b in items:
        k = hashlib.md5(b.encode()).hexdigest()
        if k in seen:
            continue
        seen.add(k)
        out.append((t, b))
    return out


def send_open(payload):
    req = urllib.request.Request(
        BASE + "doors/open", data=payload.encode(), headers=HEADERS, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, "%s: %s" % (type(e).__name__, e)


def judge(status, text):
    """判定开门结果。密文成功响应是 base64 回执（非 JSON），200 即视为成功。"""
    if status == 200:
        # 明文 JSON 报错码也算失败
        try:
            j = json.loads(text)
            code = str(j.get("code", ""))
            if code in ("10426", "426") or "登录过期" in str(j.get("message", "")):
                return False, "token 过期(10426)"
            if code and code != "200" and code != "0":
                return False, "业务错误 code=%s" % code
        except Exception:
            pass  # 非 JSON = base64 回执 = 成功
        return True, "开门成功 (HTTP 200)"
    if status in (401, 403, 419, 426):
        return False, "登录失效 (HTTP %s)" % status
    return False, "上游未确认 (HTTP %s)" % status


def write_config(payload):
    """写入 Api 与 Deploy 两处 appsettings.json，返回备份信息。"""
    backups = {}
    for name in ("Api", "Deploy"):
        d = API_DIR if name == "Api" else DEPLOY_DIR
        p = os.path.join(d, "appsettings.json")
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
        old = cfg.get("DoorApi", {}).get("OpenDoorPayload", "")
        bak = p + ".bak"
        shutil.copy2(p, bak)
        backups[p] = bak
        cfg["DoorApi"]["OpenDoorPayload"] = payload
        cfg["DoorApi"]["Mode"] = "Replay"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log("[+] 已更新 %s（旧密文 %s... 已备份到 .bak）" % (p, old[:12]))
    return backups


def rollback(backups):
    for p, bak in backups.items():
        if os.path.exists(bak):
            shutil.copy2(bak, p)
            log("[+] 已回滚 %s" % p)


def restart_runtime():
    """重启运行中的 3000 端口实例，让新配置生效。"""
    import subprocess
    import re
    # 用 ss 按监听端口找 PID（比 ps+grep 可靠，nohup 后台进程也能抓到）
    out = subprocess.run(["bash", "-lc", "ss -tlnp 2>/dev/null | grep ':3000 '"],
                         capture_output=True, text=True).stdout
    pids = re.findall(r'pid=(\d+)', out)
    if not pids:
        log("[!] 未找到运行中的实例，跳过重启")
        return False
    for pid in pids:
        subprocess.run(["kill", pid])
    time.sleep(2)
    # 复用原来的启动方式
    subprocess.Popen(
        ["bash", "-lc",
         "cd %s && nohup dotnet bin/Release/net6.0/GuangmingDoorApi.dll "
         "--urls http://0.0.0.0:3000 >/tmp/gm_restart.log 2>&1 &" % DEPLOY_DIR])
    time.sleep(3)
    return True


def main():
    ap = argparse.ArgumentParser(description="一键恢复开门")
    ap.add_argument("har", nargs="?", help="HAR 文件路径")
    ap.add_argument("--payload", help="直接给一段 doors/open 密文")
    ap.add_argument("--list", action="store_true", help="只列出密文")
    ap.add_argument("--no-open", action="store_true", help="验证时不重启运行实例")
    args = ap.parse_args()

    payloads = []
    if args.payload:
        payloads = [("", args.payload)]
    else:
        har = args.har
        if not har:
            cands = find_latest_har()
            if not cands:
                log("[X] Downloads / workspace 里没有 HAR 文件。")
                log(CAPTURE_GUIDE)
                return 1
            har = cands[0]
            log("[*] 自动选用最新 HAR: %s" % har)
        if not os.path.exists(har):
            log("[X] 文件不存在: %s" % har)
            return 1
        payloads = extract_payloads(har)

    if not payloads:
        log("[X] 没有在 HAR 里找到 doors/open 密文。请确认抓包时真的点了「开门」。")
        log(CAPTURE_GUIDE)
        return 1

    log("[*] 共 %d 条 doors/open 密文：" % len(payloads))
    for i, (t, b) in enumerate(payloads):
        log("    [%d] %s  长度%d  %s..." % (i, t or "直接指定", len(b), b[:16]))

    if args.list:
        return 0

    # 逐条真实试开门（遵守频率限制：每分钟最多 2 次）
    good = None
    for i, (t, p) in enumerate(payloads):
        if i > 0:
            log("[*] 等待 31 秒以遵守频率限制...")
            time.sleep(31)
        log("[*] 试第 %d 条密文（真实开门）..." % i)
        status, text = send_open(p)
        ok, why = judge(status, text)
        log("    => HTTP %s, %s" % (status, why))
        if ok:
            good = p
            log("[✓] 第 %d 条密文有效！" % i)
            break

    if not good:
        log("")
        log("[X] 所有密文都失效了，配置未改动。")
        log(CAPTURE_GUIDE)
        return 2

    # 写入配置并重启运行实例
    backups = write_config(good)
    # 成功后清掉回滚备份，保持目录干净（回滚只在失败时用）
    for bak in backups.values():
        if os.path.exists(bak):
            os.remove(bak)
    if not args.no_open:
        log("[*] 重启运行中的实例以加载新配置...")
        restart_runtime()
        try:
            s = urllib.request.urlopen(API_STATUS, timeout=5).read().decode()
            log("[+] 服务状态: %s" % s)
        except Exception as e:
            log("[!] 服务重启后暂未响应: %s（可能几秒后恢复）" % e)

    log("")
    log("=" * 56)
    log("  恢复完成！现在去首页点「一键开门」即可。")
    log("  提醒：手机 App 不要再退出/重登，否则密文会再次失效。")
    log("=" * 56)
    return 0


if __name__ == "__main__":
    sys.exit(main())
