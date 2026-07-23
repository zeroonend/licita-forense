"""Testes da consulta de contratos públicos por CNPJ no PNCP.

Sem rede: cache.http_get é substituído por páginas/detalhes falsos que imitam
as respostas reais da API de busca e do endpoint de detalhe do PNCP.
"""
import pytest
from fastapi.testclient import TestClient

import db
import skills.consulta_contratos_pncp.skill as sk
from web import server

CNPJ = "45769285000168"


def _item(seq, orgao_cnpj="56024581000156", valor=1000.0, ano="2023", uf="SP"):
    return {
        "numero_controle_pncp": f"{orgao_cnpj}-2-{seq:06d}/{ano}",
        "title": f"Empenho nº {seq}",
        "description": f"Objeto do contrato {seq}",
        "item_url": f"/contratos/{orgao_cnpj}/{ano}/{seq}",
        "orgao_cnpj": orgao_cnpj,
        "orgao_nome": "MUNICIPIO DE RIBEIRAO PRETO",
        "unidade_nome": "DIVISAO DE COMPRAS",
        "municipio_nome": "Ribeirão Preto",
        "uf": uf,
        "esfera_nome": "Municipal",
        "ano": ano,
        "tipo_contrato_nome": "Empenho",
        "modalidade_licitacao_nome": "Dispensa",
        "situacao_nome": "Divulgada no PNCP",
        "cancelado": False,
        "data_assinatura": "2023-05-24",
        "data_inicio_vigencia": "2023-05-24",
        "data_fim_vigencia": "2023-12-31",
        "data_publicacao_pncp": "2023-12-13T12:15:33",
        "valor_global": valor,
    }


def _detalhe(ni=CNPJ, nome="REDNOV FERRAMENTAS LTDA - EPP"):
    return {"niFornecedor": ni, "nomeRazaoSocialFornecedor": nome}


def _fake_http(paginas, detalhes=None, chamadas=None):
    """Simula a API: /api/search pagina; endpoint de detalhe por item_url."""
    def fake(url, headers=None, params=None, timeout=15):
        if chamadas is not None:
            chamadas.append(url)
        if "api/search" in url:
            p = params["pagina"]
            total = sum(len(x) for x in paginas)
            return {"total": total, "items": paginas[p - 1]}, 200
        # detalhe: .../orgaos/{orgao}/contratos/{ano}/{seq} → "{orgao}/{ano}/{seq}"
        chave = url.split("/orgaos/")[1].replace("/contratos", "")
        return (detalhes or {}).get(chave, {}), 200
    return fake


# ------------------------------------------------------------------ skill
def test_pagina_e_normaliza(monkeypatch):
    paginas = [[_item(1), _item(2, orgao_cnpj=CNPJ)], [_item(3)]]
    monkeypatch.setattr(sk.cache, "http_get", _fake_http(paginas))

    r = sk.consultar_contratos("45.769.285/0001-68", verificar=False, pausa=0)
    assert r["cnpj"] == CNPJ and r["fonte"] == "pncp"
    assert r["n_contratos"] == 3 and r["total_pncp"] == 3 and not r["truncado"]

    c = r["contratos"][0]
    assert c["orgao"] == "MUNICIPIO DE RIBEIRAO PRETO"
    assert c["objeto"] == "Objeto do contrato 1"
    assert c["url"] == "https://pncp.gov.br/app/contratos/56024581000156/2023/1"
    assert c["papel"] == "fornecedor" and c["verificado"] is False
    assert "_item_url" not in c

    # item cujo órgão comprador é o próprio CNPJ consultado → papel "orgao"
    assert r["contratos"][1]["papel"] == "orgao"


