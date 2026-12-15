"""Запросы к Telegram Bot API."""
import json
import time
import urllib.error
import urllib.request


class ApiError(Exception):
    def __init__(self, code, description, retry_after=0):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token, sleep=time.sleep):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._sleep = sleep

    def call(self, method, **params):
        try:
            return self._request(method, params)
        except ApiError as e:
            # Один повтор после flood-wait, если ждать недолго
            if e.code != 429 or e.retry_after > 10:
                raise
            self._sleep(e.retry_after or 1)
            return self._request(method, params)

    def _request(self, method, params):
        request = urllib.request.Request(
            self._base + method,
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)["result"]
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
            except ValueError:
                body = {}
            raise ApiError(
                e.code,
                body.get("description", e.reason),
                body.get("parameters", {}).get("retry_after", 0),
            ) from None
