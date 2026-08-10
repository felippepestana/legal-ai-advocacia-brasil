"""Conector para a API Dados Abertos do Senado (legislação federal).

Busca normas via número direto e também por texto/ementa,
incluindo projetos de lei em tramitação.

Features:
- Busca por número de norma (lei 8078/1990)
- Busca por texto/ementa quando não há número específico
- Retry com backoff exponencial
- Timeout configurável
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from legal_sources.base import SearchHit

logger = logging.getLogger(__name__)

SENADO_BASE = "https://legis.senado.leg.br/dadosabertos"
SENADO_NORMA_BASE = "https://normas.leg.br/api/normas"
HEADERS = {"Accept": "application/json"}

# Padrões: lei 8078, lei 8.078/90, decreto 9950/2019
LAW_PATTERN = re.compile(
    r"\b(lei|decreto|mp|medida\s+provis[oó]ria|emenda\s+constitucional|ec|lc|lei\s+complementar)\s*"
    r"[\s.nºº°]*(\d[\d.\s]*)(?:\s*/\s*(\d{2,4}))?",
    re.IGNORECASE,
)


def _timeout() -> int:
    try:
        return max(5, int(os.environ.get("SENADO_TIMEOUT_SECONDS", "20")))
    except ValueError:
        return 20


def _build_session() -> requests.Session:
    """Sessão HTTP com retry e backoff."""
    session = requests.Session()
    retry_strategy = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _normalize_number(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    return digits.lstrip("0") or digits


def _parse_law_queries(text: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for match in LAW_PATTERN.finditer(text):
        tipo = match.group(1).upper()
        tipo = "LEI" if "LEI" in tipo and "COMPLEMENTAR" not in tipo else tipo.split()[0][:3]
        if "MEDIDA" in match.group(1).upper():
            tipo = "MPV"
        if "EMENDA" in match.group(1).upper():
            tipo = "EC"
        if "COMPLEMENTAR" in match.group(1).upper():
            tipo = "LCP"
        numero = _normalize_number(match.group(2))
        ano = match.group(3)
        if ano and len(ano) == 2:
            ano = f"19{ano}" if int(ano) > 50 else f"20{ano}"
        params: dict[str, str] = {"sigla": tipo, "numero": numero}
        if ano:
            params["ano"] = ano
        found.append(params)
    return found


def _extract_documents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    docs = (payload.get("ListaDocumento") or {}).get("documentos") or {}
    documento = docs.get("documento")
    if not documento:
        return []
    if isinstance(documento, list):
        return documento
    return [documento]


def _hit_from_norma(doc: dict[str, Any]) -> SearchHit:
    ementa = doc.get("ementa") or doc.get("normaNome") or ""
    norma = doc.get("normaNome") or doc.get("norma") or "Norma federal"
    numero = doc.get("numero", "")
    tipo = doc.get("tipo") or ""
    data_assinatura = doc.get("dataassinatura") or doc.get("data") or ""
    situacao = doc.get("situacao") or doc.get("situacaoNorma") or ""

    # Relevância baseada na situação da norma
    relevance = 0.85
    if situacao and "vigente" in situacao.lower():
        relevance = 0.92
    elif situacao and "revogad" in situacao.lower():
        relevance = 0.60

    url = f"https://www.lexml.gov.br/urn/{doc.get('norma', '')}" if doc.get("norma") else "https://www.lexml.gov.br/"

    return SearchHit(
        id=f"senado_leg_{doc.get('id', norma)}",
        title=norma,
        content=ementa or f"Norma federal {norma} (sem ementa resumida na API).",
        source="Legislação federal (Senado / rede LexML)",
        provider="senado_legislacao",
        url=url,
        relevance_score=relevance,
        metadata={
            "apelido": doc.get("apelido"),
            "data_assinatura": data_assinatura,
            "tipo": tipo,
            "situacao": situacao,
            "vigente": "vigente" in (situacao or "").lower(),
        },
    )


def _search_by_number(
    law_queries: list[dict[str, str]],
    session: requests.Session,
    timeout: int,
) -> tuple[list[SearchHit], list[str]]:
    """Busca normas por número direto na API do Senado."""
    warnings: list[str] = []
    hits: list[SearchHit] = []

    for params in law_queries[:3]:
        try:
            response = session.get(
                f"{SENADO_BASE}/legislacao/lista",
                params=params,
                headers=HEADERS,
                timeout=timeout,
            )
            if not response.ok:
                warnings.append(f"Senado legislação: HTTP {response.status_code} para {params}")
                continue
            for doc in _extract_documents(response.json()):
                hits.append(_hit_from_norma(doc))
        except requests.RequestException as exc:
            logger.warning("Senado legislação (número): %s", exc)
            warnings.append(f"Senado legislação: indisponível ({exc.__class__.__name__})")

    return hits, warnings


def _search_by_text(
    query: str,
    session: requests.Session,
    timeout: int,
) -> tuple[list[SearchHit], list[str]]:
    """Busca normas por texto/ementa usando endpoint alternativo."""
    warnings: list[str] = []
    hits: list[SearchHit] = []

    # Endpoint de busca por termos no catálogo
    try:
        response = session.get(
            f"{SENADO_BASE}/legislacao/lista",
            params={"palavraChave": query[:120]},
            headers=HEADERS,
            timeout=timeout,
        )
        if response.ok:
            for doc in _extract_documents(response.json()):
                hits.append(_hit_from_norma(doc))
    except requests.RequestException as exc:
        logger.warning("Senado legislação (texto): %s", exc)
        warnings.append(f"Senado legislação: indisponível ({exc.__class__.__name__})")

    # Tenta também a API de normas.leg.br se disponível
    if not hits:
        try:
            response = session.get(
                SENADO_NORMA_BASE,
                params={"q": query[:80], "limite": 8},
                headers={"Accept": "application/json"},
                timeout=timeout,
            )
            if response.ok:
                data = response.json()
                items = data if isinstance(data, list) else data.get("normas") or data.get("items") or []
                for item in items[:8]:
                    if isinstance(item, dict):
                        hits.append(_hit_from_norma(item))
        except requests.RequestException:
            pass  # Fallback silencioso

    if not hits:
        warnings.append(
            "Legislação: nenhum resultado para busca textual. "
            "Tente informar número da norma (ex.: lei 8078/1990) para busca direta."
        )

    return hits, warnings


def _search_projetos_lei(
    query: str,
    session: requests.Session,
    timeout: int,
) -> tuple[list[SearchHit], list[str]]:
    """Busca projetos de lei em tramitação."""
    warnings: list[str] = []
    hits: list[SearchHit] = []

    try:
        response = session.get(
            f"{SENADO_BASE}/materia/pesquisa/lista",
            params={"palavraChave": query[:80]},
            headers=HEADERS,
            timeout=timeout,
        )
        if response.ok:
            data = response.json()
            materias = (
                (data.get("PesquisaBasicaMateria") or {})
                .get("Materias") or {}
            ).get("Materia") or []

            if isinstance(materias, dict):
                materias = [materias]

            for mat in materias[:5]:
                ident = mat.get("IdentificacaoMateria") or {}
                sigla = ident.get("SiglaSubtipoMateria", "")
                numero = ident.get("NumeroMateria", "")
                ano = ident.get("AnoMateria", "")
                ementa_mat = (mat.get("DadosBasicosMateria") or {}).get("EmentaMateria", "")

                title = f"{sigla} {numero}/{ano}" if sigla else f"Matéria {numero}/{ano}"

                hits.append(SearchHit(
                    id=f"senado_proj_{sigla}_{numero}_{ano}",
                    title=title,
                    content=ementa_mat or f"Projeto {title} em tramitação no Senado.",
                    source="Senado Federal (Projetos de Lei)",
                    provider="senado_legislacao",
                    url=f"https://www25.senado.leg.br/web/atividade/materias/-/materia/{ident.get('CodigoMateria', '')}",
                    relevance_score=0.70,
                    metadata={
                        "tipo": "projeto_lei",
                        "sigla": sigla,
                        "numero": numero,
                        "ano": ano,
                    },
                ))
    except requests.RequestException as exc:
        logger.debug("Senado projetos: %s", exc)

    return hits, warnings


def search_senado_legislacao(
    query: str,
    *,
    timeout: int | None = None,
    include_projetos: bool = True,
) -> tuple[list[SearchHit], list[str]]:
    """Pesquisa normas via API Dados Abertos do Senado.

    Busca por número direto quando detecta padrão (lei 8078/1990),
    senão faz busca textual por ementa/palavras-chave.
    Opcionalmente inclui projetos de lei em tramitação.
    """
    warnings: list[str] = []
    hits: list[SearchHit] = []
    effective_timeout = timeout or _timeout()
    session = _build_session()

    law_queries = _parse_law_queries(query)

    if law_queries:
        # Busca direta por número
        number_hits, number_warns = _search_by_number(law_queries, session, effective_timeout)
        hits.extend(number_hits)
        warnings.extend(number_warns)
    else:
        # Busca textual
        text_hits, text_warns = _search_by_text(query, session, effective_timeout)
        hits.extend(text_hits)
        warnings.extend(text_warns)

    # Busca projetos de lei (complementar)
    if include_projetos and len(hits) < 5:
        proj_hits, proj_warns = _search_projetos_lei(query, session, effective_timeout)
        hits.extend(proj_hits)
        warnings.extend(proj_warns)

    return hits, warnings
