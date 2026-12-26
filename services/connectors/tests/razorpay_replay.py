"""Answers GET requests from the files in fixtures/razorpay/, page by page. Anything else is an error."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx

FOLDER = Path(__file__).parent / "fixtures" / "razorpay"
RECORDED = FOLDER / "recorded"  # real answers, from make record-razorpay
MANIFEST = json.loads((FOLDER / "manifest.json").read_text())


def items(name: str, folder: Path = FOLDER) -> list[dict[str, Any]]:
    return list(json.loads((folder / f"{name}.json").read_text())["items"])


class Replay(httpx.MockTransport):
    """`trouble` holds status codes or exceptions to answer with first, keyed by how many requests came before."""

    def __init__(self, trouble: dict[int, int | Exception] | None = None, folder: Path = FOLDER) -> None:
        super().__init__(self._answer)
        self.trouble = trouble or {}
        self.paths: list[str] = []
        self.data = {n: items(n, folder) for n in ("payments", "refunds", "settlements", "recon")}

    def _answer(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "the source must never write"
        n = len(self.paths)
        self.paths.append(f"{request.url.path}?{request.url.query.decode()}")
        if (bad := self.trouble.get(n)) is not None:
            if isinstance(bad, Exception):
                raise bad
            return httpx.Response(bad, headers={"Retry-After": "7"}, json={"error": {"description": "slow down"}})
        path, q = request.url.path.removeprefix("/v1/"), request.url.params
        parts = path.split("/")
        if path == "settlements/recon/combined":
            return self._page(self.data["recon"], q)
        if len(parts) == 3 and parts[2] == "refunds":
            return self._page([r for r in self.data["refunds"] if r["payment_id"] == parts[1]], q)
        if len(parts) == 2:
            found = next((x for x in self.data[parts[0]] if x["id"] == parts[1]), None)
            return httpx.Response(200, json=found) if found else httpx.Response(400, json={"error": {}})
        start, end = int(q.get("from", 0)), int(q.get("to", 1 << 40))
        return self._page([x for x in self.data[path] if start <= x["created_at"] <= end], q)

    @staticmethod
    def _page(rows: Iterable[dict[str, Any]], q: httpx.QueryParams) -> httpx.Response:
        skip, count = int(q.get("skip", 0)), int(q.get("count", 10))
        page = list(rows)[skip:skip + count]
        return httpx.Response(200, json={"entity": "collection", "count": len(page), "items": page})
