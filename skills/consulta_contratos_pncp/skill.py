"""
Skill: consulta_contratos_pncp
Dado um CNPJ, retorna os contratos públicos divulgados no PNCP (Portal
Nacional de Contratações Públicas — Lei 14.133/2021) onde ele aparece.

A API oficial de consulta (/api/consulta/v1/contratos) só filtra por data e
órgão — o parâmetro niFornecedor é aceito mas IGNORADO (verificado
empiricamente: devolve a base inteira). Por isso usamos a API de busca do
portal (/api/search/, a mesma do site pncp.gov.br), que indexa o CNPJ do
fornecedor e aceita `q=<14 dígitos>`.

Como a busca é textual, o CNPJ pode casar por outro motivo (nº de processo,
objeto, ou o próprio ente como comprador). Dois tratamentos:
- item cujo órgão comprador é o CNPJ consultado → papel "orgao";
- itens papel "fornecedor" são conferidos (até um orçamento) no endpoint de
  detalhe (/api/pncp/v1/orgaos/{orgao}/contratos/{ano}/{seq}), que traz o
  niFornecedor oficial: confirmado → verificado=true; divergente → descartado.

Gratuito e sem chave de API. Limitações: só contratações divulgadas no PNCP
(obrigatório desde 2023); a busca casa o CNPJ exato do estabelecimento
(matriz e filiais têm CNPJs distintos — consulte cada um).
"""
import os
import sys
import time

# Raiz do repo no sys.path para `import cache` quando rodado como script.
_RAIZ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _RAIZ not in sys.path:
    sys.path.insert(0, _RAIZ)

import cache

PNCP_SEARCH = "https://pncp.gov.br/api/search/"
PNCP_API = "https://pncp.gov.br/api/pncp/v1"
PNCP_SITE = "https://pncp.gov.br/app"
TAM_PAGINA = 50


def consultar_contratos(cnpj: str, verificar: bool = True, max_paginas: int = 10,
                        max_verificacoes: int = 30, pausa: float = 0.5) -> dict:
    """
    Busca no PNCP todos os contratos ligados ao CNPJ (como fornecedor ou como
    órgão comprador). Pagina até `max_paginas` (TAM_PAGINA por página) e, com
    `verificar=True`, confere até `max_verificacoes` contratos "fornecedor" no
    endpoint de detalhe — divergentes são descartados (falso positivo da busca
    textual). `pausa` espaça as chamadas: o PNCP derruba conexões em rajada.
    """
    doc = _limpar(cnpj)
    if len(doc) != 14:
        raise ValueError(f"CNPJ inválido (esperados 14 dígitos): {cnpj!r}")

    itens, total = _paginar(doc, max_paginas, pausa)
    contratos = [_normalizar_item(i, doc) for i in itens]

    descartados = 0
    if verificar:
        contratos, descartados = _verificar_lote(contratos, doc, max_verificacoes, pausa)
    for c in contratos:
        c.pop("_item_url", None)

    return {
        "cnpj": doc,
        "fonte": "pncp",
        "total_pncp": total,
        "n_contratos": len(contratos),
        "truncado": total > len(itens),
        "descartados": descartados,
        "contratos": contratos,
        "resumo": resumir(contratos),
    }


def _limpar(v: str) -> str:
    return "".join(c for c in (v or "") if c.isdigit())


def _paginar(doc: str, max_paginas: int, pausa: float):
    """Percorre as páginas da busca; devolve (itens, total anunciado)."""
    itens, total, pagina = [], 0, 1
    while pagina <= max_paginas:
        params = {"q": doc, "tipos_documento": "contrato", "status": "todos",
                  "pagina": pagina, "tam_pagina": TAM_PAGINA}
        data = _get_com_retry(PNCP_SEARCH, params=params)
        total = int(data.get("total") or 0)
        pagina_itens = data.get("items") or []
        itens.extend(pagina_itens)
        if not pagina_itens or len(itens) >= total:
            break
        pagina += 1
        _pausar(pausa)
    return itens, total


def _get_com_retry(url: str, params: dict = None, tentativas: int = 3):
    """GET via camada de cache, com backoff — o PNCP reseta conexões em rajada."""
    ultimo = None
    for i in range(tentativas):
        try:
            data, _ = cache.http_get(url, params=params, timeout=40)
            return data or {}
        except cache.ReplayMiss:
            raise  # replay determinístico: repetir não muda nada
        except Exception as e:  # noqa: BLE001 — rede/HTTP; decide o retry abaixo
            ultimo = e
            if i < tentativas - 1:
                _pausar(2 * (i + 1))
    raise ultimo


def _pausar(segundos: float):
    if segundos and cache.modo() != "replay":
        time.sleep(segundos)


