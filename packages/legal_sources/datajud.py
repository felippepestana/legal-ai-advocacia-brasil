"""Conector para a API pública DataJud (CNJ).

Consulta processuais, movimentações e metadados de processos em
todos os tribunais integrados ao DataJud.

Features:
- Retry com backoff exponencial
- Rate limit handling (429)
- Timeout configurável
- Falha parcial por tribunal não derruba a consulta inteira
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from legal_sources.base import SearchHit

logger = logging.getLogger(__name__)

DATAJUD_BASE = "https://api-publica.datajud.cnj.jus.br"
DEFAULT_API_KEY = (
    "cDZHYzlZa0JadVREZDJCendQbXY6SkJlTzNjLV9TRENyQk1RdnFKZGRQdw=="
)

# Tribunais mais usados em advocacia cível/trabalhista
TRIBUNAL_ALIASES: dict[str, str] = {
    "stj": "stj",
    "stf": "stf",
    "tst": "tst",
    "tjsp": "tjsp",
    "tjrj": "tjrj",
    "tjmg": "tjmg",
    "tjrs": "tjrs",
    "tjpr": "tjpr",
    "trf1": "trf1",
    "trf2": "trf2",
    "trf3": "trf3",
    "trf4": "trf4",
    "trf5": "trf5",
    "trf6": "trf6",
    "trt2": "trt2",
    "trt15": "trt15",
}

DEFAULT_TRIBUNALS = ("stj", "stf", "tjsp")


def _api_key() -> str:
    return os.environ.get("DATAJUD_API_KEY", DEFAULT_API_KEY).strip()


def _timeout() -> int:
    try:
        return max(5, int(os.environ.get("DATAJUD_TIMEOUT_SECONDS", "25")))
    except ValueError:
        return 25


def _build_session() -> requests.Session:
    """Sessão HTTP com retry e backoff exponencial."""
    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.7,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _build_query(text: str) -> dict[str, Any]:
    terms = [t for t in re.findall(r"\w+", text.lower()) if len(t) > 2][:8]
    if not terms:
        return {"match_all": {}}
    return {
        "bool": {
            "should": [
                {"match": {"classe.nome": {"query": text, "boost": 2}}},
                {"match": {"movimentos.nome": text}},
                *[{"match": {"assuntos.nome": term}} for term in terms[:4]],
            ],
            "minimum_should_match": 1,
        }
    }


def _parse_date(value: str | None) -> Any:
    if not value:
        return None
    try:
        from datetime import datetime

        clean = value.replace("Z", "+00:00")
        if len(clean) >= 10 and clean[4] == "-":
            return datetime.fromisoformat(clean[:19])
        if len(value) >= 8 and value.isdigit():
            return datetime.strptime(value[:8], "%Y%m%d")
    except (ValueError, TypeError):
        return None
    return None


def _hit_from_source(hit: dict[str, Any], tribunal: str, query_terms: list[str]) -> SearchHit | None:
    src = hit.get("_source") or {}
    numero = src.get("numeroProcesso") or hit.get("_id", "")
    classe = (src.get("classe") or {}).get("nome", "Processo")
    tribunal_nome = src.get("tribunal") or tribunal.upper()
    movimentos = src.get("movimentos") or []
    ultimo = movimentos[-1] if movimentos else {}
    mov_nome = ultimo.get("nome", "")
    orgao = (ultimo.get("orgaoJulgador") or {}).get("nome", "")

    content_parts = [
        f"Classe: {classe}.",
        f"Tribunal: {tribunal_nome}.",
    ]
    if mov_nome:
        content_parts.append(f"Última movimentação: {mov_nome}.")
    if orgao:
        content_parts.append(f"Órgão: {orgao}.")
    assuntos = src.get("assuntos") or []
    assunto_nomes = []
    if assuntos:
        nomes = [a.get("nome") for a in assuntos[:5] if a.get("nome")]
        if nomes:
            content_parts.append("Assuntos: " + "; ".join(nomes) + ".")
            assunto_nomes = [n.lower() for n in nomes]

    # Relevância melhorada: score do Elasticsearch + match nos assuntos
    score = float(hit.get("_score") or 0)
    base_relevance = min(1.0, 0.35 + score * 0.05) if score else 0.55

    # Bônus por match direto nos assuntos com os termos da query
    assunto_bonus = 0.0
    for term in query_terms:
        for assunto in assunto_nomes:
            if term in assunto:
                assunto_bonus += 0.05
    base_relevance = min(1.0, base_relevance + assunto_bonus)

    # Bônus por recência (movimentações recentes)
    data_atualizacao = src.get("dataHoraUltimaAtualizacao")
    if data_atualizacao:
        parsed_date = _parse_date(data_atualizacao)
        if parsed_date:
            from datetime import datetime, timezone
            age_days = (datetime.now(timezone.utc) - parsed_date.replace(tzinfo=timezone.utc)).days
            if age_days < 90:
                base_relevance = min(1.0, base_relevance + 0.05)

    return SearchHit(
        id=f"datajud_{tribunal}_{numero}",
        title=f"{classe} — {numero}",
        content=" ".join(content_parts),
        source=f"DataJud ({tribunal_nome})",
        provider="datajud",
        court=tribunal_nome,
        date=_parse_date(src.get("dataAjuizamento") or data_atualizacao),
        url="https://www.cnj.jus.br/sistemas/datajud/",
        relevance_score=base_relevance,
        metadata={
            "numero_processo": numero,
            "grau": src.get("grau"),
            "datajud_index": hit.get("_index"),
            "assuntos": assunto_nomes[:5],
        },
    )


def search_datajud(
    query: str,
    *,
    tribunals: list[str] | None = None,
    size_per_tribunal: int = 5,
    timeout: int | None = None,
) -> tuple[list[SearchHit], list[str]]:
    """Consulta API pública DataJud (CNJ). Retorna hits e avisos.

    Falha parcial: se um tribunal falha, os outros continuam.
    Rate limit: respeita Retry-After e faz backoff.
    """
    warnings: list[str] = []
    hits: list[SearchHit] = []

    effective_timeout = timeout or _timeout()
    query_terms = [t.lower() for t in re.findall(r"\w+", query.lower()) if len(t) > 2][:8]

    raw_tribunals = tribunals or list(DEFAULT_TRIBUNALS)
    resolved: list[str] = []
    for t in raw_tribunals:
        key = t.lower().replace("api_publica_", "").strip()
        alias = TRIBUNAL_ALIASES.get(key, key)
        if alias:
            resolved.append(alias)

    if not resolved:
        resolved = list(DEFAULT_TRIBUNALS)

    session = _build_session()
    headers = {
        "Authorization": f"APIKey {_api_key()}",
        "Content-Type": "application/json",
    }
    body = {"size": size_per_tribunal, "query": _build_query(query)}

    rate_limited = False

    for tribunal in resolved:
        if rate_limited:
            warnings.append(f"DataJud {tribunal.upper()}: ignorado (rate limit anterior).")
            continue

        url = f"{DATAJUD_BASE}/api_publica_{tribunal}/_search"
        try:
            response = session.post(url, headers=headers, json=body, timeout=effective_timeout)

            if response.status_code == 429:
                wait = int(response.headers.get("Retry-After", "5"))
                warnings.append(f"DataJud: rate limit atingido. Aguardando {wait}s.")
                time.sleep(min(wait, 10))
                # Tenta novamente uma vez
                response = session.post(url, headers=headers, json=body, timeout=effective_timeout)
                if response.status_code == 429:
                    rate_limited = True
                    warnings.append("DataJud: rate limit persistente, abortando tribunais restantes.")
                    continue

            if response.status_code == 401:
                warnings.append("DataJud: chave API inválida ou expirada.")
                break
            if response.status_code >= 400:
                warnings.append(f"DataJud {tribunal.upper()}: HTTP {response.status_code}")
                continue

            data = response.json()
            for hit in data.get("hits", {}).get("hits", []):
                parsed = _hit_from_source(hit, tribunal, query_terms)
                if parsed:
                    hits.append(parsed)

        except requests.exceptions.Timeout:
            logger.warning("DataJud %s: timeout (%ds)", tribunal, effective_timeout)
            warnings.append(f"DataJud {tribunal.upper()}: timeout ({effective_timeout}s)")
            continue
        except requests.RequestException as exc:
            logger.warning("DataJud %s: %s", tribunal, exc)
            warnings.append(f"DataJud {tribunal.upper()}: indisponível ({exc.__class__.__name__})")
            continue

    return hits, warnings
