"""Testes de cache de pesquisa externa."""

import time
from datetime import datetime, timedelta, timezone

import pytest
import services.api.bootstrap  # noqa: F401

from legal_sources import cache as cache_mod
from legal_sources.aggregator import search_external_sources


@pytest.fixture(autouse=True)
def clear_search_cache():
    cache_mod.clear_cache()
    yield
    cache_mod.clear_cache()


def test_external_search_cache_hit(monkeypatch):
    calls = {"count": 0}

    def fake_datajud(query, tribunals=None):
        calls["count"] += 1
        from legal_sources.base import SearchHit

        return (
            [
                SearchHit(
                    id="hit-1",
                    title="Acórdão teste",
                    content="Ementa de teste",
                    source="STJ",
                    provider="datajud",
                    relevance_score=0.9,
                )
            ],
            [],
        )

    monkeypatch.setenv("SEARCH_CACHE_ENABLED", "true")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS", "3600")
    monkeypatch.setattr("legal_sources.aggregator.search_datajud", fake_datajud)
    monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

    first = search_external_sources("danos morais", "jurisprudencia", tribunals=["stj"])
    second = search_external_sources("danos morais", "jurisprudencia", tribunals=["stj"])

    assert calls["count"] == 1
    assert first["cache_hit"] is False
    assert second["cache_hit"] is True
    assert len(second["hits"]) == 1


def test_cache_ttl_can_vary_by_type_and_source(monkeypatch):
    monkeypatch.delenv("SEARCH_CACHE_TTL_SECONDS_LEGISLACAO", raising=False)
    monkeypatch.delenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_LEXML", raising=False)
    monkeypatch.delenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_SENADO_LEGISLACAO", raising=False)
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS", "900")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_JURISPRUDENCIA", "120")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_DATAJUD", "180")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_LEXML", "1800")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_SENADO_LEGISLACAO", "300")

    assert cache_mod.cache_ttl_seconds("jurisprudencia") == 120
    assert cache_mod.cache_ttl_seconds("jurisprudencia", ["datajud"]) == 180
    assert cache_mod.cache_ttl_seconds("mista", ["lexml", "senado_legislacao"]) == 300
    assert cache_mod.cache_ttl_seconds("legislacao") == 900

    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_JURISPRUDENCIAS", "not-a-number")
    assert cache_mod.cache_ttl_seconds("jurisprudencia", ["jurisprudencias"]) == 120

    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_DATAJUD", "10")
    assert cache_mod.cache_ttl_seconds("jurisprudencia", ["datajud"]) == 60


def test_external_search_cache_invalidates_by_source_timestamp(monkeypatch):
    calls = {"count": 0}

    def fake_datajud(query, tribunals=None):
        calls["count"] += 1
        from legal_sources.base import SearchHit

        return (
            [
                SearchHit(
                    id="hit-2",
                    title="Acórdão invalidado",
                    content="Ementa invalidada",
                    source="STJ",
                    provider="datajud",
                    relevance_score=0.95,
                )
            ],
            [],
        )

    monkeypatch.setenv("SEARCH_CACHE_ENABLED", "true")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS", "3600")
    monkeypatch.setattr("legal_sources.aggregator.search_datajud", fake_datajud)
    monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

    first = search_external_sources("redis cache", "jurisprudencia", tribunals=["stj"])
    assert first["cache_hit"] is False

    stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    monkeypatch.setenv("SEARCH_CACHE_INVALIDATE_BEFORE_DATAJUD", stale_cutoff.isoformat())
    unaffected = search_external_sources("redis cache", "jurisprudencia", tribunals=["stj"])
    assert unaffected["cache_hit"] is True
    assert calls["count"] == 1

    cutoff = datetime.now(timezone.utc)
    monkeypatch.setenv("SEARCH_CACHE_INVALIDATE_BEFORE_DATAJUD", cutoff.isoformat())

    second = search_external_sources("redis cache", "jurisprudencia", tribunals=["stj"])

    assert calls["count"] == 2
    assert second["cache_hit"] is False
    assert len(second["hits"]) == 1


def test_legacy_cache_entry_is_rebuilt_when_source_metadata_is_required(monkeypatch):
    calls = {"count": 0}

    def fake_datajud(query, tribunals=None):
        calls["count"] += 1
        from legal_sources.base import SearchHit

        return (
            [
                SearchHit(
                    id="hit-legacy",
                    title="Acórdão legado",
                    content="Ementa legado",
                    source="STJ",
                    provider="datajud",
                    relevance_score=0.91,
                )
            ],
            [],
        )

    monkeypatch.setenv("SEARCH_CACHE_ENABLED", "true")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS", "3600")
    monkeypatch.setattr("legal_sources.aggregator.search_datajud", fake_datajud)
    monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
    monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

    cache_key = cache_mod.make_cache_key(
        "legado",
        "jurisprudencia",
        ["stj"],
        use_datajud=True,
        use_legislation=False,
        use_jurisprudencias=False,
    )
    cache_mod._MEMORY[cache_key] = (
        time.time(),
        {"hits": [], "warnings": [], "providers_used": ["datajud"], "cache_hit": False},
    )

    rebuilt = search_external_sources("legado", "jurisprudencia", tribunals=["stj"], use_jurisprudencias=False)
    cached = search_external_sources("legado", "jurisprudencia", tribunals=["stj"], use_jurisprudencias=False)

    assert calls["count"] == 1
    assert rebuilt["cache_hit"] is False
    assert cached["cache_hit"] is True