def _normalizar_item(item: dict, doc: str) -> dict:
    """Normaliza um item da busca para o formato interno."""
    orgao_cnpj = _limpar(item.get("orgao_cnpj"))
    item_url = item.get("item_url") or ""
    return {
        "fonte": "pncp",
        "numero_controle_pncp": item.get("numero_controle_pncp"),
        "papel": "orgao" if orgao_cnpj == doc else "fornecedor",
        "verificado": False,
        "fornecedor": None,           # preenchido na verificação (detalhe)
        "titulo": item.get("title"),
        "objeto": item.get("description"),
        "tipo": item.get("tipo_contrato_nome") or item.get("tipo_nome"),
        "modalidade": item.get("modalidade_licitacao_nome"),
        "orgao_cnpj": orgao_cnpj,
        "orgao": item.get("orgao_nome"),
        "unidade": item.get("unidade_nome"),
        "municipio": item.get("municipio_nome"),
        "uf": item.get("uf"),
        "esfera": item.get("esfera_nome"),
        "ano": item.get("ano"),
        "data_assinatura": item.get("data_assinatura"),
        "vigencia_inicio": item.get("data_inicio_vigencia"),
        "vigencia_fim": item.get("data_fim_vigencia"),
        "data_publicacao_pncp": item.get("data_publicacao_pncp"),
        "valor_global": item.get("valor_global"),
        "situacao": item.get("situacao_nome"),
        "cancelado": bool(item.get("cancelado")),
        "url": PNCP_SITE + item_url if item_url else None,
        "_item_url": item_url,        # para a verificação; removido no retorno
    }


def _verificar_lote(contratos: list, doc: str, max_verificacoes: int, pausa: float):
    """
    Confere contratos "fornecedor" no detalhe oficial, dentro do orçamento.
    Divergentes (niFornecedor ≠ CNPJ consultado) saem da lista; falha de rede
    na conferência mantém o contrato com verificado=False.
    """
    mantidos, descartados, conferidos = [], 0, 0
    for c in contratos:
        if c["papel"] == "fornecedor" and conferidos < max_verificacoes:
            conferidos += 1
            _pausar(pausa)
            detalhe = _detalhe_contrato(c["_item_url"])
            ni = _limpar((detalhe or {}).get("niFornecedor"))
            if ni and ni != doc:
                descartados += 1
                continue
            if ni == doc:
                c["verificado"] = True
                c["fornecedor"] = detalhe.get("nomeRazaoSocialFornecedor")
        mantidos.append(c)
    return mantidos, descartados


def _detalhe_contrato(item_url: str) -> dict:
    """Detalhe oficial do contrato. item_url: /contratos/{orgao}/{ano}/{seq}."""
    partes = [p for p in (item_url or "").split("/") if p]
    if len(partes) != 4 or partes[0] != "contratos":
        return {}
    _, orgao, ano, seq = partes
    try:
        return _get_com_retry(f"{PNCP_API}/orgaos/{orgao}/contratos/{ano}/{seq}")
    except Exception as e:  # noqa: BLE001 — conferência é best-effort
        print(f"      [detalhe PNCP indisponível para {item_url}: {e}]")
        return {}


def resumir(contratos: list) -> dict:
    """
    Agregados para o painel: totais, valor, órgãos, anos e fontes. Opera sobre
    o formato normalizado de contrato — compartilhado com a skill do Portal da
    Transparência e com o endpoint unificado, que resumem pela mesma régua.
    """
    fornecedor = [c for c in contratos if c["papel"] == "fornecedor"]
    orgaos = {}
    for c in fornecedor:
        chave = c["orgao_cnpj"] or c["orgao"] or "?"
        o = orgaos.setdefault(chave, {"orgao": c["orgao"], "uf": c["uf"],
                                      "n": 0, "valor": 0.0})
        o["n"] += 1
        o["valor"] += c["valor_global"] or 0
    por_ano, por_fonte = {}, {}
    for c in fornecedor:
        if c["ano"]:
            por_ano[str(c["ano"])] = por_ano.get(str(c["ano"]), 0) + 1
    for c in contratos:
        f = c.get("fonte") or "?"
        por_fonte[f] = por_fonte.get(f, 0) + 1
    return {
        "como_fornecedor": len(fornecedor),
        "como_orgao": sum(1 for c in contratos if c["papel"] == "orgao"),
        "verificados": sum(1 for c in fornecedor if c["verificado"]),
        "valor_total": round(sum(c["valor_global"] or 0 for c in fornecedor), 2),
        "por_orgao": sorted(orgaos.values(), key=lambda o: -o["valor"])[:20],
        "por_ano": por_ano,
        "por_fonte": por_fonte,
    }


if __name__ == "__main__":
    import json
    if len(sys.argv) < 2:
        print("uso: python skills/consulta_contratos_pncp/skill.py <cnpj> [--sem-verificar]")
        sys.exit(1)
    r = consultar_contratos(sys.argv[1], verificar="--sem-verificar" not in sys.argv)
    print(json.dumps(r, ensure_ascii=False, indent=2))