def test_verificacao_confirma_e_descarta(monkeypatch):
    paginas = [[_item(1), _item(2), _item(3, orgao_cnpj=CNPJ)]]
    detalhes = {
        "56024581000156/2023/1": _detalhe(ni=CNPJ),
        "56024581000156/2023/2": _detalhe(ni="99999999999999", nome="OUTRA"),
    }
    chamadas = []
    monkeypatch.setattr(sk.cache, "http_get", _fake_http(paginas, detalhes, chamadas))

    r = sk.consultar_contratos(CNPJ, verificar=True, pausa=0)
    # item 2 divergiu no registro oficial → descartado; item 1 confirmado
    assert r["n_contratos"] == 2 and r["descartados"] == 1
    confirmado = r["contratos"][0]
    assert confirmado["verificado"] is True
    assert confirmado["fornecedor"] == "REDNOV FERRAMENTAS LTDA - EPP"
    # papel "orgao" não gasta conferência (nenhuma chamada de detalhe para ele)
    assert not any("/2023/3" in u for u in chamadas)


def test_verificacao_respeita_orcamento(monkeypatch):
    paginas = [[_item(i) for i in range(1, 6)]]
    detalhes = {f"56024581000156/2023/{i}": _detalhe() for i in range(1, 6)}
    monkeypatch.setattr(sk.cache, "http_get", _fake_http(paginas, detalhes))

    r = sk.consultar_contratos(CNPJ, verificar=True, max_verificacoes=2, pausa=0)
    assert r["resumo"]["verificados"] == 2
    assert r["n_contratos"] == 5   # além do orçamento ninguém é descartado


def test_truncado_em_max_paginas(monkeypatch):
    paginas = [[_item(1)], [_item(2)]]
    monkeypatch.setattr(sk.cache, "http_get", _fake_http(paginas))
    r = sk.consultar_contratos(CNPJ, verificar=False, max_paginas=1, pausa=0)
    assert r["n_contratos"] == 1 and r["total_pncp"] == 2 and r["truncado"]


def test_resumo_agrega_por_orgao_e_ano(monkeypatch):
    paginas = [[_item(1, valor=100.0), _item(2, valor=50.5),
                _item(3, orgao_cnpj=CNPJ, valor=999.0)]]
    monkeypatch.setattr(sk.cache, "http_get", _fake_http(paginas))
    r = sk.consultar_contratos(CNPJ, verificar=False, pausa=0)
    res = r["resumo"]
    assert res["como_fornecedor"] == 2 and res["como_orgao"] == 1
    assert res["valor_total"] == 150.5          # só o papel fornecedor soma
    assert res["por_orgao"][0]["n"] == 2
    assert res["por_ano"] == {"2023": 2}


def test_cnpj_invalido():
    with pytest.raises(ValueError):
        sk.consultar_contratos("123")


def test_retry_em_falha_transitoria(monkeypatch):
    tentativas = {"n": 0}
    def instavel(url, headers=None, params=None, timeout=15):
        tentativas["n"] += 1
        if tentativas["n"] == 1:
            raise RuntimeError("connection reset")
        return {"total": 1, "items": [_item(1)]}, 200
    monkeypatch.setattr(sk.cache, "http_get", instavel)
    monkeypatch.setattr(sk.time, "sleep", lambda s: None)

    r = sk.consultar_contratos(CNPJ, verificar=False, pausa=0)
    assert r["n_contratos"] == 1 and tentativas["n"] == 2


# ------------------------------------------------------------------ banco
def test_pncp_cache_no_banco():
    conn = db.conectar(":memory:")
    try:
        assert db.pncp_cacheado(conn, CNPJ) is None
        db.salvar_pncp(conn, "45.769.285/0001-68", {"n_contratos": 3})
        assert db.pncp_cacheado(conn, CNPJ) == {"n_contratos": 3}
        assert db.pncp_cacheado(conn, CNPJ, max_idade_dias=30) == {"n_contratos": 3}
    finally:
        conn.close()


