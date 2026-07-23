"""
Skill: consulta_contratos_transparencia
Contratos do Poder Executivo FEDERAL por CNPJ do fornecedor, via API do
Portal da Transparência (CGU). Complementa o PNCP: alcança contratos
anteriores à Lei 14.133/2021 (SIASG/Comprasnet), mas cobre só a esfera
federal — estados e municípios continuam por conta do PNCP.

Diferente da busca textual do PNCP, aqui o filtro por CNPJ é oficial
(endpoint /contratos/cpf-cnpj), então os contratos já nascem verificados.

Requer chave gratuita (cadastro por e-mail em
https://api.portaldatransparencia.gov.br) na env TRANSPARENCIA_API_KEY.
Limite da API: ~90 req/min em horário comercial — daí a pausa entre páginas.
"""
import os
import sys
import time

from dotenv import load_dotenv
load_dotenv()

# Raiz do repo no sys.path para `import cache` quando rodado como script.
_RAIZ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _RAIZ not in sys.path:
    sys.path.insert(0, _RAIZ)

import cache
from skills.consulta_contratos_pncp.skill import resumir

TRANSPARENCIA_KEY = os.getenv("TRANSPARENCIA_API_KEY")
TRANSPARENCIA_BASE = "https://api.portaldatransparencia.gov.br/api-de-dados"
TRANSPARENCIA_SITE = "https://portaldatransparencia.gov.br"


def tem_chave() -> bool:
    return bool(TRANSPARENCIA_KEY)


def consultar_contratos_federais(cnpj: str, max_paginas: int = 20,
                                 pausa: float = 0.8) -> dict:
    """
    Todos os contratos do Executivo federal onde o CNPJ é o fornecedor.
    Pagina até vir página vazia (o tamanho de página é fixado pela API) ou
    até `max_paginas`. Levanta RuntimeError sem chave configurada.
    """
    if not TRANSPARENCIA_KEY:
        raise RuntimeError("TRANSPARENCIA_API_KEY não configurada — cadastro "
                           "gratuito em https://api.portaldatransparencia.gov.br")
    doc = _limpar(cnpj)
    if len(doc) != 14:
        raise ValueError(f"CNPJ inválido (esperados 14 dígitos): {cnpj!r}")

    headers = {"chave-api-dados": TRANSPARENCIA_KEY}
    brutos, pagina, truncado = [], 1, False
    while True:
        if pagina > max_paginas:
            truncado = True
            break
        data, _ = cache.http_get(f"{TRANSPARENCIA_BASE}/contratos/cpf-cnpj",
                                 headers=headers,
                                 params={"cpfCnpj": doc, "pagina": pagina},
                                 timeout=40)
        if not data:
            break
        brutos.extend(data)
        pagina += 1
        _pausar(pausa)

    contratos = [_normalizar(c) for c in brutos]
    # Defesa: se a resposta trouxer o CNPJ do fornecedor, exigir que confira.
    contratos = [c for c in contratos
                 if not c["_fornecedor_cnpj"] or c["_fornecedor_cnpj"] == doc]
    for c in contratos:
        c.pop("_fornecedor_cnpj", None)

    return {
        "cnpj": doc,
        "fonte": "transparencia",
        "n_contratos": len(contratos),
        "truncado": truncado,
        "contratos": contratos,
        "resumo": resumir(contratos),
    }


def _limpar(v: str) -> str:
    return "".join(c for c in (v or "") if c.isdigit())


def _pausar(segundos: float):
    if segundos and cache.modo() != "replay":
        time.sleep(segundos)


def _ano(data: str):
    """Ano de uma data 'dd/MM/yyyy' ou ISO 'yyyy-...' — a API usa a primeira."""
    d = (data or "").strip()
    if "/" in d:
        ano = d.rsplit("/", 1)[-1]
    else:
        ano = d[:4]
    return ano if ano.isdigit() and len(ano) == 4 else None


def _normalizar(c: dict) -> dict:
    """Normaliza um ContratoDTO para o formato interno (o mesmo da skill PNCP)."""
    ug = c.get("unidadeGestora") or {}
    ov = ug.get("orgaoVinculado") or {}
    om = ug.get("orgaoMaximo") or {}
    forn = c.get("fornecedor") or {}
    compra = c.get("compra") or {}
    valor = c.get("valorFinalCompra") or c.get("valorInicialCompra")
    cid = c.get("id")
    return {
        "fonte": "transparencia",
        "id_transparencia": cid,
        "numero_controle_pncp": None,
        "papel": "fornecedor",
        "verificado": True,   # filtro oficial por CNPJ, não busca textual
        "fornecedor": forn.get("nome") or forn.get("razaoSocialReceita"),
        "titulo": f"Contrato {c.get('numero')}" if c.get("numero") else None,
        "objeto": c.get("objeto") or compra.get("objeto"),
        "tipo": "Contrato",
        "modalidade": c.get("modalidadeCompra"),
        "orgao_cnpj": _limpar(ov.get("cnpj")),
        "orgao": ov.get("nome") or om.get("nome"),
        "unidade": ug.get("nome"),
        "municipio": None,
        "uf": None,
        "esfera": "Federal",
        "ano": _ano(c.get("dataAssinatura") or c.get("dataInicioVigencia")),
        "data_assinatura": c.get("dataAssinatura"),
        "vigencia_inicio": c.get("dataInicioVigencia"),
        "vigencia_fim": c.get("dataFimVigencia"),
        "data_publicacao_pncp": None,
        "valor_global": valor,
        "situacao": c.get("situacaoContrato"),
        "cancelado": False,
        "url": f"{TRANSPARENCIA_SITE}/contratos/{cid}" if cid else None,
        "_fornecedor_cnpj": _limpar(forn.get("cnpjFormatado")),
    }


if __name__ == "__main__":
    import json
    if len(sys.argv) < 2:
        print("uso: python skills/consulta_contratos_transparencia/skill.py <cnpj>")
        sys.exit(1)
    print(json.dumps(consultar_contratos_federais(sys.argv[1]),
                     ensure_ascii=False, indent=2))
