"""Testes da camada web (FastAPI TestClient) — endpoints de leitura e upload.

Não dispara LLM/APIs reais: a função de pipeline é substituída por uma falsa
que grava no banco temporário, como o pipeline real faria.
"""
import os
import io
import json
import time

import pytest
from fastapi.testclient import TestClient

import db
from web import server


def _artefato(eid, edital="020/2026", artefato_path=None):
    return {
        "schema_version": "investigation_result.v1",
        "execution": {"id": eid, "finished_at": "2026-06-24T12:00:00+00:00",
                      "status": "success", "input_pdf_sha256": "abc",
                      "artifact_path": artefato_path,
                      "components": {"ruleset_version": "scoring_conluio.v4",
                                     "extractor_model": "m", "laudo_model": "m"}},
        "licitacao": {"numero": edital, "orgao": "HMTJ", "objeto": "serviços"},
        "score": {"score_geral": 100, "nivel_risco": "CRÍTICO", "total_alertas": 7,
                  "alertas": [{"tipo": "mesmo_telefone", "peso": 20, "descricao": "x",
                               "empresas": ["37083255000175", "22008248000131"]}]},
        "grafo": {"empresas": [
            {"cnpj": "37083255000175", "razao_social": "BRAIN CARE"},
            {"cnpj": "22008248000131", "razao_social": "GAMA"},
        ], "expansao_socios": {"***909901**|GUILHERME": [1, 2]}, "aprofundamento": {}},
        "laudo": {"text": "## Resumo\nRisco crítico."},
        "warnings": [],
    }


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    dbfile = str(tmp_path / "t.db")
    monkeypatch.setattr(db, "CAMINHO_PADRAO", dbfile)
    monkeypatch.setattr(server, "UPLOADS_DIR", str(tmp_path / "up"))
    monkeypatch.setattr(server, "LAUDOS_DIR", str(tmp_path / "laudos"))
    os.makedirs(tmp_path / "up", exist_ok=True)
    os.makedirs(tmp_path / "laudos", exist_ok=True)
    db.conectar(dbfile).close()  # cria o schema
    return TestClient(server.app)


def _semear(eid, edital="020/2026", artefato_path=None):
    conn = db.conectar()
    try:
        db.registrar_execucao(conn, _artefato(eid, edital, artefato_path))
    finally:
        conn.close()


def test_listar_execucoes(cliente):
    _semear("ex-1", "020/2026")
    _semear("ex-2", "031/2026")
    r = cliente.get("/api/investigacoes")
    assert r.status_code == 200
    editais = {e["edital_numero"] for e in r.json()}
    assert editais == {"020/2026", "031/2026"}


def test_cruzamento_recorrentes(cliente):
    _semear("ex-1", "020/2026")
    _semear("ex-2", "031/2026")
    r = cliente.get("/api/cruzamento/recorrentes?min=2")
    assert r.status_code == 200
    chaves = {x["chave"] for x in r.json()}
    assert "22008248000131" in chaves   # GAMA nos dois editais
    assert "***909901**" in chaves      # sócio nos dois editais


def test_upload_rejeita_nao_pdf(cliente):
    r = cliente.post("/api/investigacoes",
                     files={"arquivo": ("x.txt", io.BytesIO(b"oi"), "text/plain")})
    assert r.status_code == 400


def test_upload_dispara_job_e_indexa(cliente, monkeypatch):
    # pipeline falso: grava no banco e devolve o id, sem tocar em LLM/APIs.
    def fake_pipeline(caminho_pdf, aprofundar, nome_original=None, certidoes_pdfs=None,
                      api_certidoes=False, profundidade=0, orcamento=120, somente_gratis=False,
                      selecionar=None, texto=None, ignorar_scp=False):
        eid = "job-exec-1"
        conn = db.conectar()
        try:
            db.registrar_execucao(conn, _artefato(eid, "099/2026"))
        finally:
            conn.close()
        return eid
    monkeypatch.setattr(server, "executar_pipeline", fake_pipeline)

    r = cliente.post("/api/investigacoes",
                     files={"arquivo": ("edital.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")})
    assert r.status_code == 200
    job_id = r.json()["job_id"]

    # acompanha o job até concluir
    for _ in range(40):
        j = cliente.get(f"/api/jobs/{job_id}").json()
        if j["status"] in ("concluido", "erro"):
            break
        time.sleep(0.1)
    assert j["status"] == "concluido", j
    assert j["execucao_id"] == "job-exec-1"
    # apareceu no histórico
    assert any(e["id"] == "job-exec-1" for e in cliente.get("/api/investigacoes").json())


