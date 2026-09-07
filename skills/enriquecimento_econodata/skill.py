"""
Enriquecimento via Econodata API v4 (https://api.econodata.com.br).

O que acrescenta ao que a Receita/CNPJá dão:
  - estrategico:   faturamento e headcount ESTIMADOS (presumido/RAIS/docs)
  - perfilNegocio: porte estimado, recebimentos do governo, dívidas com a União
  - contatosBasicos: todos os telefones e e-mails (a Receita expõe um só)

Cobrança em tokens (saldo em /v4/account/balance). Cada lote passa por
`X-Estimate-Only` antes de gastar; se o custo estimado estourar o orçamento,
o bucket é pulado e vira warning — nunca gasta às cegas. Reacesso à mesma
empresa em 24h não é recobrado pela Econodata; aqui o cache do banco
(`econodata_cache`) evita até a chamada.

Valor probatório: faturamento/headcount/porte são ESTIMATIVAS. Ficam marcados
com `origem` e servem para pedir diligência, não como prova.
"""
import os
import re
import json
from dotenv import load_dotenv
load_dotenv()

import cache

ECONODATA_BASE = "https://api.econodata.com.br"
ECONODATA_KEY = os.getenv("ECONODATA_API_KEY", "").strip()
LOTE_MAX = 100
# Buckets por camada: "leve" para todos os licitantes; "pesada" só para os N
# primeiros colocados (estrategico+perfil custam ~1.500 tokens por empresa).
BUCKETS_LEVES = ["contatosBasicos"]
BUCKETS_PESADOS = ["estrategico", "perfilNegocio"]


def _headers():
    return {"Authorization": f"Bearer {ECONODATA_KEY}"}


def _so_dig(v):
    return re.sub(r"\D", "", str(v or ""))


def disponivel() -> bool:
    return bool(ECONODATA_KEY)


def saldo_tokens():
    try:
        d, st = cache.http_get(f"{ECONODATA_BASE}/v4/account/balance", headers=_headers())
        return (d or {}).get("saldoTokens") if st == 200 else None
    except Exception:  # noqa: BLE001
        return None


def estimar(cnpjs: list, incluir: list) -> int:
    d, st, _ = cache.http_post_json(f"{ECONODATA_BASE}/v4/companies",
                                    {"cnpjs": cnpjs, "incluir": incluir},
                                    headers=_headers(), headers_extra={"X-Estimate-Only": "true"})
    return int((d or {}).get("tokensEstimados") or 0) if st == 200 else -1


def consultar_lote(cnpjs: list, incluir: list) -> tuple:
    """Retorna (dict cnpj→empresa, tokens_cobrados)."""
    d, st, hdr = cache.http_post_json(f"{ECONODATA_BASE}/v4/companies",
                                      {"cnpjs": cnpjs, "incluir": incluir}, headers=_headers())
    if st != 200 or not d:
        raise RuntimeError(f"Econodata HTTP {st}: {str(d)[:160]}")
    out = {}
    for e in d.get("empresas", []) or []:
        out[_so_dig(e.get("cnpj"))] = e
    return out, int(hdr.get("x-tokens-charged") or 0)


