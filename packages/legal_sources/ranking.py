"""Módulo de ranking ponderado para resultados de pesquisa jurídica.

Ajusta a relevância dos hits com base em:
- Hierarquia do tribunal (STF > STJ > TRFs > TJs)
- Recência da decisão
- Tipo de fonte (jurisprudência vs legislação vs doutrina)
- Vinculação do precedente
- Vigência da norma
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from legal_sources.base import SearchHit

logger = logging.getLogger(__name__)

# ============================
# Pesos configuráveis
# ============================

# Hierarquia judicial (quanto maior, mais peso)
COURT_HIERARCHY: dict[str, float] = {
    "STF": 1.0,
    "STJ": 0.92,
    "TST": 0.88,
    "TSE": 0.85,
    "STM": 0.80,
    "TRF1": 0.72,
    "TRF2": 0.72,
    "TRF3": 0.72,
    "TRF4": 0.72,
    "TRF5": 0.72,
    "TRF6": 0.72,
    "TRT2": 0.68,
    "TRT15": 0.68,
    "TJSP": 0.65,
    "TJRJ": 0.65,
    "TJMG": 0.65,
    "TJRS": 0.65,
    "TJPR": 0.65,
}
DEFAULT_COURT_WEIGHT = 0.55

# Pesos por provider
PROVIDER_WEIGHTS: dict[str, float] = {
    "stf": 1.0,
    "datajud": 0.85,
    "jurisprudencias": 0.90,
    "lexml": 0.80,
    "senado_legislacao": 0.82,
}
DEFAULT_PROVIDER_WEIGHT = 0.70

# Bônus para tipos vinculantes
BINDING_BONUS: dict[str, float] = {
    "Súmula Vinculante": 0.15,
    "SUMV": 0.15,
    "Repercussão Geral": 0.12,
    "REPG": 0.12,
    "Súmula": 0.08,
    "SUMU": 0.08,
    "Recurso Repetitivo": 0.10,
}

# Configuração de fatores
FACTOR_WEIGHTS = {
    "base_score": 0.40,
    "court_hierarchy": 0.20,
    "recency": 0.15,
    "provider_quality": 0.10,
    "binding": 0.15,
}


@dataclass
class RankingExplanation:
    """Explicação do score de ranking para debug/transparência."""
    base_score: float = 0.0
    court_factor: float = 0.0
    recency_factor: float = 0.0
    provider_factor: float = 0.0
    binding_factor: float = 0.0
    final_score: float = 0.0
    factors: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_score": round(self.final_score, 4),
            "factors": {
                "base_relevance": round(self.base_score, 4),
                "court_hierarchy": round(self.court_factor, 4),
                "recency": round(self.recency_factor, 4),
                "provider_quality": round(self.provider_factor, 4),
                "binding_precedent": round(self.binding_factor, 4),
            },
        }


def _recency_score(date: datetime | None) -> float:
    """Calcula score de recência (0.0 a 1.0).

    Decisões mais recentes recebem scores maiores.
    Decay exponencial: perde ~50% em 3 anos, ~75% em 6 anos.
    """
    if date is None:
        return 0.4  # score neutro para datas desconhecidas

    now = datetime.now(timezone.utc)
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)

    age_days = max(0, (now - date).days)

    if age_days <= 180:  # Últimos 6 meses
        return 1.0
    elif age_days <= 365:  # Último ano
        return 0.92
    elif age_days <= 730:  # 2 anos
        return 0.82
    elif age_days <= 1095:  # 3 anos
        return 0.70
    elif age_days <= 1825:  # 5 anos
        return 0.55
    elif age_days <= 3650:  # 10 anos
        return 0.35
    else:
        return 0.20


def _court_hierarchy_score(court: str | None) -> float:
    """Score baseado na hierarquia do tribunal."""
    if not court:
        return DEFAULT_COURT_WEIGHT
    normalized = court.upper().strip()
    return COURT_HIERARCHY.get(normalized, DEFAULT_COURT_WEIGHT)


def _provider_quality_score(provider: str) -> float:
    """Score baseado na qualidade/confiabilidade do provider."""
    return PROVIDER_WEIGHTS.get(provider.lower(), DEFAULT_PROVIDER_WEIGHT)


def _binding_bonus_score(hit: SearchHit) -> float:
    """Bônus para precedentes vinculantes."""
    tipo = hit.metadata.get("tipo_decisao") or ""
    bonus = BINDING_BONUS.get(tipo, 0.0)

    # Verifica se há marca de vinculante nos metadados
    if hit.metadata.get("binding") or hit.metadata.get("vinculante"):
        bonus = max(bonus, 0.10)

    return bonus


def compute_weighted_score(hit: SearchHit) -> tuple[float, RankingExplanation]:
    """Calcula score ponderado final para um hit.

    Returns:
        Tupla (score_final, explicação).
    """
    weights = FACTOR_WEIGHTS

    # Fatores individuais
    base = hit.relevance_score
    court = _court_hierarchy_score(hit.court)
    recency = _recency_score(hit.date)
    provider = _provider_quality_score(hit.provider)
    binding = _binding_bonus_score(hit)

    # Score ponderado
    weighted = (
        base * weights["base_score"]
        + court * weights["court_hierarchy"]
        + recency * weights["recency"]
        + provider * weights["provider_quality"]
        + binding * weights["binding"]
    )

    # Normaliza para [0, 1]
    final = min(1.0, max(0.0, weighted))

    explanation = RankingExplanation(
        base_score=base * weights["base_score"],
        court_factor=court * weights["court_hierarchy"],
        recency_factor=recency * weights["recency"],
        provider_factor=provider * weights["provider_quality"],
        binding_factor=binding * weights["binding"],
        final_score=final,
    )

    return final, explanation


def rerank_hits(
    hits: list[SearchHit],
    *,
    explain: bool = False,
) -> list[SearchHit]:
    """Re-ranqueia lista de hits aplicando pesos contextuais.

    Args:
        hits: Lista de SearchHit dos conectores.
        explain: Se True, adiciona campo 'ranking_explanation' nos metadata.

    Returns:
        Lista re-ordenada por score ponderado (desc).
    """
    scored: list[tuple[float, SearchHit, RankingExplanation]] = []

    for hit in hits:
        final_score, explanation = compute_weighted_score(hit)
        scored.append((final_score, hit, explanation))

    # Ordena por score desc (estável: preserva ordem em empates)
    scored.sort(key=lambda x: x[0], reverse=True)

    result: list[SearchHit] = []
    for final_score, hit, explanation in scored:
        hit.relevance_score = final_score
        if explain:
            hit.metadata["ranking_explanation"] = explanation.to_dict()
        result.append(hit)

    logger.debug(
        "Reranked %d hits. Top score: %.4f, Bottom: %.4f",
        len(result),
        result[0].relevance_score if result else 0,
        result[-1].relevance_score if result else 0,
    )

    return result
