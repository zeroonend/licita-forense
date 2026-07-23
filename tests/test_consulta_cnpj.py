"""Testes da consulta de CNPJ: limpeza, detecção SCP e roteamento de fonte."""
import skills.consulta_cnpj.skill as cc


def test_limpar_cnpj():
    assert cc._limpar_cnpj("37.083.255/0001-75") == "37083255000175"
    assert cc._limpar_cnpj(None) == ""


def test_e_scp():
    assert cc._e_scp("SEMPREVIDA MEDICINA INTENSIVA - SCP - HEJA")
    assert cc._e_scp("empresa scp teste")        # case-insensitive
    assert not cc._e_scp("ESCP CONSULTORIA LTDA")  # não casa dentro de palavra
    assert not cc._e_scp("BRAIN CARE S.A.")
    assert not cc._e_scp(None)


def test_roteamento_scp_usa_brasilapi_primeiro(monkeypatch):
    ordem = []
    monkeypatch.setattr(cc, "_consultar_cnpja", lambda c: (ordem.append("cnpja"), {"fonte": "cnpja"})[1])
    monkeypatch.setattr(cc, "_consultar_brasilapi", lambda c: (ordem.append("brasilapi"), {"fonte": "brasilapi"})[1])

    cc.consultar_cnpj("00000000000191", razao_social="X SCP Y")
    assert ordem == ["brasilapi"]


def test_roteamento_normal_usa_cnpja_primeiro(monkeypatch):
    ordem = []
    monkeypatch.setattr(cc, "_consultar_cnpja", lambda c: (ordem.append("cnpja"), {"fonte": "cnpja"})[1])
    monkeypatch.setattr(cc, "_consultar_brasilapi", lambda c: (ordem.append("brasilapi"), {"fonte": "brasilapi"})[1])

    cc.consultar_cnpj("00000000000191", razao_social="EMPRESA NORMAL LTDA")
    assert ordem == ["cnpja"]


def test_roteamento_normal_cai_para_open_e_brasilapi_em_falha(monkeypatch):
    ordem = []
    def falha(nome):
        def _f(c):
            ordem.append(nome)
            raise RuntimeError("erro")
        return _f
    monkeypatch.setattr(cc, "_consultar_cnpja", falha("cnpja"))
    monkeypatch.setattr(cc, "_consultar_cnpja_open", falha("cnpja_open"))
    monkeypatch.setattr(cc, "_consultar_brasilapi", lambda c: (ordem.append("brasilapi"), {"fonte": "brasilapi"})[1])

    r = cc.consultar_cnpj("00000000000191", razao_social="NORMAL")
    assert ordem == ["cnpja", "cnpja_open", "brasilapi"]
    assert r["fonte"] == "brasilapi"


def test_somente_gratis_usa_open_primeiro_sem_tocar_a_paga(monkeypatch):
    chamadas = []
    def fake_get(url, headers=None, params=None, timeout=15):
        chamadas.append(url)
        return ({"taxId": "00000000000191", "company": {}, "qsa": []}, 200)
    monkeypatch.setattr(cc.cache, "http_get", fake_get)
    r = cc.consultar_cnpj("00000000000191", razao_social="NORMAL", somente_gratis=True)
    assert r["fonte"] == "cnpja_open"
    assert all("open.cnpja.com" in u for u in chamadas)   # nem paga, nem BrasilAPI


def test_somente_gratis_cai_para_brasilapi_e_nunca_paga(monkeypatch):
    ordem = []
    def open_falha(c):
        ordem.append("cnpja_open")
        raise RuntimeError("rate limit")
    monkeypatch.setattr(cc, "_consultar_cnpja_open", open_falha)
    monkeypatch.setattr(cc, "_consultar_brasilapi", lambda c: (ordem.append("brasilapi"), {"fonte": "brasilapi"})[1])
    monkeypatch.setattr(cc, "_consultar_cnpja", lambda c: (_ for _ in ()).throw(AssertionError("tocou a API paga")))

    r = cc.consultar_cnpj("00000000000191", somente_gratis=True)
    assert ordem == ["cnpja_open", "brasilapi"] and r["fonte"] == "brasilapi"


def test_corrigir_texto_mojibake():
    assert cc._corrigir_texto("SÃ³cio-Administrador") == "Sócio-Administrador"
    assert cc._corrigir_texto("Sociedade AnÃ´nima") == "Sociedade Anônima"
    assert cc._corrigir_texto("Sócio") == "Sócio"          # texto já correto não muda
    assert cc._corrigir_texto({"q": ["GestÃ£o"]}) == {"q": ["Gestão"]}
