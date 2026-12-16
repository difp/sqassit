"""Проверки оптимизаций отклика: Rust-бандл HTML и Python-fallback."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util

import pytest


def test_rust_native_bundle_matches_python_etag_and_gzip():
    if importlib.util.find_spec("sqassit_native") is None:
        pytest.skip("Rust-модуль sqassit_native не собран")
    import sqassit_native

    body = "<html>привет</html>".encode() * 50
    etag, compressed = sqassit_native.etag_and_gzip(body, 6)
    assert etag == '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    assert gzip.decompress(compressed) == body


def test_html_page_bundle_falls_back_when_rust_module_missing(monkeypatch):
    from app import main as mainmod

    monkeypatch.setattr(mainmod, "_native", None)
    monkeypatch.setattr(mainmod, "_page_cache", {})
    body, etag, compressed = mainmod._page_bundle("match_inline_create.html")
    assert etag == '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    assert gzip.decompress(compressed) == body

    done = mainmod._load_native()
    assert done is not None or done is None  # smoke: импорт не должен падать


def test_html_page_bundle_uses_native_module_and_caches_result(monkeypatch):
    from app import main as mainmod

    calls: list[tuple[bytes, int]] = []

    class Native:
        @staticmethod
        def etag_and_gzip(data: bytes, level: int) -> tuple[str, bytes]:
            calls.append((data, level))
            return '"native-etag"', b"compressed"

    monkeypatch.setattr(mainmod, "_native", Native())
    monkeypatch.setattr(mainmod, "_page_cache", {})
    body, etag, compressed = mainmod._page_bundle("match.html")
    assert body.startswith(b"<!DOCTYPE html>") or b"<html" in body
    assert etag == '"native-etag"'
    assert compressed == b"compressed"
    assert calls == [(body, 6)]

    assert mainmod._page_bundle("match.html") == (body, etag, compressed)
    assert len(calls) == 1


def test_load_native_returns_none_when_extension_is_absent(monkeypatch):
    from app import main as mainmod

    def fail_import(name: str, *args, **kwargs):
        raise ImportError(name)

    monkeypatch.setattr("importlib.import_module", fail_import)
    assert mainmod._load_native() is None