def test_upload_com_certidoes_passa_caminhos(cliente, monkeypatch):
    capturado = {}

    def fake_pipeline(caminho_pdf, aprofundar, nome_original=None, certidoes_pdfs=None,
                      api_certidoes=False, profundidade=0, orcamento=120, somente_gratis=False,
                      selecionar=None, texto=None, ignorar_scp=False):
        capturado["certidoes"] = list(certidoes_pdfs or [])
        return "exec-cert"
    monkeypatch.setattr(server, "executar_pipeline", fake_pipeline)

    r = cliente.post(
        "/api/investigacoes",
        files=[
            ("arquivo", ("edital.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")),
            ("certidoes", ("cnd_federal.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")),
            ("certidoes", ("fgts.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")),
        ],
    )
    assert r.status_code == 200
    assert r.json()["n_certidoes"] == 2
    job_id = r.json()["job_id"]
    for _ in range(40):
        if cliente.get(f"/api/jobs/{job_id}").json()["status"] in ("concluido", "erro"):
            break
        time.sleep(0.1)
    assert len(capturado["certidoes"]) == 2
    assert all(p.endswith(".pdf") for p in capturado["certidoes"])


def test_upload_repassa_flag_api_certidoes(cliente, monkeypatch):
    capturado = {}

    def fake_pipeline(caminho_pdf, aprofundar, nome_original=None, certidoes_pdfs=None,
                      api_certidoes=False, profundidade=0, orcamento=120, somente_gratis=False,
                      selecionar=None, texto=None, ignorar_scp=False):
        capturado["api"] = api_certidoes
        return "exec-api"
    monkeypatch.setattr(server, "executar_pipeline", fake_pipeline)

    r = cliente.post("/api/investigacoes", data={"api_certidoes": "true"},
                     files={"arquivo": ("e.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    for _ in range(40):
        if cliente.get(f"/api/jobs/{job_id}").json()["status"] in ("concluido", "erro"):
            break
        time.sleep(0.1)
    assert capturado["api"] is True


def test_upload_repassa_profundidade_e_orcamento(cliente, monkeypatch):
    capturado = {}

    def fake_pipeline(caminho_pdf, aprofundar, nome_original=None, certidoes_pdfs=None,
                      api_certidoes=False, profundidade=0, orcamento=120, somente_gratis=False,
                      selecionar=None, texto=None, ignorar_scp=False):
        capturado["prof"] = profundidade
        capturado["orc"] = orcamento
        return "exec-prof"
    monkeypatch.setattr(server, "executar_pipeline", fake_pipeline)

    r = cliente.post("/api/investigacoes",
                     data={"profundidade": "7", "orcamento": "80"},  # 7 → clampa em 5
                     files={"arquivo": ("e.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")})
    assert r.status_code == 200
    assert r.json()["profundidade"] == 5
    job_id = r.json()["job_id"]
    for _ in range(40):
        if cliente.get(f"/api/jobs/{job_id}").json()["status"] in ("concluido", "erro"):
            break
        time.sleep(0.1)
    assert capturado["prof"] == 5 and capturado["orc"] == 80


def test_artefato_e_laudo_pdf(cliente, tmp_path):
    caminho = str(tmp_path / "art.json")
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(_artefato("ex-art", "020/2026", artefato_path=caminho), f)
    _semear("ex-art", "020/2026", artefato_path=caminho)

    r = cliente.get("/api/investigacoes/ex-art/artefato")
    assert r.status_code == 200
    assert r.json()["licitacao"]["numero"] == "020/2026"

    r = cliente.get("/api/investigacoes/ex-art/laudo.pdf")
    assert r.status_code == 200
    assert r.content[:5] == b"%PDF-"


def test_detalhe_404(cliente):
    assert cliente.get("/api/investigacoes/nao-existe").status_code == 404


# ---- fluxo com seleção de empresas (extração → janela → investigar) ----
def _aguardar_extracao(cliente, eid):
    for _ in range(40):
        j = cliente.get(f"/api/extracao/{eid}").json()
        if j["status"] in ("pronto", "erro"):
            return j
        time.sleep(0.1)
    return j


def test_extracao_lista_empresas_e_investiga_selecao(cliente, monkeypatch):
    import orquestrador.main as om
    # fase 1: extração devolve 3 empresas (sem tocar em LLM)
    monkeypatch.setattr(om, "extrair_para_selecao", lambda p, nome_original=None, texto=None: {
        "empresas": [
            {"id": "cnpj:11111111000111", "cnpj": "11111111000111", "razao_social": "ALFA",
             "lance": None, "resultado": "VENCEDOR"},
            {"id": "cnpj:22222222000122", "cnpj": "22222222000122", "razao_social": "BETA",
             "lance": None, "resultado": None},
            {"id": "nome:GAMA", "cnpj": "", "razao_social": "GAMA", "lance": None, "resultado": None},
        ],
        "meta": {"numero": "9/2026"}})
    # fase 2: captura o `selecionar` que chega ao pipeline
    capturado = {}
    def fake_pipeline(caminho_pdf, aprofundar, nome_original=None, certidoes_pdfs=None,
                      api_certidoes=False, profundidade=0, orcamento=120, somente_gratis=False,
                      selecionar=None, texto=None, ignorar_scp=False):
        capturado["selecionar"] = selecionar
        return "exec-sel"
    monkeypatch.setattr(server, "executar_pipeline", fake_pipeline)

    r = cliente.post("/api/extracao",
                     files={"arquivo": ("edital.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")})
    assert r.status_code == 200
    eid = r.json()["extracao_id"]

    j = _aguardar_extracao(cliente, eid)
    assert j["status"] == "pronto", j
    assert [e["id"] for e in j["empresas"]] == ["cnpj:11111111000111", "cnpj:22222222000122", "nome:GAMA"]

    # escolhe só ALFA e GAMA
    r = cliente.post(f"/api/extracao/{eid}/investigar",
                     data={"selecionados": ["cnpj:11111111000111", "nome:GAMA"]})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    for _ in range(40):
        if cliente.get(f"/api/jobs/{job_id}").json()["status"] in ("concluido", "erro"):
            break
        time.sleep(0.1)
    assert capturado["selecionar"] == ["cnpj:11111111000111", "nome:GAMA"]


def test_investigar_selecao_sem_marcar_da_400(cliente, monkeypatch):
    import orquestrador.main as om
    monkeypatch.setattr(om, "extrair_para_selecao", lambda p, nome_original=None, texto=None:
                        {"empresas": [{"id": "nome:X", "cnpj": "", "razao_social": "X"}], "meta": {}})
    r = cliente.post("/api/extracao",
                     files={"arquivo": ("e.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf")})
    eid = r.json()["extracao_id"]
    _aguardar_extracao(cliente, eid)
    r = cliente.post(f"/api/extracao/{eid}/investigar", data={"selecionados": []})
    assert r.status_code == 400


def test_investigar_selecao_extracao_inexistente_404(cliente):
    r = cliente.post("/api/extracao/nao-existe/investigar", data={"selecionados": ["nome:X"]})
    assert r.status_code == 404


# ---- extração a partir de TEXTO colado (sem PDF) ----
def test_extracao_por_texto_colado(cliente, monkeypatch):
    import orquestrador.main as om
    recebido = {}
    def fake_extrair(caminho_pdf=None, nome_original=None, texto=None):
        recebido["pdf"] = caminho_pdf
        recebido["texto"] = texto
        return {"empresas": [{"id": "nome:ALFA", "cnpj": "", "razao_social": "ALFA",
                              "lance": None, "resultado": None}], "meta": {}}
    monkeypatch.setattr(om, "extrair_para_selecao", fake_extrair)

    r = cliente.post("/api/extracao", data={"texto": "Pregao 5/2026 - ALFA venceu com R$ 10"})
    assert r.status_code == 200
    eid = r.json()["extracao_id"]
    j = _aguardar_extracao(cliente, eid)
    assert j["status"] == "pronto", j
    assert [e["id"] for e in j["empresas"]] == ["nome:ALFA"]
    assert recebido["pdf"] is None                       # não gravou/leu PDF
    assert "ALFA venceu" in recebido["texto"]            # o texto colado chegou ao extrator


def test_extracao_sem_pdf_nem_texto_da_400(cliente):
    r = cliente.post("/api/extracao", data={})
    assert r.status_code == 400
