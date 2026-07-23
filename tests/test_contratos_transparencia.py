"""Testes da consulta de contratos federais no Portal da Transparência.

Sem rede: cache.http_get vira páginas falsas no formato ContratoDTO da API.
"""
import pytest

import skills.consulta_contratos_transparencia.skill as st

CNPJ = "40030053000170"


def _contrato(cid=854628, valor_final=1000.0, valor_inicial=800.0,
              cnpj_fornecedor=CNPJ):
    return {
        "id": cid,
        "numero": "00012019",
        "objeto": "Serviços de manutenção predial",
        "numeroProcesso": "0001/2019",
        "modalidadeCompra": "Pregão",
        "situacaoContrato": "Ativo",
        "dataAssinatura": "15/03/2019",
        "dataPublicacaoDOU": "18/03/2019",
        "dataInicioVigencia": "18/03/2019",
        "dataFimVigencia": "17/03/2020",
        "valorInicialCompra": valor_inicial,
        "valorFinalCompra": valor_final,
        "unidadeGestora": {
            "codigo": "153036", "nome": "FUNDACAO UNIVERSIDADE DE BRASILIA",
            "descricaoPoder": "EXECUTIVO",
            "orgaoVinculado": {"codigoSIAFI": "26271", "cnpj": "00.038.174/0001-43",
                               "sigla": "FUB", "nome": "Fundação Universidade de Brasília"},
            "orgaoMaximo": {"codigo": "26000", "sigla": "MEC", "nome": "Ministério da Educação"},
        },
        "fornecedor": {"id": 1, "cnpjFormatado": "40.030.053/0001-70",
                       "nome": "ALPHAMED SERVICOS DE SAUDE LTDA.", "tipo": "J"}
        if cnpj_fornecedor == CNPJ else
        {"id": 2, "cnpjFormatado": "99.999.999/9999-99", "nome": "OUTRA", "tipo": "J"},
        "compra": {"numero": "12019", "objeto": "Manutenção predial",
                   "numeroProcesso": "0001/2019", "contatoResponsavel": ""},
    }


def _fake_http(paginas, chamadas=None):
    def fake(url, headers=None, params=None, timeout=15):
        if chamadas is not None:
            chamadas.append((url, dict(params or {}), dict(headers or {})))
        p = params["pagina"]
        return (paginas[p - 1] if p <= len(paginas) else []), 200
    return fake


@pytest.fixture(autouse=True)
def _com_chave(monkeypatch):
    monkeypatch.setattr(st, "TRANSPARENCIA_KEY", "chave-teste")


def test_sem_chave_levanta_erro(monkeypatch):
    monkeypatch.setattr(st, "TRANSPARENCIA_KEY", None)
    assert not st.tem_chave()
    with pytest.raises(RuntimeError, match="TRANSPARENCIA_API_KEY"):
        st.consultar_contratos_federais(CNPJ)


def test_pagina_ate_vazia_e_normaliza(monkeypatch):
    chamadas = []
    paginas = [[_contrato(1)], [_contrato(2)], []]
    monkeypatch.setattr(st.cache, "http_get", _fake_http(paginas, chamadas))

    r = st.consultar_contratos_federais("40.030.053/0001-70", pausa=0)
    assert r["fonte"] == "transparencia" and r["cnpj"] == CNPJ
    assert r["n_contratos"] == 2 and not r["truncado"]
    assert len(chamadas) == 3                       # 2 páginas cheias + 1 vazia
    assert chamadas[0][2] == {"chave-api-dados": "chave-teste"}

    c = r["contratos"][0]
    assert c["fonte"] == "transparencia" and c["papel"] == "fornecedor"
    assert c["verificado"] is True                  # filtro oficial por CNPJ
    assert c["fornecedor"] == "ALPHAMED SERVICOS DE SAUDE LTDA."
    assert c["orgao"] == "Fundação Universidade de Brasília"
    assert c["orgao_cnpj"] == "00038174000143"
    assert c["esfera"] == "Federal"
    assert c["ano"] == "2019"                       # extraído de dd/mm/aaaa
    assert c["valor_global"] == 1000.0              # valorFinalCompra vence
    assert c["url"] == "https://portaldatransparencia.gov.br/contratos/1"
    assert "_fornecedor_cnpj" not in c


def test_valor_cai_para_inicial_sem_final(monkeypatch):
    paginas = [[_contrato(valor_final=None, valor_inicial=800.0)], []]
    monkeypatch.setattr(st.cache, "http_get", _fake_http(paginas))
    r = st.consultar_contratos_federais(CNPJ, pausa=0)
    assert r["contratos"][0]["valor_global"] == 800.0


def test_descarta_fornecedor_divergente(monkeypatch):
    paginas = [[_contrato(1), _contrato(2, cnpj_fornecedor="99999999999999")], []]
    monkeypatch.setattr(st.cache, "http_get", _fake_http(paginas))
    r = st.consultar_contratos_federais(CNPJ, pausa=0)
    assert r["n_contratos"] == 1


def test_truncado_em_max_paginas(monkeypatch):
    paginas = [[_contrato(1)], [_contrato(2)], [_contrato(3)]]
    monkeypatch.setattr(st.cache, "http_get", _fake_http(paginas))
    r = st.consultar_contratos_federais(CNPJ, max_paginas=2, pausa=0)
    assert r["n_contratos"] == 2 and r["truncado"]


def test_cnpj_invalido():
    with pytest.raises(ValueError):
        st.consultar_contratos_federais("123")


def test_resumo_compartilhado(monkeypatch):
    paginas = [[_contrato(1), _contrato(2)], []]
    monkeypatch.setattr(st.cache, "http_get", _fake_http(paginas))
    r = st.consultar_contratos_federais(CNPJ, pausa=0)
    res = r["resumo"]
    assert res["como_fornecedor"] == 2 and res["verificados"] == 2
    assert res["por_fonte"] == {"transparencia": 2}
    assert res["por_ano"] == {"2019": 2}
