#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smokingpipes 稀有斗草补货监控（GitHub Actions / VPS 通用单轮版）

设计要点
- 由 GitHub Actions runner（或境外 VPS）自己访问 smokingpipes.com，本机网络不跨境。
- 用 curl_cffi 伪装浏览器 TLS 指纹：站点按指纹拦，不按 IP 拦（实测同机同秒
  curl_cffi=200 / node fetch=403）。
- 只在"缺货 -> 有货"跳变时告警；重复提醒有间隔锁。
- 状态只在跳变时写盘（CI 里据此决定是否提交 state.json，避免刷爆提交历史）。
- 告警走企业微信群机器人 webhook（repo secret SP_WECOM_WEBHOOK）。

用法
  python3 sp_watch_ci.py --once --dry-run    # 跑一轮，只打印不推送
  python3 sp_watch_ci.py --once              # 跑一轮（CI 用），有货才推送
  python3 sp_watch_ci.py --dump              # 打印解析到的全部商品，排查用
  python3 sp_watch_ci.py --test-push         # 发测试消息验证 webhook
  python3 sp_watch_ci.py                     # 常驻轮询（VPS 用，交给 systemd）

依赖： pip install curl_cffi
"""
import argparse
import json
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

try:
    from curl_cffi import requests as creq
except ImportError:
    sys.stderr.write("缺少依赖: pip install curl_cffi\n")
    sys.exit(2)

# ============================ 配置区（改这里） ============================
BASE = "https://www.smokingpipes.com"

# 企业微信群机器人 webhook：GitHub Actions 里配成 repo secret: SP_WECOM_WEBHOOK
WECOM_WEBHOOK = os.environ.get("SP_WECOM_WEBHOOK", "")

# 关注的品牌页（品牌页比单个商品页稳定，能一次看到该品牌所有调配）
BRANDS = [
    ("Esoterica", "/pipe-tobacco/esoterica/"),
    ("Balkan Sobranie", "/pipe-tobacco/Balkan-Sobranie/"),
    ("Germain's", "/pipe-tobacco/germain/"),
]

INTERVAL_SEC = 45          # 基础轮询间隔（秒）
JITTER_SEC = 25            # 随机抖动上限，实际间隔 = INTERVAL + rand(0, JITTER)
REMIND_HOURS = 12          # 仍在售时，多少小时后再提醒一次
BLOCK_BACKOFF_MIN = 10     # 被 Cloudflare 拦时的退避起点（分钟），之后指数增长到上限
BLOCK_BACKOFF_MAX_MIN = 45
FIRST_RUN_ALERT = False    # 首次部署时若已有货是否立刻告警（False = 只记录基线，防刷屏）

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
LOG_FILE = os.path.join(HERE, "watch.log")
CST = timezone(timedelta(hours=8))

CF_MARKERS = (
    "just a moment",
    "cf-challenge",
    "attention required",
    "enable javascript and cookies to continue",
    "checking your browser",
    "cf-error-details",
)
# =======================================================================


def now_cst():
    return datetime.now(CST)


def log(msg):
    line = "[%s] %s" % (now_cst().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
    except Exception:
        pass


def strip_tags(s):
    s = re.sub(r"(?is)<script.*?</script>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    for a, b in (("&amp;", "&"), ("&nbsp;", " "), ("&#39;", "'"), ("&quot;", '"')):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"items": {}, "fail_streak": 0, "last_run": None}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def new_session():
    return creq.Session(impersonate="chrome")


def fetch(session, path, attempts=2):
    """返回 (html, error_kind)。error_kind: None / 'blocked' / 'http_NNN' / 'parse' """
    url = BASE + path
    kind = None
    for attempt in range(attempts):
        try:
            r = session.get(url, timeout=45,
                            headers={"Accept-Language": "en-US,en;q=0.9",
                                     "Cache-Control": "no-cache",
                                     "Pragma": "no-cache"})
            code = r.status_code
            txt = r.text or ""
            low = txt.lower()
            if code in (403, 429, 503) or any(m in low for m in CF_MARKERS):
                kind = "blocked"
                log("  blocked: HTTP %s, len=%d" % (code, len(txt)))
            elif code != 200:
                kind = "http_%s" % code
            elif "product-card" not in low:
                kind = "parse"
                log("  no product cards (len=%d)" % len(txt))
            else:
                return txt, None
        except Exception as exc:
            kind = "%s" % type(exc).__name__
            log("  fetch error: %s: %s" % (type(exc).__name__, exc))
        time.sleep(3 + attempt * 4)
    return None, kind or "unknown"


CARD_SPLIT = re.compile(r'(?i)<article class="product-card"')


def parse_cards(html):
    items = []
    for blk in CARD_SPLIT.split(html)[1:]:
        blk = blk.split("</article>")[0]
        pid = re.search(r'data-productid="(\d+)"', blk)
        url = re.search(r'data-url="([^"]+)"', blk)
        title = re.search(r'(?is)product-card-title">\s*<a[^>]*>(.*?)</a>', blk)
        sku = re.search(r'product-card-sku">(.*?)<', blk)
        price = re.search(r'product-card-base-price">(.*?)<', blk)
        if not title:
            continue
        nostock = "product-card-nostock-msg" in blk
        addcart = "product-card-add-to-cart-btn" in blk
        in_stock = (not nostock) and (addcart or bool(price))
        items.append({
            "id": pid.group(1) if pid else "",
            "key": (sku.group(1).strip() if sku else (pid.group(1) if pid else "")),
            "name": strip_tags(title.group(1)),
            "sku": sku.group(1).strip() if sku else "",
            "url": (BASE + url.group(1)) if url else BASE,
            "price": strip_tags(price.group(1)) if price else "",
            "in_stock": bool(in_stock),
        })
    return items


def stock_set(items):
    return ",".join(sorted(k for k, v in items.items() if v.get("in_stock")))


def wecom_send(text, dry=False):
    payload = {"msgtype": "markdown", "markdown": {"content": text[:4000]}}
    if dry:
        print("\n--- DRY RUN, 本应推送到企微 ---\n" + text + "\n--- end ---")
        return True
    if not WECOM_WEBHOOK:
        log("WARN: 未配置 SP_WECOM_WEBHOOK，告警只写日志")
        return False
    try:
        r = creq.post(WECOM_WEBHOOK, json=payload, impersonate="chrome", timeout=20)
        ok = r.status_code == 200 and '"errcode":0' in r.text.replace(" ", "")
        log("wecom push: HTTP %s %s" % (r.status_code, r.text[:120]))
        return ok
    except Exception as exc:
        log("wecom push failed: %s" % exc)
        return False


def run_once(dry=False, dump=False):
    state = load_state()
    prev = state.get("items", {})
    first_run = not prev
    now = now_cst()
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")

    session = new_session()
    alerts, errors, fetched_any = [], [], False
    new_items = dict(prev)

    for brand, path in BRANDS:
        html, err = fetch(session, path)
        if html is None:
            errors.append("%s(%s)" % (brand, err))
            log("FAIL %s: %s" % (brand, err))
            continue
        fetched_any = True
        cards = parse_cards(html)
        if not cards:
            errors.append("%s(0商品)" % brand)
            log("FAIL %s: parsed 0 items" % brand)
            continue
        in_stock_n = sum(1 for c in cards if c["in_stock"])
        log("OK %s: %d 款, 在售 %d" % (brand, len(cards), in_stock_n))
        if dump:
            for c in cards:
                print("   [%s] %s | %s | %s" % ("有货" if c["in_stock"] else "缺货",
                                                c["name"][:46], c["price"] or "-", c["url"]))
        for it in cards:
            key = "%s|%s" % (brand, it["key"])
            old = prev.get(key) or {}
            was = bool(old.get("in_stock"))
            is_now = it["in_stock"]
            should, reason = False, ""
            if is_now and not was:
                if first_run and not FIRST_RUN_ALERT:
                    reason = ""
                else:
                    should, reason = True, ("首次发现即在售" if not old else "新上架")
            elif is_now and was and old.get("last_alert"):
                try:
                    lt = datetime.strptime(old["last_alert"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
                    if now - lt >= timedelta(hours=REMIND_HOURS):
                        should, reason = True, "仍在售"
                except Exception:
                    pass
            rec = dict(old)
            rec.update({"brand": brand, "name": it["name"], "sku": it["sku"], "url": it["url"],
                        "price": it["price"], "in_stock": is_now, "seen_at": now_s})
            if should:
                rec["last_alert"] = now_s
                alerts.append((brand, rec, reason))
            new_items[key] = rec

    jumped = stock_set(new_items) != stock_set(prev)
    need_save = first_run or jumped or bool(alerts) or not fetched_any
    if fetched_any:
        state["items"] = new_items
        state["fail_streak"] = 0
    else:
        state["fail_streak"] = int(state.get("fail_streak", 0)) + 1
    if need_save:
        state["last_run"] = now_s
        save_state(state)
        log("state saved (first_run=%s jumped=%s alerts=%d)" % (first_run, jumped, len(alerts)))

    if alerts:
        lines = ["**🚨 Smokingpipes 斗草到货 %s**" % now_s, ""]
        by_brand = {}
        for brand, rec, reason in alerts:
            by_brand.setdefault(brand, []).append((rec, reason))
        for brand, rows in by_brand.items():
            lines.append("**【%s】%d 款**" % (brand, len(rows)))
            for rec, reason in rows:
                lines.append("- [%s](%s) %s（%s）" % (rec["name"], rec["url"],
                                                     rec.get("price") or "见页面", reason))
            lines.append("")
        lines.append("手慢无，稀有调配常几小时内售罄。")
        wecom_send("\n".join(lines), dry=dry)
        log("ALERT %d 款: %s" % (len(alerts), ", ".join(r["name"] for _b, r, _x in alerts)[:200]))

    fs = state.get("fail_streak", 0)
    if errors and fs and fs % 6 == 0:
        wecom_send("**⚠️ Smokingpipes 监控连续 %d 轮抓取失败**\n%s\n可能被 Cloudflare 拦，需要换出口或降频。" %
                   (fs, "; ".join(errors)), dry=dry)

    return 0 if fetched_any else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不推送企微")
    ap.add_argument("--dump", action="store_true", help="打印解析到的全部商品")
    ap.add_argument("--test-push", action="store_true", help="发一条测试消息到企微群，验证 webhook")
    args = ap.parse_args()

    if args.test_push:
        return 0 if wecom_send("**✅ Smokingpipes 监控已上线**\n测试消息 %s\n有货会带上名称/价格/链接。" %
                               now_cst().strftime("%Y-%m-%d %H:%M:%S")) else 1

    if args.once or args.dump:
        return run_once(dry=args.dry_run or args.dump, dump=args.dump)

    log("常驻模式启动：%d 个品牌页, 间隔 %ds+0~%ds" % (len(BRANDS), INTERVAL_SEC, JITTER_SEC))
    backoff_min = 0
    while True:
        try:
            rc = run_once()
            backoff_min = BLOCK_BACKOFF_MIN if rc != 0 else 0
        except Exception:
            log("EXC: %s" % traceback.format_exc().replace("\n", " | ")[:400])
            backoff_min = BLOCK_BACKOFF_MIN if backoff_min == 0 else min(backoff_min * 2, BLOCK_BACKOFF_MAX_MIN)
        if backoff_min:
            sleep = backoff_min * 60 + random.randint(0, 60)
            log("退避 %d 秒后再试" % sleep)
        else:
            sleep = INTERVAL_SEC + random.randint(0, JITTER_SEC)
        time.sleep(sleep)


if __name__ == "__main__":
    sys.exit(main())
