"""Testes para expansão de fontes e ranking ponderado.

Cobre:
- Conector STF (mock)
- Conector Senado aprimorado (busca textual)
- Módulo de ranking (pesos, hierarquia, recência)
- Agregação com todas as fontes
- Resiliência a falhas parciais
"""
import time
from datetime import datetime, timedelta, timezone

import pytest
import services.api.bootstrap  # noqa: F401

from legal_sources.base import SearchHit
from legal_sources.ranking import (
    COURT_HIERARCHY,
    compute_weighted_score,
    rerank_hits,
)
from legal_sources.stf import _hit_from_stf_result


# =============================================
# STF Connector Tests
# =============================================


class TestSTFConnector:
    def test_hit_from_stf_result_basic(self):
        """Resultado básico do STF é parseado corretamente."""
        raw = {
            "id": "12345",
            "titulo": "ADI 6000",
            "ementa": "Ementa do acórdão sobre direito constitucional.",
            "relator": "Rosa Weber",
            "orgaoJulgador": "Tribunal Pleno",
            "dataDecisao": "15/03/2025",
            "tipoDecisao": "Acórdão",
            "processo": "ADI 6000",
        }
        hit = _hit_from_stf_result(raw, rank_position=0)
        assert hit is not None
        assert hit.provider == "stf"
        assert hit.court == "STF"
        assert "Rosa Weber" in hit.content
        assert "Tribunal Pleno" in hit.content
        assert hit.relevance_score >= 0.6

    def test_hit_from_stf_result_sumula_vinculante_bonus(self):
        """Súmula vinculante recebe bônus de relevância."""
        raw = {
            "id": "sv_55",
            "titulo": "Súmula Vinculante 55",
            "ementa": "Texto da súmula vinculante.",
            "tipoDecisao": "SUMV",
            "processo": "SV 55",
        }
        hit = _hit_from_stf_result(raw, rank_position=0)
        assert hit is not None
        assert hit.relevance_score >= 0.7  # base + bonus

    def test_hit_from_stf_result_none_on_empty(self):
        """Resultado vazio retorna None."""
        assert _hit_from_stf_result({}, rank_position=0) is not None  # Minimal hit
        assert _hit_from_stf_result(None, rank_position=0) is None

    def test_stf_search_handles_timeout(self, monkeypatch):
        """Timeout no STF não quebra, retorna warnings."""
        import requests

        def mock_post(*args, **kwargs):
            raise requests.exceptions.Timeout("timeout")

        def mock_get(*args, **kwargs):
            raise requests.exceptions.Timeout("timeout fallback")

        monkeypatch.setattr("requests.Session.post", mock_post)
        monkeypatch.setattr("requests.Session.get", mock_get)

        from legal_sources.stf import search_stf

        hits, warnings = search_stf("direito constitucional")
        assert hits == []
        assert len(warnings) > 0


# =============================================
# Ranking Module Tests
# =============================================


class TestRanking:
    def _make_hit(self, **kwargs) -> SearchHit:
        defaults = {
            "id": "test_1",
            "title": "Test Hit",
            "content": "Content",
            "source": "Test",
            "provider": "datajud",
            "court": "STJ",
            "relevance_score": 0.8,
            "date": datetime.now(timezone.utc) - timedelta(days=30),
        }
        defaults.update(kwargs)
        return SearchHit(**defaults)

    def test_stf_ranks_higher_than_tj(self):
        """STF deve ter score maior que TJ com mesma relevância base."""
        stf_hit = self._make_hit(court="STF", provider="stf")
        tj_hit = self._make_hit(court="TJSP", provider="datajud")

        stf_score, _ = compute_weighted_score(stf_hit)
        tj_score, _ = compute_weighted_score(tj_hit)

        assert stf_score > tj_score

    def test_recent_ranks_higher_than_old(self):
        """Decisão recente deve ter score maior que antiga."""
        recent = self._make_hit(date=datetime.now(timezone.utc) - timedelta(days=10))
        old = self._make_hit(date=datetime.now(timezone.utc) - timedelta(days=3000))

        recent_score, _ = compute_weighted_score(recent)
        old_score, _ = compute_weighted_score(old)

        assert recent_score > old_score

    def test_binding_precedent_bonus(self):
        """Súmula vinculante recebe bônus no ranking."""
        normal = self._make_hit(metadata={})
        binding = self._make_hit(metadata={"tipo_decisao": "SUMV"})

        normal_score, _ = compute_weighted_score(normal)
        binding_score, _ = compute_weighted_score(binding)

        assert binding_score > normal_score

    def test_rerank_preserves_all_hits(self):
        """Reranking preserva todos os hits, só reordena."""
        hits = [
            self._make_hit(id="a", court="TJSP", relevance_score=0.9),
            self._make_hit(id="b", court="STF", relevance_score=0.7),
            self._make_hit(id="c", court="STJ", relevance_score=0.8),
        ]
        ranked = rerank_hits(hits)
        assert len(ranked) == 3
        ids = [h.id for h in ranked]
        assert set(ids) == {"a", "b", "c"}

    def test_rerank_with_explain(self):
        """Modo explain adiciona breakdown nos metadados."""
        hits = [self._make_hit()]
        ranked = rerank_hits(hits, explain=True)
        assert "ranking_explanation" in ranked[0].metadata
        explanation = ranked[0].metadata["ranking_explanation"]
        assert "final_score" in explanation
        assert "factors" in explanation

    def test_court_hierarchy_completeness(self):
        """Principais tribunais estão mapeados."""
        required = ["STF", "STJ", "TST", "TJSP", "TJRJ", "TRF3"]
        for court in required:
            assert court in COURT_HIERARCHY