def normalizar(e: dict) -> dict:
    """Extrai do CompanyView só o que o grafo/scoring usam, com a origem."""
    est = e.get("estrategico") or {}
    pf = e.get("perfilNegocio") or {}
    cb = e.get("contatosBasicos") or {}
    fat = est.get("faturamentoCnpj") or {}
    hc = est.get("headcountCnpj") or {}
    div = pf.get("dividasResumoTipo") or {}
    uniao = div.get("uniao") or {}
    tels = []
    for t in cb.get("telefones") or []:
        n = _so_dig(t.get("numero") or t.get("telefone") if isinstance(t, dict) else t)
        if len(n) >= 8:
            tels.append(n)
    emails = []
    for x in (cb.get("emailsPublicos") or []) + (cb.get("emailsValidadosSetores") or []):
        m = (x.get("email") if isinstance(x, dict) else x) or ""
        if "@" in m:
            emails.append(m.lower())
    if cb.get("emailReceita"):
        emails.append(cb["emailReceita"].lower())
    return {
        "faturamento_estimado": fat.get("valor"),
        "faturamento_faixa": [fat.get("de"), fat.get("ate")],
        "faturamento_origem": fat.get("origem"),
        "funcionarios_estimado": hc.get("valor"),
        "funcionarios_origem": hc.get("origem"),
        "porte_estimado": pf.get("porte"),
        "recebimentos_governo": pf.get("recebimentosGoverno"),
        "situacao_setor": pf.get("situacaoCrescimentoSetor"),
        "divida_uniao_total": uniao.get("totalPrincipal") or 0,
        "divida_uniao_desde": uniao.get("dividaMaisAntiga"),
        "telefones_extra": sorted(set(tels)),
        "emails_extra": sorted(set(emails)),
        "buckets": [b for b in ("estrategico", "perfilNegocio", "contatosBasicos") if e.get(b)],
    }


def enriquecer(dados_empresas: list, top_pesado: int = 6, orcamento_tokens: int = 15000,
               conn=None) -> list:
    """
    Enriquece `dados_empresas` in place (campo `econodata`, mais telefones_extra /
    emails_extra no nível da empresa para as regras 8 e 9). `top_pesado`: quantos
    licitantes (na ordem da lista — ranking) recebem os buckets caros.
    Retorna lista de warnings.
    """
    warnings = []
    if not disponivel():
        return ["Econodata não configurada (ECONODATA_API_KEY) — enriquecimento pulado."]
    import db as _db
    alvo = [e for e in dados_empresas if len(_so_dig(e.get("cnpj"))) == 14]
    gasto = 0

    def _aplicar(emp, view):
        n = normalizar(view)
        emp["econodata"] = n
        if n["telefones_extra"]:
            emp["telefones_extra"] = n["telefones_extra"]
        if n["emails_extra"]:
            emp["emails_extra"] = n["emails_extra"]

    def _rodar(subconjunto, buckets, rotulo):
        nonlocal gasto
        pend = []
        for emp in subconjunto:
            c = _so_dig(emp["cnpj"])
            cached = _db.econodata_cacheada(conn, c, buckets) if conn is not None else None
            if cached is not None:
                _aplicar(emp, cached)
            else:
                pend.append(emp)
        if not pend:
            print(f"      → {rotulo}: {len(subconjunto)} do cache")
            return
        for i in range(0, len(pend), LOTE_MAX):
            lote = pend[i:i + LOTE_MAX]
            cnpjs = [_so_dig(e["cnpj"]) for e in lote]
            custo = estimar(cnpjs, buckets)
            if custo < 0:
                warnings.append(f"Econodata: estimativa falhou para {rotulo}.")
                return
            if gasto + custo > orcamento_tokens:
                warnings.append(f"Econodata: {rotulo} pulado — custaria {custo} tokens "
                                f"(gasto {gasto}/{orcamento_tokens}).")
                print(f"      [{rotulo}: {custo} tokens estouraria o orçamento — pulado]")
                return
            try:
                views, cobrado = consultar_lote(cnpjs, buckets)
            except Exception as e:  # noqa: BLE001
                warnings.append(f"Econodata: {rotulo} falhou: {e}")
                return
            gasto += cobrado
            for emp in lote:
                v = views.get(_so_dig(emp["cnpj"]))
                if v is None:
                    continue
                _aplicar(emp, v)
                if conn is not None:
                    _db.salvar_econodata(conn, _so_dig(emp["cnpj"]), buckets, v)
            print(f"      → {rotulo}: {len(lote)} empresa(s), {cobrado} tokens")

    _rodar(alvo, BUCKETS_LEVES, "contatos (todos)")
    _rodar(alvo[:top_pesado], BUCKETS_PESADOS, f"faturamento/porte/dívidas (top {top_pesado})")
    print(f"      [Econodata: {gasto} tokens gastos nesta execução]")
    return warnings
