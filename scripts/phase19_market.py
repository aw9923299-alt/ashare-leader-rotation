"""Shared market dispatch for the explicit Phase 19 worker commands."""

from urllib.request import build_opener

from tushare_client import NoRedirect, TushareClient, TushareError


class MarketDispatch:
    def __init__(self, root, *, transport=None, pause=None):
        self.requests = 0
        send = transport if transport is not None else build_opener(NoRedirect()).open

        def dispatch(request, **kwargs):
            self.requests += int(transport is None)
            return send(request, **kwargs)

        self.client = TushareClient(root, transport=dispatch, request_interval=2.0,
                                    **({"pause": pause} if pause is not None else {}))

    def fetch(self, api, params, fields):
        if not self.client.configured:
            raise TushareError("Phase 19 market configuration unavailable")
        try:
            rows = self.client._frame(api, params, fields, api, retry=False)["rows"]
        except (TushareError, OSError, ValueError):
            raise TushareError("Phase 19 market request unavailable") from None
        endpoint = self.client._url
        if any(isinstance(value, str) and endpoint in value for row in rows for value in row.values()):
            raise TushareError("Phase 19 rejected a private endpoint in market response")
        return rows
