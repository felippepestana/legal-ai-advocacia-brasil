from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MEMORY: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_CACHE_PREFIX = "searchcache:"
_DEFAULT_CACHE_TTL_SECONDS = 900


def cache_enabled() -> bool:
    return os.getenv("SEARCH_CACHE_ENABLED", "true").lower() not in ("0", "false", "no")


def _normalize_token(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9]+", "_", ascii_value).strip("_").upper()


def _parse_ttl(raw: str | None, *, env_name: str | None = None) -> int | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        return max(60, int(str(raw)))
    except ValueError:
        if env_name:
            logger.warning(
                "Valor inválido para %s: %r. Usando fallback de TTL.",
                env_name,
                raw,
            )
        return None


def cache_ttl_seconds(
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> int:
    source_ttls: list[int] = []

    for source in sources or []:
        normalized = _normalize_token(source)
        if not normalized:
            continue
        env_name = f"SEARCH_CACHE_TTL_SECONDS_SOURCE_{normalized}"
        ttl = _parse_ttl(os.getenv(env_name), env_name=env_name)
        if ttl is not None:
            source_ttls.append(ttl)

    if source_ttls:
        return min(source_ttls)

    candidates: list[str] = []
    if search_type:
        normalized_type = _normalize_token(search_type)
        if normalized_type:
            candidates.append(f"SEARCH_CACHE_TTL_SECONDS_{normalized_type}")
    candidates.append("SEARCH_CACHE_TTL_SECONDS")

    for env_name in candidates:
        ttl = _parse_ttl(os.getenv(env_name), env_name=env_name)
        if ttl is not None:
            return ttl

    return _DEFAULT_CACHE_TTL_SECONDS


def _cache_dir() -> Path | None:
    raw = os.getenv("SEARCH_CACHE_DIR", "").strip()
    if raw:
        return Path(raw)
    if os.getenv("SEARCH_CACHE_PERSIST", "false").lower() in ("1", "true", "yes"):
        from legal_core.paths import PROJECT_ROOT

        return PROJECT_ROOT / "data" / "search_cache"
    return None


def make_cache_key(
    query: str,
    search_type: str,
    tribunals: list[str] | None,
    *,
    use_datajud: bool,
    use_legislation: bool,
    use_jurisprudencias: bool,
) -> str:
    payload = {
        "query": query.strip().lower(),
        "search_type": search_type.lower(),
        "tribunals": sorted(tribunals or []),
        "use_datajud": use_datajud,
        "use_legislation": use_legislation,
        "use_jurisprudencias": use_jurisprudencias,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _storage_key(key: str) -> str:
    return f"{_CACHE_PREFIX}{key}"


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("Timestamp de cache inválido, ignorado: %r", raw)
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_envelope(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        return raw["payload"], meta
    return raw, {}


def _legacy_entry_requires_refresh(
    meta: dict[str, Any],
    *,
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> bool:
    return not meta and bool(search_type or sources)


def _build_envelope(
    payload: dict[str, Any],
    *,
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> dict[str, Any]:
    normalized_sources = sorted({str(source).lower() for source in sources or [] if source})
    ttl = cache_ttl_seconds(search_type, normalized_sources)
    return {
        "meta": {
            "version": 2,
            "stored_at": datetime.now(timezone.utc).isoformat(),
            "search_type": search_type.lower() if search_type else None,
            "sources": normalized_sources,
            "ttl_seconds": ttl,
        },
        "payload": payload,
    }


def _entry_ttl(meta: dict[str, Any]) -> int:
    stored_ttl = meta.get("ttl_seconds")
    ttl = _parse_ttl(str(stored_ttl) if stored_ttl is not None else None)
    if ttl is not None:
        return ttl
    search_type = meta.get("search_type") if isinstance(meta.get("search_type"), str) else None
    sources = meta.get("sources") if isinstance(meta.get("sources"), list) else None
    return cache_ttl_seconds(search_type, sources)


def _source_invalidation_cutoff(source: str) -> datetime | None:
    normalized = _normalize_token(source)
    return _parse_datetime(os.getenv(f"SEARCH_CACHE_INVALIDATE_BEFORE_{normalized}"))


def _stored_at(meta: dict[str, Any], stored_marker: float | None = None) -> datetime | None:
    stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)
    if stored_at is not None:
        return stored_at
    if stored_marker is not None:
        return datetime.fromtimestamp(stored_marker, tz=timezone.utc)
    return None


def _is_invalidated(meta: dict[str, Any]) -> bool:
    global_cutoff = _parse_datetime(os.getenv("SEARCH_CACHE_INVALIDATE_BEFORE"))
    stored_at = _stored_at(meta)

    if global_cutoff and (stored_at is None or stored_at < global_cutoff):
        return True

    for source in meta.get("sources") or []:
        cutoff = _source_invalidation_cutoff(str(source))
        if cutoff and (stored_at is None or stored_at < cutoff):
            return True

    return False


def _is_fresh(now: float, stored_marker: float, raw: dict[str, Any]) -> bool:
    _, meta = _read_envelope(raw)
    ttl = _entry_ttl(meta)
    stored_at = _stored_at(meta, stored_marker)
    if stored_at is not None:
        age = now - stored_at.timestamp()
    else:
        age = now - stored_marker
    return age < ttl


def _memory_max_entries() -> int:
    try:
        return max(1, int(os.getenv("SEARCH_CACHE_MEMORY_MAX_ENTRIES", "512")))
    except ValueError:
        logger.warning(
            "Valor inválido para SEARCH_CACHE_MEMORY_MAX_ENTRIES: %r. Usando 512.",
            os.getenv("SEARCH_CACHE_MEMORY_MAX_ENTRIES"),
        )
        return 512


def _memory_store(key: str, marker: float, raw: dict[str, Any]) -> None:
    _MEMORY.pop(key, None)
    _MEMORY[key] = (marker, raw)
    while len(_MEMORY) > _memory_max_entries():
        _MEMORY.popitem(last=False)


def _coerce_scan_key(full_key: Any) -> str:
    if isinstance(full_key, bytes):
        return full_key.decode("utf-8")
    return str(full_key)


def _redis_get(key: str) -> dict[str, Any] | None:
    from infra.redis import get_client

    client = get_client()
    if client is None:
        return None
    try:
        raw = client.get(_storage_key(key))
    except Exception as exc:
        logger.warning("Falha ao ler cache no Redis: %s", exc)
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _redis_set(key: str, payload: dict[str, Any], ttl: int) -> None:
    from infra.redis import get_client

    client = get_client()
    if client is None:
        return
    try:
        client.set(_storage_key(key), json.dumps(payload, ensure_ascii=False), ex=ttl)
    except Exception as exc:
        logger.warning("Falha ao gravar cache no Redis: %s", exc)


def _delete_cache_key(key: str) -> None:
    _MEMORY.pop(key, None)

    from infra.redis import get_client

    client = get_client()
    if client is not None:
        try:
            client.delete(_storage_key(key))
        except Exception as exc:
            logger.warning("Falha ao remover cache no Redis: %s", exc)

    cache_dir = _cache_dir()
    if cache_dir:
        path = cache_dir / f"{key}.json"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Não foi possível remover cache persistido: %s", path)


def get_cached(
    key: str,
    *,
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> dict[str, Any] | None:
    if not cache_enabled():
        return None

    now = time.time()

    redis_data = _redis_get(key)
    if redis_data is not None:
        payload, meta = _read_envelope(redis_data)
        if _legacy_entry_requires_refresh(meta, search_type=search_type, sources=sources):
            _delete_cache_key(key)
        elif _is_invalidated(meta):
            _delete_cache_key(key)
        else:
            _memory_store(key, now, redis_data)
            return {**payload, "cache_hit": True}

    entry = _MEMORY.get(key)
    if entry:
        payload, meta = _read_envelope(entry[1])
        if _legacy_entry_requires_refresh(meta, search_type=search_type, sources=sources):
            _delete_cache_key(key)
        elif _is_invalidated(meta):
            _delete_cache_key(key)
        elif _is_fresh(now, entry[0], entry[1]):
            _memory_store(key, entry[0], entry[1])
            return {**payload, "cache_hit": True}
        else:
            _MEMORY.pop(key, None)

    cache_dir = _cache_dir()
    if cache_dir:
        path = cache_dir / f"{key}.json"
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                payload, meta = _read_envelope(raw)
                stored_marker = path.stat().st_mtime
                if _legacy_entry_requires_refresh(meta, search_type=search_type, sources=sources):
                    _delete_cache_key(key)
                elif _is_invalidated(meta):
                    _delete_cache_key(key)
                elif _is_fresh(now, stored_marker, raw):
                    _memory_store(key, stored_marker, raw)
                    return {**payload, "cache_hit": True}
            except (json.JSONDecodeError, OSError) as exc:
                logger.debug("Cache inválido %s: %s", key, exc)

    return None


def set_cached(
    key: str,
    payload: dict[str, Any],
    *,
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> None:
    if not cache_enabled():
        return

    stored_payload = {k: v for k, v in payload.items() if k != "cache_hit"}
    envelope = _build_envelope(
        stored_payload,
        search_type=search_type,
        sources=sources,
    )
    now = time.time()
    ttl = _entry_ttl(envelope["meta"])
    _memory_store(key, now, envelope)

    _redis_set(key, envelope, ttl)

    cache_dir = _cache_dir()
    if cache_dir:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / f"{key}.json").write_text(
                json.dumps(envelope, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug("Não foi possível persistir cache: %s", exc)


def _matches_invalidation(
    meta: dict[str, Any],
    *,
    normalized_source: str | None,
    before_utc: datetime | None,
    stored_marker: float | None = None,
) -> bool:
    sources = [str(item).lower() for item in meta.get("sources") or []]
    stored_at = _stored_at(meta, stored_marker)

    source_match = normalized_source is None or normalized_source in sources
    if not source_match:
        return False

    if before_utc is None:
        return True

    if stored_at is None:
        return True

    return stored_at <= before_utc


def invalidate_cache(*, source: str | None = None, before: datetime | None = None) -> int:
    removed = 0
    keys_to_remove: set[str] = set()

    normalized_source = source.lower() if source else None
    before_utc = before.astimezone(timezone.utc) if before else None

    for key, (stored_marker, raw) in list(_MEMORY.items()):
        _, meta = _read_envelope(raw)
        if _matches_invalidation(
            meta,
            normalized_source=normalized_source,
            before_utc=before_utc,
            stored_marker=stored_marker,
        ):
            keys_to_remove.add(key)

    from infra.redis import get_client

    client = get_client()
    if client is not None:
        try:
            redis_keys = list(client.scan_iter(f"{_CACHE_PREFIX}*"))
        except Exception as exc:
            logger.warning("Falha ao listar chaves de cache no Redis: %s", exc)
            redis_keys = []

        for full_key in redis_keys:
            try:
                raw = client.get(full_key)
            except Exception as exc:
                logger.warning("Falha ao ler chave de cache no Redis: %s", exc)
                continue
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            _, meta = _read_envelope(parsed)
            if _matches_invalidation(
                meta,
                normalized_source=normalized_source,
                before_utc=before_utc,
            ):
                decoded_key = _coerce_scan_key(full_key)
                keys_to_remove.add(decoded_key.removeprefix(_CACHE_PREFIX))

    cache_dir = _cache_dir()
    if cache_dir and cache_dir.exists():
        for path in cache_dir.glob("*.json"):
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            _, meta = _read_envelope(parsed)
            try:
                stored_marker = path.stat().st_mtime
            except OSError:
                stored_marker = None
            if _matches_invalidation(
                meta,
                normalized_source=normalized_source,
                before_utc=before_utc,
                stored_marker=stored_marker,
            ):
                keys_to_remove.add(path.stem)

    for key in keys_to_remove:
        _delete_cache_key(key)
        removed += 1

    return removed


def clear_cache() -> None:
    """Usado em testes."""
    _MEMORY.clear()
    from infra.redis import get_client

    client = get_client()
    if client is not None:
        try:
            for key in client.scan_iter(f"{_CACHE_PREFIX}*"):
                client.delete(key)
        except Exception as exc:
            logger.warning("Falha ao limpar cache no Redis: %s", exc)


def cache_status() -> dict[str, Any]:
    from infra.redis import redis_status

    redis = redis_status()
    return {
        "enabled": cache_enabled(),
        "ttl_seconds": cache_ttl_seconds(),
        "backend": redis["backend"],
        "redis_connected": redis["connected"],
    }
