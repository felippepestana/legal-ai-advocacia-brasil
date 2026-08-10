"""Conector para a API pública de jurisprudência do STF.

Busca acórdãos, decisões monocráticas e súmulas diretamente
na base do Supremo Tribunal Federal.

API docs: https://portal.stf.jus.br/
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from legal_sources.base import SearchHit

logger = logging.getLogger(__name__)

STF_BASE = "https://jurisprudencia.stf.jus.br/api/search/pesquisa"
STF_DETAIL_BASE = "https://jurisprudencia.stf.jus.br/api/search/document"

# Tipos de decisão do STF
DECISION_TYPES = {
    "acordao": "ACOR",
    "monocratica": "MONO",
    "sumula": "SUMU",
    "sumula_vinculante": "SUMV",
    "repercussao_geral": "REPG",
}

DEFAULT_DECISION_TYPES = ("ACOR", "SUMU", "SUMV")


def _build_session(timeout: int = 20) -> requests.Session:
    """Sessão HTTP com retry e backoff exponencial."""
    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _parse_date(value: str | None) -> datetime | None:
    """Parse de datas do STF (formatos variados)."""
    if not value:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value[:len("2024-01-01T00:00:00")].strip(), fmt)
        except (ValueError, TypeError):
            continue
    return None


def _hit_from_stf_result(item: dict[str, Any], rank_position: int) -> SearchHit | None:
    """Converte resultado da API STF em SearchHit normalizado."""
    if not item:
        return None

    # Campos principais
    doc_id = item.get("id") or item.get("docId") or ""
    titulo = item.get("titulo") or item.get("title") or ""
    ementa = item.get("ementa") or item.get("summary") or ""
    relator = item.get("relator") or item.get("ministro") or ""
    orgao = item.get("orgaoJulgador") or item.get("colegiado") or ""
    data_decisao = item.get("dataDecisao") or item.get("dataJulgamento") or ""
    tipo_decisao = item.get("tipoDecisao") or item.get("classe") or "Acórdão"
    numero_processo = item.get("processo") or item.get("numeroProcesso") or ""
    url_inteiro_teor = item.get("urlInteiroTeor") or item.get("linkInteiroTeor")

    # Monta título descritivo
    title_parts = ["STF"]
    if tipo_decisao:
        title_parts.append(tipo_decisao)
    if numero_processo:
        title_parts.append(numero_processo)
    elif titulo:
        title_parts.append(titulo[:80])
    display_title = " — ".join(title_parts)

    # Monta conteúdo
    content_parts = []
    if relator:
        content_parts.append(f"Relator(a): Min. {relator}.")
    if orgao:
        content_parts.append(f"Órgão julgador: {orgao}.")
    if ementa:
        content_parts.append(ementa[:2500])
    elif titulo:
        content_parts.append(titulo)

    content = " ".join(content_parts) or "Decisão do STF (sem ementa disponível)."

    # Relevância baseada na posição e tipo
    base_score = max(0.6, 1.0 - (rank_position * 0.04))
    type_bonus = 0.1 if tipo_decisao in ("Súmula Vinculante", "SUMV", "Repercussão Geral") else 0.0
    relevance = min(1.0, base_score + type_bonus)

    return SearchHit(
        id=f"stf_{doc_id or hash(content) % 10**8}",
        title=display_title,
        content=content,
        source="STF (Jurisprudência)",
        provider="stf",
        court="STF",
        date=_parse_date(data_decisao),
        url=url_inteiro_teor or f"https://jurisprudencia.stf.jus.br/pages/search/{doc_id}",
        relevance_score=relevance,
        metadata={
            "relator": relator,
            "orgao_julgador": orgao,
            "tipo_decisao": tipo_decisao,
            "numero_processo": numero_processo,
            "stf_doc_id": doc_id,
        },
    )


def search_stf(
    query: str,
    *,
    decision_types: tuple[str, ...] | None = None,
    max_results: int = 10,
    timeout: int = 25,
) -> tuple[list[SearchHit], list[str]]:
    """Consulta a API pública de jurisprudência do STF.

    Args:
        query: Termos de busca (texto livre, número de processo, tema).
        decision_types: Tipos de decisão a buscar (ACOR, MONO, SUMU, SUMV, REPG).
        max_results: Máximo de resultados por requisição.
        timeout: Timeout em segundos.

    Returns:
        Tupla (hits, warnings) no mesmo formato dos outros conectores.
    """
    warnings: list[str] = []
    hits: list[SearchHit] = []

    types = decision_types or DEFAULT_DECISION_TYPES
    session = _build_session(timeout)

    # Monta payload para a API do STF
    payload = {
        "pesquisa_livre": query,
        "tipos_decisao": list(types),
        "pagina": 1,
        "tamanho": min(max_results, 25),
    }

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "LegalAI-Platform/1.0 (pesquisa juridica)",
    }

    try:
        response = session.post(
            STF_BASE,
            json=payload,
            headers=headers,
            timeout=timeout,
        )

        if response.status_code == 429:
            wait = int(response.headers.get("Retry-After", "5"))
            warnings.append(f"STF: rate limit atingido, aguarde {wait}s.")
            time.sleep(min(wait, 10))
            response = session.post(STF_BASE, json=payload, headers=headers, timeout=timeout)

        if response.status_code >= 400:
            warnings.append(f"STF: HTTP {response.status_code}")
            # Fallback: tenta endpoint alternativo GET
            return _fallback_search(query, session, timeout, max_results)

        data = response.json()
        results = (
            data.get("resultado") or data.get("results") or data.get("items") or []
        )

        if isinstance(results, dict):
            results = results.get("items") or results.get("documentos") or []

        for idx, item in enumerate(results[:max_results]):
            hit = _hit_from_stf_result(item, idx)
            if hit:
                hits.append(hit)

    except requests.exceptions.Timeout:
        warnings.append("STF: timeout na consulta (API lenta).")
        return _fallback_search(query, session, timeout, max_results)
    except requests.RequestException as exc:
        logger.warning("STF connector: %s", exc)
        warnings.append(f"STF: indisponível ({exc.__class__.__name__})")

    if not hits and not warnings:
        warnings.append("STF: nenhum resultado encontrado.")

    return hits, warnings


def _fallback_search(
    query: str,
    session: requests.Session,
    timeout: int,
    max_results: int,
) -> tuple[list[SearchHit], list[str]]:
    """Fallback usando endpoint GET alternativo do STF."""
    warnings: list[str] = []
    hits: list[SearchHit] = []

    fallback_url = "https://jurisprudencia.stf.jus.br/api/search"
    params = {
        "q": query,
        "page": 1,
        "size": min(max_results, 15),
    }

    try:
        response = session.get(fallback_url, params=params, timeout=timeout)
        if response.status_code >= 400:
            warnings.append(f"STF fallback: HTTP {response.status_code}")
            return hits, warnings

        data = response.json()
        items = data if isinstance(data, list) else data.get("items") or data.get("hits") or []

        for idx, item in enumerate(items[:max_results]):
            hit = _hit_from_stf_result(item, idx)
            if hit:
                hits.append(hit)

    except requests.RequestException as exc:
        logger.warning("STF fallback: %s", exc)
        warnings.append(f"STF: totalmente indisponível ({exc.__class__.__name__})")

    return hits, warnings