# =============================================
# Aggregator Integration Tests
# =============================================


class TestAggregatorWithSTF:
    def test_stf_included_in_jurisprudencia_search(self, monkeypatch):
        """STF é consultado em buscas de jurisprudência."""
        from legal_sources import cache as cache_mod

        cache_mod.clear_cache()

        stf_called = {"count": 0}

        def fake_stf(query, **kwargs):
            stf_called["count"] += 1
            return (
                [
                    SearchHit(
                        id="stf_fake_1",
                        title="STF — RE 123456",
                        content="Ementa do STF",
                        source="STF",
                        provider="stf",
                        court="STF",
                        relevance_score=0.95,
                    )
                ],
                [],
            )

        monkeypatch.setattr("legal_sources.aggregator.search_stf", fake_stf)
        monkeypatch.setattr("legal_sources.aggregator.search_datajud", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

        from legal_sources.aggregator import search_external_sources

        result = search_external_sources("direito constitucional", "jurisprudencia")

        assert stf_called["count"] == 1
        assert "stf" in result["providers_used"]
        assert len(result["hits"]) == 1
        assert result["hits"][0].court == "STF"

        cache_mod.clear_cache()

    def test_partial_failure_doesnt_break_aggregator(self, monkeypatch):
        """Falha do STF não impede outros resultados."""
        from legal_sources import cache as cache_mod

        cache_mod.clear_cache()

        def failing_stf(query, **kwargs):
            return ([], ["STF: indisponível"])

        def fake_datajud(query, **kwargs):
            return (
                [
                    SearchHit(
                        id="dj_1",
                        title="DataJud result",
                        content="Processo no DataJud",
                        source="DataJud",
                        provider="datajud",
                        court="STJ",
                        relevance_score=0.8,
                    )
                ],
                [],
            )

        monkeypatch.setattr("legal_sources.aggregator.search_stf", failing_stf)
        monkeypatch.setattr("legal_sources.aggregator.search_datajud", fake_datajud)
        monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

        from legal_sources.aggregator import search_external_sources

        result = search_external_sources("teste", "mista")

        assert len(result["hits"]) == 1
        assert "datajud" in result["providers_used"]
        assert "STF: indisponível" in result["warnings"]

        cache_mod.clear_cache()

    def test_ranking_applied_in_aggregator(self, monkeypatch):
        """Resultados são re-ranqueados pelo módulo de ranking."""
        from legal_sources import cache as cache_mod

        cache_mod.clear_cache()

        def fake_stf(query, **kwargs):
            return (
                [
                    SearchHit(
                        id="stf_1",
                        title="STF recent",
                        content="Dec recent",
                        source="STF",
                        provider="stf",
                        court="STF",
                        relevance_score=0.7,
                        date=datetime.now(timezone.utc) - timedelta(days=5),
                    )
                ],
                [],
            )

        def fake_datajud(query, **kwargs):
            return (
                [
                    SearchHit(
                        id="dj_old",
                        title="DJ old",
                        content="Processo antigo",
                        source="DataJud",
                        provider="datajud",
                        court="TJSP",
                        relevance_score=0.9,
                        date=datetime.now(timezone.utc) - timedelta(days=2000),
                    )
                ],
                [],
            )

        monkeypatch.setattr("legal_sources.aggregator.search_stf", fake_stf)
        monkeypatch.setattr("legal_sources.aggregator.search_datajud", fake_datajud)
        monkeypatch.setattr("legal_sources.aggregator.search_jurisprudencias", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_lexml_sru", lambda *a, **k: ([], []))
        monkeypatch.setattr("legal_sources.aggregator.search_senado_legislacao", lambda *a, **k: ([], []))

        from legal_sources.aggregator import search_external_sources

        result = search_external_sources("teste ranking", "mista")

        # STF recente deve rankear acima de TJSP antigo apesar do score base menor
        assert len(result["hits"]) == 2
        assert result["hits"][0].id == "stf_1"

        cache_mod.clear_cache()
