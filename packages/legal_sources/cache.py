from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MEMORY: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_PREFIX = "searchcache:"


def cache_enabled() -> bool:
    return os.getenv("SEARCH_CACHE_ENABLED", "true").lower() not in ("0", "false", "no")


def _normalize_token(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9]+", "_", ascii_value).strip("_").upper()


def _parse_ttl(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return max(60, int(raw))
    except ValueError:
        return None


def cache_ttl_seconds(
    search_type: str | None = None,
    sources: list[str] | None = None,
) -> int:
    candidates: list[str] = []

    for source in sources or []:
        normalized = _normalize_token(source)
        if normalized:
            candidates.append(f"SEARCH_CACHE_TTL_SECONDS_SOURCE_{normalized}")

    if search_type:
        normalized_type = _normalize_token(search_type)
        if normalized_type:
            candidates.append(f"SEARCH_CACHE_TTL_SECONDS_{normalized_type}")

    candidates.append("SEARCH_CACHE_TTL_SECONDS")

    for env_name in candidates:
        ttl = _parse_ttl(os.getenv(env_name))
        if ttl is not None:
            return ttl

    return 900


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
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_envelope(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        return raw["payload"], meta
    return raw, {}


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
    search_type = meta.get("search_type") if isinstance(meta.get("search_type"), str) else None
    sources = meta.get("sources") if isinstance(meta.get("sources"), list) else None
    return cache_ttl_seconds(search_type, sources)


def _source_invalidation_cutoff(source: str) -> datetime | None:
    normalized = _normalize_token(source)
    return _parse_datetime(os.getenv(f"SEARCH_CACHE_INVALIDATE_BEFORE_{normalized}"))


def _is_invalidated(meta: dict[str, Any]) -> bool:
    global_cutoff = _parse_datetime(os.getenv("SEARCH_CACHE_INVALIDATE_BEFORE"))
    stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)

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
    stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)
    if stored_at is not None:
        age = now - stored_at.timestamp()
    else:
        age = now - stored_marker
    return age < ttl


def _redis_get(key: str) -> dict[str, Any] | None:
    from infra.redis import get_client

    client = get_client()
    if client is None:
        return None
    raw = client.get(_storage_key(key))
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
    client.set(_storage_key(key), json.dumps(payload, ensure_ascii=False), ex=ttl)


def _delete_cache_key(key: str) -> None:
    _MEMORY.pop(key, None)

    from infra.redis import get_client

    client = get_client()
    if client is not None:
        client.delete(_storage_key(key))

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
        if _is_invalidated(meta):
            _delete_cache_key(key)
        else:
            _MEMORY[key] = (now, redis_data)
            return {**payload, "cache_hit": True}

    entry = _MEMORY.get(key)
    if entry:
        payload, meta = _read_envelope(entry[1])
        if _is_invalidated(meta):
            _delete_cache_key(key)
        elif _is_fresh(now, entry[0], entry[1]):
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
                if _is_invalidated(meta):
                    _delete_cache_key(key)
                elif _is_fresh(now, stored_marker, raw):
                    _MEMORY[key] = (stored_marker, raw)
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
    _MEMORY[key] = (now, envelope)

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


def invalidate_cache(*, source: str | None = None, before: datetime | None = None) -> int:
    removed = 0
    keys_to_remove: set[str] = set()

    normalized_source = source.lower() if source else None

    for key, (stored_marker, raw) in list(_MEMORY.items()):
        _, meta = _read_envelope(raw)
        sources = [str(item).lower() for item in meta.get("sources") or []]
        stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)
        if stored_at is None:
            stored_at = datetime.fromtimestamp(stored_marker, tz=timezone.utc)

        source_match = normalized_source is None or normalized_source in sources
        before_match = before is None or stored_at <= before.astimezone(timezone.utc)
        if source_match and before_match:
            keys_to_remove.add(key)

    from infra.redis import get_client

    client = get_client()
    if client is not None:
        for full_key in client.scan_iter(f"{_CACHE_PREFIX}*"):
            raw = client.get(full_key)
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            _, meta = _read_envelope(parsed)
            sources = [str(item).lower() for item in meta.get("sources") or []]
            stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)
            source_match = normalized_source is None or normalized_source in sources
            before_match = before is None or stored_at is None or stored_at <= before.astimezone(timezone.utc)
            if source_match and before_match:
                key = str(full_key).replace(_CACHE_PREFIX, "", 1)
                keys_to_remove.add(key)

    cache_dir = _cache_dir()
    if cache_dir and cache_dir.exists():
        for path in cache_dir.glob("*.json"):
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            _, meta = _read_envelope(parsed)
            sources = [str(item).lower() for item in meta.get("sources") or []]
            stored_at = _parse_datetime(meta.get("stored_at") if isinstance(meta.get("stored_at"), str) else None)
            source_match = normalized_source is None or normalized_source in sources
            before_match = before is None or stored_at is None or stored_at <= before.astimezone(timezone.utc)
            if source_match and before_match:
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
        for key in client.scan_iter(f"{_CACHE_PREFIX}*"):
            client.delete(key)


def cache_status() -> dict[str, Any]:
    from infra.redis import redis_status

    redis = redis_status()
    return {
        "enabled": cache_enabled(),
        "ttl_seconds": cache_ttl_seconds(),
        "backend": redis["backend"],
        "redis_connected": redis["connected"],
    }
