"""Render shadow ledger events and send them only through configured channels."""
import argparse
import csv
import json
import math
import os
import re
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ACCOUNTS = {"DEF50", "E4M", "V5", "C3"}
ACTION_STATES = {"PROXY_ORDER", "SIGNAL_DUE_NO_PROXY_FILL"}
V5_VERDICT = Path(__file__).resolve().parents[1]/"reports/phase7c_hardening/phase7c_v5_placebo_verdict.json"
WECOM_REQUIRED = ("SHADOW_WECOM_CORP_ID", "SHADOW_WECOM_CORP_SECRET", "SHADOW_WECOM_AGENT_ID")
SECRET_ENV = (
    "TUSHARE_TOKEN", "TUSHARE_HTTP_URL", "PHASE7A_BASIC_AUTH_PASS",
    "SHADOW_SMTP_PASS", "SHADOW_NOTIFY_WEBHOOK_URL",
    "SHADOW_WECOM_CORP_SECRET", "SHADOW_SERVERCHAN_SENDKEY", "SHADOW_PUSHPLUS_TOKEN",
)
CHANNELS = {
    "webhook": ("SHADOW_NOTIFY_WEBHOOK_URL",),
    "smtp": ("SHADOW_SMTP_HOST",),
    "wecom_app": (*WECOM_REQUIRED, "SHADOW_WECOM_TO_USER"),
    "serverchan": ("SHADOW_SERVERCHAN_SENDKEY",),
    "pushplus": ("SHADOW_PUSHPLUS_TOKEN",),
}


def redactor(env):
    values = {env[name] for name in SECRET_ENV if env.get(name)}
    try:
        webhook = urlsplit(env.get("SHADOW_NOTIFY_WEBHOOK_URL") or "")
        values.update(value for _, value in parse_qsl(webhook.query))
        if webhook.password:
            values.add(webhook.password)
    except ValueError:
        pass
    secrets = sorted({form for value in values
                      for form in (value, unquote(value), quote(value, safe=""), quote_plus(value))},
                     key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, secrets))) if secrets else None

    def redact(value):
        value = re.sub(r"https?://(?:sctapi\.ftqq\.com/|qyapi\.weixin\.qq\.com/cgi-bin/)\S+",
                       "[REDACTED]", value, flags=re.I)
        return pattern.sub("[REDACTED]", value) if pattern else value

    return redact


def read_object(path):
    try:
        status = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def action_rows(directory, day):
    try:
        with (directory/"next_open_order_ticket.csv").open(encoding="utf-8-sig", newline="") as stream:
            return [row for row in csv.DictReader(stream)
                    if row.get("account") in ACCOUNTS and row.get("state") in ACTION_STATES
                    and (not row.get("as_of") or row["as_of"] == day)]
    except FileNotFoundError:
        return []


def observer_target_changed(directory, day):
    observer = read_object(directory/"observer_v15"/"status.json")
    targets = observer.get("macro_allocations")
    reference = observer.get("reference")
    if not isinstance(targets, list) or not isinstance(reference, dict) or reference.get("as_of") != day:
        return False
    codes = {row["code"] for row in targets if isinstance(row, dict) and row.get("as_of") == day
             and isinstance(row.get("code"), str)}
    tickets = reference.get("items")
    return isinstance(tickets, dict) and any(
        isinstance(row, dict) and row.get("leg") == "MACRO_GNB_SHARPE_INVVOL"
        and isinstance(row.get("code"), str) and row["code"] in codes
        and isinstance(row.get("shares_delta"), int) and row["shares_delta"] != 0
        for key, rows in tickets.items() if key.startswith("THREE_PILLAR_60_40/") and isinstance(rows, list)
        for row in rows
    )


