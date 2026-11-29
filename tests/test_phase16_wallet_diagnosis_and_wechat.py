"""Phase 16 offline acceptance against signed prices, a temporary wallet and mock HTTP."""
import csv
from contextlib import redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from backend.app.config import ROOT, Settings
from backend.app.main import create_app
from scripts import notify_shadow_event as notify
from scripts.run_phase5a_multi_shadow import forbid_http


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Offline(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def guard_http(self):
        network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(network["attempts"], 0, "market_http_requests"))


class WalletDiagnosisTests(Offline):
    def setUp(self):
        super().setUp()
        self.db = self.folder / "shadow_v7a.sqlite3"
        shutil.copyfile(ROOT / "reports/phase7a_service_shadow" / self.db.name, self.db)
        self.initial_sha = sha256(self.db)
        settings = replace(Settings.from_env(), shadow_dir=self.folder, database=self.db,
                           api_read_only=False, live_quotes_enabled=False, allowed_hosts=("localhost",),
                           basic_auth_user="", basic_auth_password="")
        self.app = create_app(settings)
        self.client = self.enterContext(TestClient(self.app, base_url="http://localhost"))
        self.guard_http()

    def tearDown(self):
        self.assertEqual(sha256(self.db), self.initial_sha)

    def get(self, path):
        response = self.client.get("/api/v1/" + path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def save(self, positions, cash=1000, day="2026-11-24"):
        response = self.client.post("/api/v1/wallet/snapshot", headers={"X-Shadow-Ops": "1"},
                                    json=dict(day=day, positions=positions, cash_rmb=cash))
        self.assertEqual(response.status_code, 200, response.text)

    def test_concentration_factors_and_correlation(self):
        self.save([dict(code="002714.SZ", shares=10000, avg_cost=32),
                   dict(code="601398.SH", shares=100, avg_cost=6),
                   dict(code="601919.SH", shares=100, avg_cost=12)])
        wallet = self.folder / "wallet/wallet_user.sqlite3"
        before = sha256(wallet)
        diagnosis = self.get("wallet/diagnosis")
        self.assertTrue(diagnosis["has_snapshot"])
        self.assertEqual(diagnosis["capital_rmb"], "450000")
        self.assertEqual(diagnosis["snapshot_day"], "2026-11-24")
        self.assertEqual(sha256(wallet), before)
        risk = diagnosis["risk_summary"]
        self.assertEqual(risk["max_single_position_code"], "002714.SZ")
        self.assertGreater(risk["max_single_position_weight_pct"], 95)
        danger = next(a for a in risk["alerts"] if a["level"] == "danger")
        self.assertEqual(danger["code"], "SINGLE_POSITION_CONCENTRATION")
        self.assertIn("黑天鹅", danger["detail"])
        self.assertEqual(risk["total_nav_rmb"], risk["equity_mv_rmb"] + risk["cash_rmb"])
        self.assertEqual(risk["cash_rmb"], 1000)
        self.assertAlmostEqual(sum(i["weight_pct"] for i in risk["industry_breakdown"]), 100)
        items = diagnosis["items"]
        self.assertEqual(len(items), 3)
        self.assertAlmostEqual(risk["hhi_index"], sum(item["weight_of_equity_pct"] ** 2 for item in items))
        self.assertAlmostEqual(risk["avg_ivol_60d_pct"],
                               sum(item["ivol_60d_pct"] * item["weight_of_equity_pct"] / 100 for item in items))
        self.assertAlmostEqual(risk["max_single_position_weight_pct"],
                               100 * items[0]["market_value_rmb"] / risk["total_nav_rmb"])
        universe = self.get("market/universe")["items"]
        reference = {item["code"]: item for item in universe}
        for item in items:
            code = item["code"]
            ref = reference[code]
            for key in ("pe_ttm", "dv_ttm", "valuediv_rank"):
                self.assertEqual(item[key], ref[key])
                if code == "002714.SZ" and key != "dv_ttm":
                    self.assertIsNone(item[key], (code, key))
                else:
                    self.assertIsNotNone(item[key], (code, key))
            self.assertIsNotNone(item["ivol_60d_pct"])
            self.assertEqual(item["ivol_60d_pct"], ref["ivol_60d"])
            self.assertEqual(item["valuediv_total"], sum(row["valuediv_rank"] is not None for row in universe))
            self.assertEqual(item["ch4_rank"], ref["ch4_rank"])
            bar = self.get(f"market/kline/{code}")["bars"][-1]
            for period in (20, 60, 200):
                self.assertAlmostEqual(item[f"ma{period}_bias_pct"], 100 * (bar["close"] / bar[f"ma{period}"] - 1))
            expected = ("IN_MODEL_HOLDING" if "E4M" in ref["held_in"] else
                        "IN_MODEL_BUFFER" if ref["in_buffer"] else "IN_POOL_NOT_SELECTED")
            self.assertEqual(item["model_status"], expected)
        corr = diagnosis["correlation"]
        self.assertEqual(corr["codes"], [r["code"] for r in items])
        self.assertEqual(corr["common_days"], 120)
        self.assertEqual(len(corr["matrix"]), 3)
        for i, row in enumerate(corr["matrix"]):
            self.assertEqual(len(row), 3)
            self.assertEqual(row[i], 1.)
            for j, coefficient in enumerate(row):
                self.assertEqual(corr["matrix"][j][i], coefficient)
                self.assertTrue(-1 <= coefficient <= 1)
        defense = self.get("wallet/diagnosis?benchmark_account=DEF50&lookback=60")
        self.assertEqual(defense["benchmark_account"], "DEF50")
        self.assertEqual(defense["correlation"]["common_days"], 60)

    def test_unknown_and_nine_signed_etfs(self):
        fund_codes = [r["code"] for r in self.get("market/radar")["items"]]
        self.assertEqual(len(fund_codes), 9)
        self.save([dict(code=code, shares=100, avg_cost=0) for code in [*fund_codes, "999999.SH"]], cash=400000)
        data = self.get("wallet/diagnosis")
        unknown = next(item for item in data["items"] if item["code"] == "999999.SH")
        self.assertFalse(unknown["in_pit_pool"])
        self.assertEqual(unknown["model_status"], "OUTSIDE_POOL")
        self.assertEqual(unknown["plain_comment"], "暂无该标的 PIT 因子数据")
        for key in ("close", "pe_ttm", "dv_ttm", "valuediv_rank", "ivol_60d_pct", "weight_of_nav_pct"):
            self.assertIsNone(unknown[key])
        for item in data["items"]:
            if item is not unknown:
                self.assertEqual(item["asset"], "etf")
                self.assertIsNotNone(item["close"])
                self.assertIsNone(item["unrealized_pnl_pct"])
        self.assertIsNone(data["risk_summary"]["total_nav_rmb"])
        self.assertEqual(data["risk_summary"]["unpriced_codes"], ["999999.SH"])

    def test_empty_and_delete_last_snapshot(self):
        for initialized in (False, True):
            if initialized:
                self.save([], cash=500)
                risk = self.get("wallet/diagnosis")["risk_summary"]
                self.assertEqual(risk["cash_pct"], 100)
                self.assertTrue(any(alert["code"] == "HIGH_CASH" for alert in risk["alerts"]))
                response = self.client.delete("/api/v1/wallet/snapshot/2026-11-24", headers={"X-Shadow-Ops": "1"})
                self.assertEqual(response.status_code, 200)
            with patch("backend.app.services.wallet_diagnosis_service.market_view",
                       side_effect=AssertionError("empty wallet should avoid market reads")):
                data = self.get("wallet/diagnosis")
            self.assertFalse(data["has_snapshot"])
            self.assertEqual(data["items"], [])
            self.assertEqual(data["correlation"]["matrix"], [])
            self.assertIsNone(data["risk_summary"])
        self.assertEqual(self.get("live/snapshot")["market_http_requests"], 0)


class WeChatTests(Offline):
    def setUp(self):
        super().setUp()
        self.guard_http()
        self.env = dict(SHADOW_WECOM_CORP_ID="test-corp", SHADOW_WECOM_CORP_SECRET="corp secret/fixture",
                        SHADOW_WECOM_AGENT_ID="1000001", SHADOW_SERVERCHAN_SENDKEY="server/key-fixture",
                        SHADOW_PUSHPLUS_TOKEN="push-token-fixture", SHADOW_PUSHPLUS_TOPIC="observer",
                        SHADOW_NOTIFY_WEBHOOK_URL="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=robot-fixture")
        self.args = SimpleNamespace(status_dir=self.folder, action="DailyAll", date="2026-11-30",
                                    exit_code=0, notify_on_pending=False, always=False, dry_run=False)
        self.cli = ["--status-dir", str(self.folder), "--action", self.args.action, "--date", self.args.date,
                    "--exit-code", "0", "--always"]
        self.decision = notify.decide(SimpleNamespace(**(vars(self.args) | {"always": True})), self.env)
        self.transport = Mock()
        self.factory = self.enterContext(patch.object(notify, "build_opener", return_value=self.transport))

    def responses(self, *data):
        self.transport.open.side_effect = [io.BytesIO(json.dumps(row).encode()) for row in data]

    def requests(self):
        self.assertTrue(all(isinstance(c.args[0], notify.NoRedirects) for c in self.factory.call_args_list))
        self.assertTrue(all(c.kwargs == {"timeout": 10} for c in self.transport.open.call_args_list))
        return [c.args[0] for c in self.transport.open.call_args_list]

    def run_cli(self, *flags):
        output = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output):
            code = notify.main([*self.cli, *flags])
        text = output.getvalue()
        for key in notify.SECRET_ENV:
            if key in self.env:
                self.assertNotIn(self.env[key], text)
        self.assertNotIn("robot-fixture", text)
        return code, json.loads(text)

    def test_wecom_application_formats_and_each_error(self):
        self.responses({"errcode": 0, "access_token": "temporary/token"}, {"errcode": 0})
        notify.send_wecom_app(self.env, self.decision)
        token, send = self.requests()
        self.assertEqual(token.get_method(), "GET")
        self.assertEqual(urlsplit(token.full_url).path, "/cgi-bin/gettoken")
        self.assertEqual(parse_qs(urlsplit(token.full_url).query),
                         {"corpid": ["test-corp"], "corpsecret": [self.env["SHADOW_WECOM_CORP_SECRET"]]})
        self.assertEqual(send.get_method(), "POST")
        self.assertEqual(urlsplit(send.full_url).path, "/cgi-bin/message/send")
        self.assertEqual(parse_qs(urlsplit(send.full_url).query), {"access_token": ["temporary/token"]})
        self.assertEqual(json.loads(send.data), {"touser": "@all", "agentid": 1000001, "msgtype": "text",
                                                 "text": {"content": self.decision["message"]}})
        for responses in (({"errcode": 40013, "errmsg": self.env["SHADOW_WECOM_CORP_SECRET"]},),
                          ({"errcode": 0},),
                          ({"errcode": 0, "access_token": "temporary/token"},
                           {"errcode": 40099, "errmsg": "temporary/token"})):
            self.transport.open.reset_mock()
            self.responses(*responses)
            with self.assertRaises(ValueError) as error:
                notify.send_wecom_app(self.env, self.decision)
            self.assertNotIn("temporary/token", str(error.exception))
            self.assertNotIn(self.env["SHADOW_WECOM_CORP_SECRET"], str(error.exception))
            self.assertEqual(self.transport.open.call_count, len(responses))
        self.transport.open.reset_mock()
        with self.assertRaisesRegex(ValueError, "配置不完整"):
            notify.send_wecom_app({"SHADOW_WECOM_CORP_SECRET": "partial"}, self.decision)
        self.transport.open.assert_not_called()

    def test_wecom_robot_serverchan_and_pushplus(self):
        for sender, credential, address, field, ok, expected in (
            (notify.send_webhook, self.env["SHADOW_NOTIFY_WEBHOOK_URL"], self.env["SHADOW_NOTIFY_WEBHOOK_URL"],
             "errcode", 0, {"msgtype": "markdown", "markdown": {"content": self.decision["message"]}}),
            (notify.send_serverchan, self.env, "https://sctapi.ftqq.com/server%2Fkey-fixture.send", "code", 0,
             {"title": self.decision["title"], "desp": self.decision["message"]}),
            (notify.send_pushplus, self.env, "https://www.pushplus.plus/send", "code", 200,
             {"title": self.decision["title"], "content": self.decision["message"], "template": "markdown",
              "token": self.env["SHADOW_PUSHPLUS_TOKEN"], "topic": "observer"}),
        ):
            with self.subTest(sender=sender.__name__):
                self.responses({field: ok}, {field: 400, "errmsg": address})
                sender(credential, self.decision)
                request = self.requests()[-1]
                self.assertEqual(request.full_url, address)
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(json.loads(request.data), expected)
                with self.assertRaises(ValueError) as error:
                    sender(credential, self.decision)
                self.assertNotIn(address, str(error.exception))

    def test_dry_run_and_transport_failure_redact_body_and_urls(self):
        (self.folder / "last_collection_status.json").write_text(json.dumps({
            "state": "collection_error",
            "reason": " ".join(self.env.values()) + " https://sctapi.ftqq.com/server%2Fkey-fixture.send",
        }), encoding="utf-8")
        code, preview = self.run_cli("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(preview["event"], "ERROR")
        self.assertEqual(preview["delivery_failures"], [])
        self.assertIn("[REDACTED]", preview["message"])
        self.transport.open.assert_not_called()
        self.transport.open.side_effect = OSError("https://sctapi.ftqq.com/server%2Fkey-fixture.send robot-fixture")
        code, failed = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual({f["channel"] for f in failed["delivery_failures"]},
                         {"wecom_app", "webhook", "serverchan", "pushplus"})
        for failure in failed["delivery_failures"]:
            self.assertIn("[REDACTED]", failure["error"])
            self.assertNotIn("sctapi", failure["error"])
            self.assertNotIn("key-fixture", failure["error"])

    def test_m200_flip_with_or_without_orders_and_observer(self):
        day = self.args.date
        shadow = self.folder / "shadow_status.json"
        shadow.write_text(json.dumps({"latest_session": day,
                                      "m200": {"flip": True, "state": "weak", "attack_cap_pct": 25}}),
                          encoding="utf-8")
        decision = notify.decide(self.args, self.env)
        self.assertEqual(decision["event"], "M200_FLIP")
        self.assertIn("弱市｜E4M 进攻仓位上限 25%", decision["message"])
        self.assertNotIn("观察盘参考", decision["message"])
        self.args.exit_code = 10
        self.assertFalse(notify.decide(self.args, self.env)["notify"])
        self.args.exit_code = 0
        observer = self.folder / "observer_v15"
        observer.mkdir()
        (observer / "status.json").write_text(json.dumps({
            "macro_allocations": [{"code": "511010.SH", "as_of": day}],
            "reference": {"as_of": day, "items": {"THREE_PILLAR_60_40/450000": [
                {"code": "511010.SH", "leg": "MACRO_GNB_SHARPE_INVVOL", "shares_delta": 100}]}},
        }), encoding="utf-8")
        with (self.folder / "next_open_order_ticket.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["account", "state", "side", "code", "name", "shares", "proxy_price_rmb", "opening_day", "as_of"])
            writer.writerow(["E4M", "PROXY_ORDER", "sell", "601398.SH", "工商银行", 100, "6.50", day, "2026-11-27"])
            writer.writerow(["E4M", "PROXY_ORDER", "buy", "600015.SH", "华夏银行", 100, "6.50", "2026-12-01", day])
        action = notify.decide(self.args, self.env)
        self.assertEqual(action["event"], "ACTION_DUE")
        for message in ("2026-12-01 9:25", "买入 600015.SH 华夏银行", "100 股", "代理价 ¥6.50",
                        "大盘强弱状态今日发生切换", "【观察盘参考】三柱 60/40 压舱目标更新"):
            self.assertIn(message, action["message"])
        self.assertNotIn("601398.SH", action["message"])


class ReleaseProtection(unittest.TestCase):
    def test_bash_syntax(self):
        git = shutil.which("git")
        bundled_bash = Path(git).parent.parent / "bin/bash.exe" if git else None
        bash = str(bundled_bash) if bundled_bash and bundled_bash.is_file() else shutil.which("bash")
        if bash:
            subprocess.run([bash, "-n", "deploy/run_daily_shadow.sh"], cwd=ROOT, check=True, timeout=30)

    def test_every_protected_path_matches_signed_and_before(self):
        manifest = ROOT / "reports/phase16_wallet_and_wechat/phase16_manifest.json"
        recorded = json.loads(manifest.read_bytes())
        source = ROOT / recorded["baseline"]
        self.assertEqual(sha256(source), recorded["baseline_sha256"])
        signed = json.loads(source.read_bytes())["after"]
        self.assertGreaterEqual(len(signed), 404)
        self.assertEqual(recorded["before"], signed)
        self.assertEqual({name: sha256(ROOT / name) for name in signed}, signed)
        if "after" in recorded:
            self.assertEqual(recorded["after"], signed)

    def test_phase15_contract_is_exactly_additive(self):
        old = json.loads((ROOT / "backend/openapi_phase15.json").read_bytes())
        new = json.loads((ROOT / "backend/openapi_phase16.json").read_bytes())
        self.assertEqual(new["paths"].keys() - old["paths"].keys(), {"/api/v1/wallet/diagnosis"})
        for name, path in old["paths"].items():
            self.assertEqual(new["paths"][name], path, name)
        for name, schema in old["components"]["schemas"].items():
            self.assertEqual(new["components"]["schemas"][name], schema, name)


if __name__ == "__main__":
    unittest.main()