# ------------------------------------------------------------------ web
@pytest.fixture
def cliente(tmp_path, monkeypatch):
    dbfile = str(tmp_path / "t.db")
    monkeypatch.setattr(db, "CAMINHO_PADRAO", dbfile)
    db.conectar(dbfile).close()
    return TestClient(server.app)


def test_endpoint_valida_cnpj(cliente):
    assert cliente.get("/api/contratos-publicos/123").status_code == 400


def _fake_pncp(cnpj, verificar=True):
    c = sk._normalizar_item(_item(1), cnpj)
    c.pop("_item_url", None)
    return {"cnpj": cnpj, "total_pncp": 1, "truncado": False, "descartados": 0,
            "contratos": [c]}


def _fake_transparencia(cnpj):
    return {"cnpj": cnpj, "n_contratos": 1, "truncado": False, "contratos": [{
        "fonte": "transparencia", "papel": "fornecedor", "verificado": True,
        "orgao_cnpj": "00394452000103", "orgao": "COMANDO DO EXERCITO",
        "uf": None, "ano": "2019", "valor_global": 70.0,
    }]}


def test_endpoint_unifica_fontes_e_cacheia(cliente, monkeypatch):
    chamadas = {"pncp": 0, "transp": 0}
    def fp(cnpj, verificar=True):
        chamadas["pncp"] += 1
        return _fake_pncp(cnpj, verificar)
    def ft(cnpj):
        chamadas["transp"] += 1
        return _fake_transparencia(cnpj)
    monkeypatch.setattr(server, "_fonte_pncp", fp)
    monkeypatch.setattr(server, "_fonte_transparencia", ft)

    r1 = cliente.get(f"/api/contratos-publicos/{CNPJ}")
    d = r1.json()
    assert r1.status_code == 200 and d["cache"] is False
    assert d["n_contratos"] == 2
    assert {c["fonte"] for c in d["contratos"]} == {"pncp", "transparencia"}
    assert d["resumo"]["por_fonte"] == {"pncp": 1, "transparencia": 1}
    assert d["fontes"]["pncp"]["erro"] is None
    assert d["fontes"]["transparencia"]["total"] == 1

    # 2ª chamada sai do SQLite, sem tocar as skills/rede
    r2 = cliente.get(f"/api/contratos-publicos/{CNPJ}")
    assert r2.json()["cache"] is True and chamadas == {"pncp": 1, "transp": 1}

    # atualizar=true fura o cache
    r3 = cliente.get(f"/api/contratos-publicos/{CNPJ}?atualizar=true")
    assert r3.json()["cache"] is False and chamadas == {"pncp": 2, "transp": 2}


def test_endpoint_fonte_com_erro_nao_derruba_a_outra(cliente, monkeypatch):
    monkeypatch.setattr(server, "_fonte_pncp", _fake_pncp)
    monkeypatch.setattr(server, "_fonte_transparencia",
                        lambda cnpj: (_ for _ in ()).throw(RuntimeError("sem chave")))

    d = cliente.get(f"/api/contratos-publicos/{CNPJ}").json()
    assert d["n_contratos"] == 1                      # só o PNCP entrou
    assert "sem chave" in d["fontes"]["transparencia"]["erro"]
    assert d["fontes"]["pncp"]["erro"] is None


def test_endpoint_refaz_cache_antigo_sem_fontes(cliente, monkeypatch):
    # entrada gravada pela versão só-PNCP (sem "fontes") deve ser refeita
    conn = db.conectar()
    try:
        db.salvar_pncp(conn, CNPJ, {"cnpj": CNPJ, "n_contratos": 9, "contratos": []})
    finally:
        conn.close()
    monkeypatch.setattr(server, "_fonte_pncp", _fake_pncp)
    monkeypatch.setattr(server, "_fonte_transparencia", _fake_transparencia)

    d = cliente.get(f"/api/contratos-publicos/{CNPJ}").json()
    assert d["cache"] is False and "fontes" in d and d["n_contratos"] == 2