def observer_notice(directory, day):
    folder = directory / "observer_v15"
    observer = read_object(folder / "status.json")
    sync = read_object(folder / "sidecar_sync_status.json")
    verified = sync.get("last_verified_day")
    if sync and (sync.get("state") != "synced" or not isinstance(verified, str) or verified < day):
        return [], "三柱 60/40 侧车待核验，当前目标可能滞后"
    reference = observer.get("reference")
    reference = reference if isinstance(reference, dict) else {}
    opening = reference.get("opening_day")
    if not isinstance(opening, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", opening):
        opening = None
    targets = observer.get("macro_allocations")
    weights = {row["code"]: row["weight_pct"] for row in (targets if isinstance(targets, list) else [])
               if isinstance(row, dict) and isinstance(row.get("code"), str)
               and type(row.get("weight_pct")) in (int, float) and 0 <= row["weight_pct"] <= 100
               and math.isfinite(row["weight_pct"])}
    month_end = (opening and reference.get("as_of") == day and opening[:7] != day[:7]
                 and isinstance(targets, list) and any(isinstance(row, dict) and row.get("as_of") == day
                                                       for row in targets))
    changed = sync.get("latest_session") == day and sync.get("macro_target_changed") is True
    if not (month_end or changed or observer_target_changed(directory, day)):
        return [], None
    lines = ["【观察盘参考】三柱 60/40 压舱目标更新"]
    for code, name in (("518880.SH", "黄金"), ("513100.SH", "纳指100"), ("511010.SH", "5 年国债")):
        if code in weights:
            lines.append(f"{name}｜目标权重 {weights[code]:.1f}%")
    if opening:
        lines.append(f"次月首个交易日 {opening} 生效" if month_end else f"{opening} 生效")
    elif weights:
        lines.append("目标权重于次月首个交易日生效")
    if weights.get("513100.SH", 0) > 0:
        lines.append("下单前请核对券商 IOPV 溢价率")
    return lines, None


def action_details(orders):
    primary = [row for row in orders if row["account"] == "E4M"]
    details = []
    if primary:
        opening = primary[0].get("opening_day") or "下一交易日"
        details.append(f"主力 E4M｜{opening} 9:25 开盘试算")
        for row in primary:
            if row["state"] == "SIGNAL_DUE_NO_PROXY_FILL":
                details.append("有调仓信号，按当前代理价暂未生成买卖单")
                continue
            side = row.get("side") or ""
            side = {"buy": "买入", "sell": "卖出"}.get(side.lower(), side)
            details.append(f"{side} {row.get('code', '')} {row.get('name', '')}｜"
                           f"{row.get('shares', '—')} 股｜代理价 ¥{row.get('proxy_price_rmb', '—')}")
    others = [row for row in orders if row["account"] != "E4M"]
    if others:
        details.append("其他账户参考")
    v5_observation = (any(row["account"] == "V5" for row in others)
                      and read_object(V5_VERDICT).get("verdict") == "UNVERIFIED_OBSERVATION")
    for row in others:
        if v5_observation and row["account"] == "V5":
            row = {**row, "risk": "OBSERVATION · 波动率待验"}
        fields = ("account", "risk", "state", "side", "code", "name")
        label = " ".join(row[key] for key in fields if row.get(key))
        if row.get("proxy_price_rmb") and row.get("shares"):
            label += f" | 代理价 ¥{row['proxy_price_rmb']} | {row['shares']} 股"
        details.append(label)
    return details


def decide(args, env):
    redact = redactor(env)
    status = read_object(args.status_dir/"last_collection_status.json")
    state = status.get("state")
    kind = None
    details = []
    if args.exit_code not in (0, 10) or state == "collection_error":
        kind = "ERROR"
        details.append("操作结论｜采集或入账异常，请核对运行状态")
    elif args.exit_code == 10 or state == "pending_upstream_publication":
        if args.notify_on_pending:
            kind = "PENDING"
            details.append("操作结论｜行情待补齐")
    else:
        orders = action_rows(args.status_dir, args.date)
        shadow = read_object(args.status_dir/"shadow_status.json")
        fresh = shadow.get("latest_session", args.date) == args.date
        m200 = shadow.get("m200")
        m200 = m200 if fresh and isinstance(m200, dict) else {}
        flip = args.exit_code == 0 and m200.get("flip") is True
        if orders:
            kind = "ACTION_DUE"
            details.append("操作结论｜下一交易日有调仓信号，请核对开盘试算")
            details.extend(action_details(orders))
        elif flip:
            kind = "M200_FLIP"
            details.append("操作结论｜大盘强弱状态切换，暂无买卖单")
        elif args.always:
            kind = "STATUS"
            details.append("测试通知｜当前无调仓或大盘状态切换")
        if kind and m200:
            label = {"weak": "弱市", "strong": "强市"}.get(str(m200.get("state")), "待核对")
            cap = m200.get("attack_cap_pct")
            suffix = f"｜E4M 进攻仓位上限 {cap:g}%" if type(cap) in (int, float) else ""
            details.append(f"大盘 M200｜{label}{suffix}")
            if flip:
                details.append("【状态切换】大盘强弱状态今日发生切换")
        if args.action == "DailyAll" or kind:
            observer_lines, stale_notice = observer_notice(args.status_dir, args.date)
            if observer_lines:
                kind = kind or "OBSERVER_TARGET_UPDATE"
                details.extend(observer_lines)
            elif kind and stale_notice:
                details.append(stale_notice)
    if kind in ("ERROR", "PENDING"):
        reason = status.get("reason")
        if isinstance(reason, str) and reason.strip():
            reason = redact(reason)
            details.append(" ".join(re.sub(r"https?://\S+", "[REDACTED]", reason, flags=re.I).split())[:300])
        else:
            details.append("采集或入账进程未提供原因")
    if not kind and args.always:
        kind = "STATUS"
        details.append("测试通知")
    title = redact(f"[{kind}] {args.date} {args.action}") if kind else None
    message = redact("\n".join([title, *details, *([f"exit_code={args.exit_code}"] if args.exit_code else [])])) if title else None
    channels = [channel for channel, keys in CHANNELS.items() if any(env.get(key) for key in keys)]
    return dict(notify=bool(kind), event=kind, title=title, message=message,
                channels=channels, dry_run=args.dry_run)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NotificationError(ValueError):
    """A delivery error whose message is safe to include in the CLI output."""


def http_request(url, provider, *, payload=None, result_field=None, expected_code=0):
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = Request(url, data, headers=headers, method="POST" if data is not None else "GET")
        with build_opener(NoRedirects()).open(request, timeout=10) as response:
            if not result_field:
                return None
            result = json.loads(response.read())
    except Exception:
        raise NotificationError(f"{provider} 请求失败 [REDACTED]") from None
    code = result.get(result_field) if isinstance(result, dict) else None
    if result_field == "feishu_code" and isinstance(result, dict):
        code = result.get("code", result.get("StatusCode"))
    if type(code) is not int or code != expected_code:
        raise NotificationError(f"{provider} 拒绝消息或响应格式异常")
    return result


def send_webhook(url, decision):
    try:
        destination = urlsplit(url)
        host = destination.hostname
    except ValueError:
        raise NotificationError("Invalid notification webhook URL [REDACTED]") from None
    if destination.scheme not in ("http", "https") or not host:
        raise NotificationError("Invalid notification webhook URL [REDACTED]")
    if host == "open.feishu.cn":
        payload = {"msg_type": "text", "content": {"text": decision["message"]}}
        return http_request(url, "飞书 Webhook", payload=payload, result_field="feishu_code")
    if host == "qyapi.weixin.qq.com" and "/cgi-bin/webhook/send" in destination.path:
        if destination.scheme != "https":
            raise NotificationError("企业微信机器人 Webhook 必须使用 HTTPS")
        payload = {"msgtype": "markdown", "markdown": {"content": decision["message"]}}
        return http_request(url, "企业微信机器人", payload=payload, result_field="errcode")
    payload = {key: decision[key] for key in ("event", "title", "message")}
    return http_request(url, "Webhook", payload=payload)


def send_wecom_app(env, decision):
    if not all(env.get(key) for key in WECOM_REQUIRED):
        raise NotificationError("企业微信自建应用配置不完整，请设置 " + "、".join(WECOM_REQUIRED))
    corp, secret, agent = (env[key] for key in WECOM_REQUIRED)
    if not re.fullmatch(r"[0-9]+", agent) or len(agent) > 10:
        raise NotificationError("SHADOW_WECOM_AGENT_ID 必须为数字")
    base = "https://qyapi.weixin.qq.com/cgi-bin"
    query = urlencode({"corpid": corp, "corpsecret": secret})
    result = http_request(f"{base}/gettoken?{query}", "企业微信获取凭据", result_field="errcode")
    token = result.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise NotificationError("企业微信获取凭据响应缺少 access_token")
    payload = {"touser": env.get("SHADOW_WECOM_TO_USER") or "@all", "agentid": int(agent),
               "msgtype": "text", "text": {"content": decision["message"]}}
    http_request(f"{base}/message/send?{urlencode({'access_token': token})}", "企业微信自建应用",
                 payload=payload, result_field="errcode")


def send_serverchan(env, decision):
    key = quote(env["SHADOW_SERVERCHAN_SENDKEY"], safe="")
    payload = {"title": decision["title"], "desp": decision["message"]}
    http_request(f"https://sctapi.ftqq.com/{key}.send", "Server酱", payload=payload, result_field="code")


def send_pushplus(env, decision):
    payload = {"token": env["SHADOW_PUSHPLUS_TOKEN"], "title": decision["title"],
               "content": decision["message"], "template": "markdown"}
    if env.get("SHADOW_PUSHPLUS_TOPIC"):
        payload["topic"] = env["SHADOW_PUSHPLUS_TOPIC"]
    http_request("https://www.pushplus.plus/send", "PushPlus", payload=payload, result_field="code", expected_code=200)


def send_smtp(env, decision):
    host, port = env["SHADOW_SMTP_HOST"], int(env.get("SHADOW_SMTP_PORT") or "587")
    user, password = env.get("SHADOW_SMTP_USER"), env.get("SHADOW_SMTP_PASS")
    if bool(user) != bool(password):
        raise ValueError("SMTP user and password must be configured together")
    message = EmailMessage()
    message["Subject"] = decision["title"]
    message["From"] = env["SHADOW_SMTP_FROM"]
    message["To"] = env["SHADOW_SMTP_TO"]
    message.set_content(decision["message"])
    ssl_context = ssl.create_default_context()
    connection = (smtplib.SMTP_SSL(host, port, timeout=10, context=ssl_context) if port == 465
                  else smtplib.SMTP(host, port, timeout=10))
    with connection as smtp:
        if port != 465:
            smtp.starttls(context=ssl_context)
        if user:
            smtp.login(user, password)
        if smtp.send_message(message):
            raise smtplib.SMTPException("SMTP refused a recipient")


def notification_date(value):
    day = date.fromisoformat(value).isoformat()
    if day != value:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD")
    return day


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status-dir", required=True, type=Path)
    parser.add_argument("--exit-code", required=True, type=int)
    parser.add_argument("--action", required=True)
    parser.add_argument("--date", required=True, type=notification_date)
    for flag in ("notify-on-pending", "always", "dry-run"):
        parser.add_argument(f"--{flag}", action="store_true")
    args = parser.parse_args(argv)
    decision = decide(args, os.environ)
    failures = []
    senders = {"wecom_app": send_wecom_app, "serverchan": send_serverchan, "pushplus": send_pushplus,
               "smtp": send_smtp, "webhook": lambda env, message: send_webhook(env["SHADOW_NOTIFY_WEBHOOK_URL"], message)}
    if decision["notify"] and not args.dry_run:
        for channel in decision["channels"]:
            try:
                senders[channel](os.environ, decision)
            except NotificationError as exc:
                failures.append(dict(channel=channel, error_type=type(exc).__name__, error=str(exc)))
            except Exception as exc:
                # Provider errors can include raw addresses and credentials.
                failures.append(dict(channel=channel, error_type=type(exc).__name__))
    print(json.dumps(dict(decision, delivery_failures=failures), ensure_ascii=False))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
