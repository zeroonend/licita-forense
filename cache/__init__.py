"""
Camada de cache/replay das chamadas externas (HTTP e LLM).

Três modos:
- "off"    : chama normalmente; registra a trilha (sem guardar corpos).
- "record" : chama, guarda request-key → resposta para replay posterior, e registra.
- "replay" : NÃO faz chamada externa; serve do store gravado (determinismo).

A trilha (registros()) entra no artefato como `external_calls` para auditoria.
Headers (que contêm a API key) nunca são gravados nem registrados.
"""
import json
import time
import hashlib
import threading

import httpx

# Estado thread-local: o servidor web roda investigações em threads paralelas e o
# modo/store/trilha de cache de cada uma precisa ser isolado (senão o replay e a
# trilha auditável de uma execução vazam para outra). Cada thread começa em "off".
_local = threading.local()


def _st():
    if not hasattr(_local, "modo"):
        _local.modo = "off"      # off | record | replay
        _local.store = {}        # chave_sha256 → valor serializável
        _local.registros = []    # trilha compacta {tipo, rotulo, fonte}
    return _local

_ESPERA_429_BASE_S = 8   # 8, 16, 32 s… antes de desistir de um 429
_MAX_TENTATIVAS_HTTP = 3   # 1 + 2 retries em erros transitórios (429/503)
_ESPERA_MAX_S = 30         # teto de espera por tentativa (Retry-After abusivo)


def _retry_after(r) -> float:
    """Segundos do header Retry-After (só o formato numérico), com teto; senão None."""
    v = (getattr(r, "headers", None) or {}).get("Retry-After")
    try:
        return min(float(v), _ESPERA_MAX_S) if v else None
    except (TypeError, ValueError):
        return None


def _requisicao_com_retry(fazer):
    """
    Faz uma requisição httpx com backoff em erros transitórios (429 rate limit,
    503 indisponível). Reissue a cada tentativa; respeita Retry-After quando há.
    Esgotadas as tentativas, deixa raise_for_status propagar o erro HTTP.
    """
    r = None
    for i in range(_MAX_TENTATIVAS_HTTP):
        r = fazer()
        if getattr(r, "status_code", None) in (429, 503) and i < _MAX_TENTATIVAS_HTTP - 1:
            # 429 sem Retry-After: a CNPJá limita por janela de ~1 min; 2^i s era
            # curto demais e a sequência inteira caía. Recuo mais longo e crescente.
            espera = _retry_after(r) or (_ESPERA_429_BASE_S * (2 ** i)
                                         if r.status_code == 429 else 2 ** i)
            time.sleep(min(espera, _ESPERA_MAX_S))
            continue
        break
    r.raise_for_status()
    return r


def http_post_json(url: str, corpo: dict = None, headers: dict = None,
                   headers_extra: dict = None, timeout: int = 60):
    """
    POST com corpo JSON e headers (Authorization etc.) fora da chave/trilha.
    Retorna (json, status_code, headers_resposta). `headers_extra` entram na
    chave de cache (ex.: X-Estimate-Only muda a resposta).
    """
    def _chamar():
        h = {**(headers or {}), **(headers_extra or {})}
        r = _requisicao_com_retry(lambda: httpx.post(url, headers=h, json=corpo or {}, timeout=timeout))
        try:
            payload = r.json()
        except Exception:
            payload = None
        return {"status": r.status_code, "json": payload,
                "headers": {k.lower(): v for k, v in r.headers.items() if k.lower().startswith("x-")}}

    res = executar("http_post_json", {"url": url, "corpo": corpo or {}, "extra": headers_extra or {}},
                   _chamar, rotulo=f"POST {url}")
    return res["json"], res["status"], res.get("headers", {})


class ReplayMiss(RuntimeError):
    """Chamada externa exigida em replay mas ausente no store."""


def configurar(modo: str = "off", store: dict = None):
    """Inicia uma sessão de cache (na thread corrente). Chamar no começo de cada execução."""
    if modo not in ("off", "record", "replay"):
        raise ValueError(f"modo inválido: {modo}")
    s = _st()
    s.modo = modo
    s.store = dict(store) if store else {}
    s.registros = []


def modo() -> str:
    return _st().modo


def registros() -> list:
    """Trilha compacta das chamadas (para a coluna external_calls do artefato)."""
    return list(_st().registros)


def store() -> dict:
    """Store acumulado (para persistir e permitir replay posterior)."""
    return dict(_st().store)


def _chave(tipo: str, chave_params: dict) -> str:
    base = json.dumps({"t": tipo, "p": chave_params}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def executar(tipo: str, chave_params: dict, fn, rotulo: str = None, status=None):
    """
    Executa `fn` (uma chamada externa) sob a política do modo corrente.
    `chave_params` define a identidade da chamada (NÃO inclua segredos).
    `fn` deve retornar um valor JSON-serializável.
    """
    s = _st()
    k = _chave(tipo, chave_params)
    if s.modo == "replay":
        if k not in s.store:
            raise ReplayMiss(f"replay: chamada ausente no store ({tipo} {rotulo or ''})")
        s.registros.append({"tipo": tipo, "rotulo": rotulo, "fonte": "replay"})
        return s.store[k]

    valor = fn()
    if s.modo == "record":
        s.store[k] = valor
    s.registros.append({"tipo": tipo, "rotulo": rotulo, "fonte": "rede"})
    return valor


def http_get(url: str, headers: dict = None, params: dict = None, timeout: int = 15):
    """
    GET com cache/replay. Retorna (json, status_code).
    Headers ficam fora da chave e da trilha (segredo). Levanta em erro HTTP
    (record/off) ou ReplayMiss (replay) — os chamadores tratam o fallback.
    """
    def _chamar():
        r = _requisicao_com_retry(
            lambda: httpx.get(url, headers=headers, params=params, timeout=timeout))
        try:
            corpo = r.json()
        except Exception:
            corpo = None
        return {"status": r.status_code, "json": corpo}

    res = executar("http_get", {"url": url, "params": params or {}}, _chamar,
                   rotulo=f"GET {url}")
    return res["json"], res["status"]


def http_post(url: str, dados: dict = None, segredos: dict = None, timeout: int = 30):
    """
    POST com cache/replay. Retorna (json, status_code).
    `segredos` (ex.: token de API) são enviados no corpo MAS ficam fora da chave
    de cache e da trilha — como os headers no http_get. Levanta em erro HTTP
    (record/off) ou ReplayMiss (replay); os chamadores tratam o fallback.
    """
    def _chamar():
        corpo = {**(dados or {}), **(segredos or {})}
        r = _requisicao_com_retry(lambda: httpx.post(url, data=corpo, timeout=timeout))
        try:
            payload = r.json()
        except Exception:
            payload = None
        return {"status": r.status_code, "json": payload}

    res = executar("http_post", {"url": url, "dados": dados or {}}, _chamar,
                   rotulo=f"POST {url}")
    return res["json"], res["status"]
