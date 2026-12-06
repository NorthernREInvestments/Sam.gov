"""Concurrent download_policy persist must not raise FileNotFoundError."""

from __future__ import annotations

import threading
from pathlib import Path


def test_download_policy_persist_concurrent(tmp_path, monkeypatch):
    from m3.research import sam_download_policy as policy

    monkeypatch.setattr(policy, "_policy_path", lambda: tmp_path / "download_policy.json")
    policy._metrics.clear()
    policy._metrics.update({"day": "2099-01-01", "requests": 0, "fail_by_reason": {}})
    errors: list[BaseException] = []

    def _worker(n: int) -> None:
        try:
            for _ in range(40):
                policy.bump("list_requests", notice_id=f"n{n}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert (tmp_path / "download_policy.json").is_file()
    leftovers = list(tmp_path.glob("download_policy.*.tmp"))
    assert leftovers == [] or all(not p.exists() for p in leftovers)
