"""Testes de cache de pesquisa externa."""

from datetime import datetime, timedelta, timezone

import services.api.bootstrap  # noqa: F401

from legal_sources import cache as cache_mod
from legal_sources.aggregator import search_external_sources


def test_external_search_cache_hit(monkeypatch):
    cache_mod.clear_cache()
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
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS", "900")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_JURISPRUDENCIA", "120")
    monkeypatch.setenv("SEARCH_CACHE_TTL_SECONDS_SOURCE_DATAJUD", "180")

    assert cache_mod.cache_ttl_seconds("jurisprudencia") == 120
    assert cache_mod.cache_ttl_seconds("jurisprudencia", ["datajud"]) == 180
    assert cache_mod.cache_ttl_seconds("legislacao") == 900


def test_external_search_cache_invalidates_by_source_timestamp(monkeypatch):
    cache_mod.clear_cache()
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

    cutoff = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setenv("SEARCH_CACHE_INVALIDATE_BEFORE_DATAJUD", cutoff.isoformat())

    second = search_external_sources("redis cache", "jurisprudencia", tribunals=["stj"])

    assert calls["count"] == 2
    assert second["cache_hit"] is False
    assert len(second["hits"]) == 1
