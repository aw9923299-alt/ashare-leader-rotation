"""Shared market dispatch for the explicit Phase 19 worker commands."""

import re
from time import sleep
from urllib.request import build_opener

from tushare_client import NoRedirect, TushareClient, TushareError


class MarketRequestError(TushareError):
    def __init__(self, api, error_type, **codes):
        self.diagnostic = dict(api=api, error_type=error_type, **codes)
        super().__init__(f"{api}: {error_type}" + "".join(f" {key}={code}" for key, code in codes.items()))


def request_failure(api, exc):
    """Read only the fixed messages produced by the shared transport."""
    message = str(exc)
    if match := re.fullmatch(re.escape(api) + r" 请求失败：HTTP ([1-5][0-9]{2})", message):
        status = int(match[1])
        return MarketRequestError(api, "HTTPError", http_status=status), status == 429 or status >= 500
    if match := re.fullmatch(re.escape(api) + r" 服务拒绝请求，代码 (-?[0-9]{1,10})", message):
        code = int(match[1])
        return MarketRequestError(api, "TushareError", provider_code=code), 500 <= code <= 599
    if message == f"{api} 请求失败：服务限流 429":
        return MarketRequestError(api, "TushareError", provider_code=429), True
    if message == f"{api} 请求失败：网络连接失败" or isinstance(exc, OSError) and not isinstance(exc, TushareError):
        return MarketRequestError(api, "NetworkError"), True
    return MarketRequestError(api, type(exc).__name__), False


class MarketDispatch:
    def __init__(self, root, *, transport=None, pause=None):
        self.requests = 0
        send = transport if transport is not None else build_opener(NoRedirect()).open

        def dispatch(request, **kwargs):
            self.requests += int(transport is None)
            return send(request, **kwargs)

        self.pause = sleep if pause is None else pause
        self.client = TushareClient(root, transport=dispatch, request_interval=2.0, pause=self.pause)

    def fetch(self, api, params, fields):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", api):
            raise ValueError("Invalid market API name")
        if not self.client.configured:
            raise MarketRequestError(api, "ConfigurationUnavailable")
        for delay in (2, 4, None):
            try:
                # Phase 19 owns the retry budget, including provider throttling.
                rows = self.client._frame(api, params, fields, api, retry=False)["rows"]
                break
            except (TushareError, OSError, ValueError) as exc:
                failure, transient = request_failure(api, exc)
            if not transient or delay is None:
                raise failure from None
            self.pause(delay)
        endpoint = self.client._url
        if any(isinstance(value, str) and endpoint in value for row in rows for value in row.values()):
            raise MarketRequestError(api, "PrivateEndpointInResponse")
        return rows
