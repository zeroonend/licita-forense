import json
from skills.enriquecimento_econodata import skill as eco
from skills.scoring_conluio.skill import calcular_score


VIEW = {"cnpj": "24.394.354/0001-26",
        "estrategico": {"headcountCnpj": {"valor": 6, "origem": "Presumido"},
                        "faturamentoCnpj": {"de": 130001, "ate": 360000, "valor": 245001, "origem": "Presumido"}},
        "perfilNegocio": {"porte": "MICRO", "recebimentosGoverno": None,
                          "dividasResumoTipo": {"uniao": {"totalPrincipal": 15217.58, "dividaMaisAntiga": "2022-07-11"}}},
        "contatosBasicos": {"telefones": [{"numero": "(66) 99999-0000"}], "emailReceita": "x@empresa.com.br",
                            "emailsPublicos": [{"email": "contato@empresa.com.br"}]}}


def test_normalizar_extrai_estimativas_e_contatos():
    n = eco.normalizar(VIEW)
    assert n["faturamento_estimado"] == 245001 and n["faturamento_origem"] == "Presumido"
    assert n["porte_estimado"] == "MICRO" and n["divida_uniao_total"] == 15217.58
    assert n["telefones_extra"] == ["66999990000"]
    assert "contato@empresa.com.br" in n["emails_extra"]


def _grafo(*emps):
    return {"empresas": list(emps), "socios_index": {}, "vinculos_suspeitos": [], "expansao_socios": {}}


def test_regras_econodata():
    e1 = {"cnpj": "24394354000126", "razao_social": "VITAMED", "lance": "R$ 2.900.000,00",
          "me_epp_declarado": "S", "qsa": [], "econodata": eco.normalizar(VIEW)}
    r = calcular_score(_grafo(e1))
    tipos = {a["tipo"] for a in r["alertas"]}
    assert "capacidade_incompativel" in tipos       # 2,9 mi vs 245 mil
    assert "divida_uniao" in tipos
    assert "porte_estimado_vs_declarado" not in tipos  # MICRO é compatível com ME
    e2 = dict(e1, cnpj="31487038000164", razao_social="PREVSUL",
              econodata=dict(eco.normalizar(VIEW), porte_estimado="MEDIO", faturamento_estimado=7400001,
                             divida_uniao_total=0))
    r = calcular_score(_grafo(e2))
    assert "porte_estimado_vs_declarado" in {a["tipo"] for a in r["alertas"]}


def test_telefone_extra_alimenta_regra_8():
    a = {"cnpj": "1", "razao_social": "A", "qsa": [], "telefone": "", "telefones_extra": ["66999990000"]}
    b = {"cnpj": "2", "razao_social": "B", "qsa": [], "telefone": "(66) 99999-0000"}
    r = calcular_score(_grafo(a, b))
    assert any(x["tipo"] == "mesmo_telefone" for x in r["alertas"])


def test_enriquecer_respeita_orcamento(monkeypatch):
    monkeypatch.setattr(eco, "ECONODATA_KEY", "ek_live_x")
    monkeypatch.setattr(eco, "estimar", lambda cnpjs, inc: 99999)
    chamou = []
    monkeypatch.setattr(eco, "consultar_lote", lambda c, i: chamou.append(1) or ({}, 0))
    emps = [{"cnpj": "24394354000126", "razao_social": "V"}]
    w = eco.enriquecer(emps, top_pesado=1, orcamento_tokens=100, conn=None)
    assert not chamou and any("pulado" in x for x in w)
