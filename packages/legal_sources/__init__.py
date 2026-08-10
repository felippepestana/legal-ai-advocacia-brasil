"""Clientes para fontes jurídicas públicas (DataJud, STF, Senado/LexML, jurisprudência)."""

from legal_sources.aggregator import search_external_sources
from legal_sources.ranking import rerank_hits
from legal_sources.stf import search_stf

__all__ = ["search_external_sources", "search_stf", "rerank_hits"]
