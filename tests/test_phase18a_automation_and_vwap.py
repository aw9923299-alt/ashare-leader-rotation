"""Phase 18A tests. Market and notification transports are injected."""
from contextlib import closing
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from secrets import token_hex

from scripts import probe_phase18_gateway as gateway
from scripts.run_phase5a_multi_shadow import forbid_http


class Offline(TestCase):
    def setUp(self):
        self.network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.network["attempts"], 0, "market_http_requests"))


class GatewayTests(Offline):
    def run_probe(self, *, drift=False, denied=False, echo=False):
        secret = token_hex(24)
        self.dispatches = 0

        def transport(request, **kwargs):
            self.dispatches += 1
            body = json.loads(request.data)
            self.assertEqual(body["token"], secret)
            api, params, fields = body["api_name"], body["params"], body["fields"].split(",")
            if denied and api == "fut_settle":
                raise HTTPError(request.full_url, 403, secret, None, None)
            values = dict.fromkeys(fields, 10)
            values.update(ts_code=params.get("ts_code"), trade_date=params.get("trade_date", gateway.DATE))
            rows = []
            if api == "fut_basic":
                exchange = next(key for key, value in gateway.EXCHANGES.items() if value == params["exchange"])
                rows = [dict(values, ts_code="AA2612." + exchange, exchange=params["exchange"],
                             list_date="20230101", delist_date="20261231")]
            elif api in gateway.FUTURES_FIELDS:
                rows = [dict(values, ts_code="AA2612." + exchange, mapping_ts_code="AA2612." + exchange)
                        for exchange in gateway.EXCHANGES]
            elif api == "stk_mins":
                rows = [dict(values, trade_time=gateway.FREEZE + " 09:35:00")]
            else:
                if drift and api == "daily" and params["ts_code"] == gateway.STOCKS[0]:
                    values["close"] = 10.01
                if echo and api == "daily" and params["ts_code"] == gateway.STOCKS[1]:
                    values["close"] = secret
                rows = [values]
            payload = {"code": 0, "data": {"fields": fields, "items": [[row[k] for k in fields] for row in rows]}}
            return BytesIO(json.dumps(payload).encode())

        symbols = (*gateway.STOCKS, *gateway.ETFS)
        baseline = {code: dict.fromkeys(("open", "high", "low", "close", "pre_close", "vol", "amount",
                                       "adj_factor", *gateway.INDICATORS[2:]), 10) for code in symbols}
        with patch("tushare_client.local_settings", return_value={"TUSHARE_HTTP_URL": "https://market.example/",
                                                                  "TUSHARE_TOKEN": secret}):
            result = gateway.probe(baseline, transport=transport, pause=lambda _: None)
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(result["market_http_requests"], 0)
        self.assertLessEqual(self.dispatches, 25)
        return result

    def test_gateway_same_source_and_six_exchange_samples(self):
        result = self.run_probe()
        self.assertTrue(result["daily_parity_ok"] and result["sidecar_etf_ok"] and result["stk_mins_ok"])
        self.assertEqual(result["futures_exchanges"], list(gateway.EXCHANGES))
        self.assertEqual(self.dispatches, 25)

    def test_drift_permission_error_and_echo_are_isolated(self):
        result = self.run_probe(drift=True, denied=True, echo=True)
        self.assertFalse(result["daily_parity_ok"])
        self.assertTrue(result["sidecar_etf_ok"])
        self.assertEqual(result["parity"][gateway.STOCKS[0]]["daily"]["mismatches"], ["close"])
        self.assertEqual(result["parity"][gateway.STOCKS[1]]["daily"]["reason"], "credential_in_response")
        for record in result["futures"].values():
            self.assertEqual(record["fut_settle"]["reason"], "permission_denied_403")
