"""Agregador de fontes jurídicas externas com ranking ponderado.

Orquestra conectores (DataJud, STF, Jurisprudências.ai, LexML, Senado)
e aplica ranking contextual nos resultados consolidados.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from legal_sources.base import SearchHit
from legal_sources.datajud import search_datajud
from legal_sources.jurisprudencias import search_jurisprudencias
from legal_sources.lexml import search_lexml_sru
from legal_sources.ranking import rerank_hits
from legal_sources.senado_legislacao import search_senado_legislacao
from legal_sources.stf import search_stf

logger = logging.getLogger(__name__)

_DATAJUD_TYPES = ("jurisprudencia", "mista", "casos", "precedentes")
_STF_TYPES = ("jurisprudencia", "mista", "precedentes", "constitucional")
_JURISPRUDENCIAS_TYPES = ("jurisprudencia", "mista", "precedentes")
_LEGISLATION_TYPES = ("legislacao", "mista")


def _dedupe_hits(hits: list[SearchHit]) -> list[SearchHit]:
    seen: set[str] = set()
    unique: list[SearchHit] = []
    for hit in hits:
        key = hit.id or hit.title
        if key in seen:
            continue
        seen.add(key)
        unique.append(hit)
    return unique


def _serialize_for_cache(payload: dict[str, Any]) -> dict[str, Any]:
    hits = payload.get("hits", [])
    return {
        **payload,
        "hits": [h.to_dict() if isinstance(h, SearchHit) else h for h in hits],
    }


def _hit_from_dict(raw: dict[str, Any]) -> SearchHit:
    date = None
    if raw.get("date"):
        try:
            date = datetime.fromisoformat(str(raw["date"]))
        except ValueError:
            date = None
    meta = dict(raw.get("metadata") or {})
    provider = meta.pop("provider", raw.get("source", ""))
    return SearchHit(
        id=str(raw.get("id", "")),
        title=str(raw.get("title", "")),
        content=str(raw.get("content", "")),
        source=str(raw.get("source", "")),
        provider=str(provider),
        court=raw.get("court"),
        date=date,
        url=raw.get("url"),
        relevance_score=float(raw.get("relevance_score", 0.5)),
        metadata=meta,
    )


def _deserialize_cached(payload: dict[str, Any]) -> dict[str, Any]:
    hits_raw = payload.get("hits", [])
    hits = [_hit_from_dict(h) if isinstance(h, dict) else h for h in hits_raw]
    return {**payload, "hits": hits}


def _requested_sources(
    search_type: str,
    *,
    use_datajud: bool,
    use_stf: bool,
    use_legislation: bool,
    use_jurisprudencias: bool,
) -> list[str]:
    requested: list[str] = []

    if search_type in _DATAJUD_TYPES and use_datajud:
        requested.append("datajud")

    if search_type in _STF_TYPES and use_stf:
        requested.append("stf")

    if search_type in _JURISPRUDENCIAS_TYPES and use_jurisprudencias:
        requested.append("jurisprudencias")

    if search_type in _LEGISLATION_TYPES and use_legislation:
        requested.extend(["lexml", "senado_legislacao"])

    return requested


def search_external_sources(
    query: str,
    search_type: str = "mista",
    *,
    tribunals: list[str] | None = None,
    use_datajud: bool = True,
    use_stf: bool = True,
    use_legislation: bool = True,
    use_jurisprudencias: bool = True,
    explain_ranking: bool = False,
) -> dict[str, Any]:
    """Agrega fontes públicas conforme o tipo de pesquisa.

    Args:
        query: Consulta textual.
        search_type: Tipo de pesquisa (mista, jurisprudencia, legislacao, etc).
        tribunals: Tribunais específicos a consultar.
        use_datajud: Incluir DataJud (metadados processuais).
        use_stf: Incluir STF (jurisprudência direta com ementas).
        use_legislation: Incluir LexML + Senado (legislação).
        use_jurisprudencias: Incluir Jurisprudências.ai (acórdãos full-text).
        explain_ranking: Se True, inclui explicação do ranking nos metadados.

    Returns:
        Dict com hits, warnings, providers_used, cache_hit.
    """
    from legal_sources.cache import get_cached, make_cache_key, set_cached

    st = search_type.lower()
    requested_sources = _requested_sources(
        st,
        use_datajud=use_datajud,
        use_stf=use_stf,
        use_legislation=use_legislation,
        use_jurisprudencias=use_jurisprudencias,
    )
    cache_key = make_cache_key(
        query,
        search_type,
        tribunals,
        use_datajud=use_datajud,
        use_legislation=use_legislation,
        use_jurisprudencias=use_jurisprudencias,
    )
    cached = get_cached(
        cache_key,
        search_type=search_type,
        sources=requested_sources,
    )
    if cached is not None:
        return _deserialize_cached(cached)

    all_hits: list[SearchHit] = []
    warnings: list[str] = []
    providers_used: list[str] = []

    # === STF (direto, com ementas completas) ===
    if st in _STF_TYPES and use_stf:
        stf_hits, stf_warn = search_stf(query)
        all_hits.extend(stf_hits)
        warnings.extend(stf_warn)
        if stf_hits:
            providers_used.append("stf")

    # === DataJud (metadados processuais em múltiplos tribunais) ===
    if st in _DATAJUD_TYPES and use_datajud:
        dj_hits, dj_warn = search_datajud(query, tribunals=tribunals)
        all_hits.extend(dj_hits)
        warnings.extend(dj_warn)
        if dj_hits:
            providers_used.append("datajud")

    # === Jurisprudências.ai (acórdãos com texto integral) ===
    if st in _JURISPRUDENCIAS_TYPES and use_jurisprudencias:
        courts = tribunals or ["stj"]
        j_hits, j_warn = search_jurisprudencias(query, courts=courts)
        all_hits.extend(j_hits)
        warnings.extend(j_warn)
        if j_hits:
            providers_used.append("jurisprudencias")

    # === Legislação (LexML + Senado) ===
    if st in _LEGISLATION_TYPES and use_legislation:
        lexml_hits, lexml_warn = search_lexml_sru(query)
        warnings.extend(lexml_warn)
        if lexml_hits:
            all_hits.extend(lexml_hits)
            providers_used.append("lexml")

        sen_hits, sen_warn = search_senado_legislacao(query)
        all_hits.extend(sen_hits)
        warnings.extend(sen_warn)
        if sen_hits:
            providers_used.append("senado_legislacao")

    # === Deduplicar e Ranquear ===
    all_hits = _dedupe_hits(all_hits)
    all_hits = rerank_hits(all_hits, explain=explain_ranking)

    result = {
        "hits": all_hits,
        "warnings": warnings,
        "providers_used": providers_used,
        "cache_hit": False,
    }
    set_cached(
        cache_key,
        _serialize_for_cache(result),
        search_type=search_type,
        sources=requested_sources,
    )
    return result
