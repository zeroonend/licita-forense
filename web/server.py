"""
Camada web (FastAPI) sobre o pipeline existente — para funcionários operarem
sem terminal. Reaproveita investigar(), o banco SQLite e o organograma.

Duas frentes:
- Operar: subir um PDF e disparar a investigação (em background, com status).
- Consultar: histórico de execuções e cruzamento entre editais (lê o banco).

Sem login/multi-tenant de propósito (isso é coisa do "vira SaaS"); a estrutura
deixa espaço pra eles entrarem por cima depois, sem reescrever.

Rodar:  uvicorn web.server:app --reload   (ou  python -m web.server)
"""
import os
import re
import sys
import json
import uuid
import threading

# Garante a raiz do repo no sys.path para os imports de pacote.
_RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _RAIZ not in sys.path:
    sys.path.insert(0, _RAIZ)

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import db

FRONTEND_DIR = os.path.join(_RAIZ, "frontend")
UPLOADS_DIR = os.path.join(_RAIZ, "uploads")
LAUDOS_DIR = os.path.join(_RAIZ, "laudos")
os.makedirs(UPLOADS_DIR, exist_ok=True)

app = FastAPI(title="Licita Forense", version="1.0")

# Limites de recurso (sem auth por enquanto — pelo menos não deixa o disco/rede
# explodir com upload gigante, enxurrada de certidões ou orçamento ilimitado de
# APIs pagas). Ajustar quando virar SaaS com cota por usuário.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024   # 50 MB por PDF
MAX_CERTIDOES = 30                    # certidões por investigação
MAX_TEXTO_CHARS = 200_000             # texto colado (alternativa ao PDF)
TETO_ORCAMENTO = 1000                 # teto de consultas pagas por investigação
MAX_JOBS_CONCORRENTES = 4             # pipelines pesados rodando em paralelo
_MAX_JOBS_MEMORIA = 500               # entradas retidas em _jobs (poda as antigas)
_RE_EID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")  # id de execução: sem separador de path

# Jobs de investigação em andamento (memória; reinício perde os in-flight — ok
# para uso local/poucos usuários, vira fila de jobs quando virar SaaS).
_jobs = {}
_jobs_ordem = []  # ordem de inserção, para poda FIFO
_jobs_lock = threading.Lock()
_jobs_semaforo = threading.BoundedSemaphore(MAX_JOBS_CONCORRENTES)


def _validar_eid(eid: str) -> str:
    """Recusa ids com separador de path (defesa em profundidade além do converter
    do FastAPI). Retorna o eid se válido; senão 404 como um id inexistente."""
    if not _RE_EID.match(eid or ""):
        raise HTTPException(404, "Execução não encontrada.")
    return eid


def _copiar_limitado(origem, destino_path: str, limite: int = MAX_UPLOAD_BYTES):
    """Copia um upload para disco abortando (413) se exceder o limite. Remove o
    arquivo parcial em caso de estouro para não deixar lixo em uploads/."""
    total = 0
    with open(destino_path, "wb") as f:
        while True:
            chunk = origem.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limite:
                f.close()
                try:
                    os.remove(destino_path)
                except OSError:
                    pass
                raise HTTPException(413, "Arquivo excede o tamanho máximo permitido.")
            f.write(chunk)


# ------------------------------------------------------------- pipeline (job)
def executar_pipeline(caminho_pdf: str, aprofundar: bool, nome_original: str = None,
                      certidoes_pdfs: list = None, api_certidoes: bool = False,
                      profundidade: int = 0, orcamento: int = 120,
                      somente_gratis: bool = False, selecionar: list = None,
                      texto: str = None, ignorar_scp: bool = False) -> str:
    """
    Roda a investigação completa e devolve o id da execução. Isolada para os
    testes poderem substituir sem disparar LLM/APIs reais. `selecionar` (ids de
    empresa) restringe a análise às escolhidas no painel; None = todas. `texto`,
    quando presente, é o conteúdo colado no painel (dispensa o PDF).
    """
    from orquestrador.main import investigar
    art = investigar(caminho_pdf, aprofundar=aprofundar, usar_banco=True,
                     nome_original=nome_original, certidoes_pdfs=certidoes_pdfs,
                     api_certidoes=api_certidoes, profundidade=profundidade,
                     orcamento_consultas=orcamento, somente_gratis=somente_gratis,
                     selecionar=selecionar, texto=texto, ignorar_scp=ignorar_scp)
    return art["execution"]["id"]


def _rodar_job(job_id: str, caminho_pdf: str, aprofundar: bool, nome_original: str = None,
               certidoes_pdfs: list = None, api_certidoes: bool = False,
               profundidade: int = 0, orcamento: int = 120,
               somente_gratis: bool = False, selecionar: list = None, texto: str = None,
               ignorar_scp: bool = False):
    try:
        eid = executar_pipeline(caminho_pdf, aprofundar, nome_original, certidoes_pdfs,
                                api_certidoes, profundidade, orcamento, somente_gratis,
                                selecionar=selecionar, texto=texto, ignorar_scp=ignorar_scp)
        _set_job(job_id, status="concluido", execucao_id=eid)
    except Exception as e:  # noqa: BLE001 — superfície para o painel
        _set_job(job_id, status="erro", erro=str(e))
    finally:
        _jobs_semaforo.release()


# ------------------------------------------------------- extração (fase 1)
# Extrações aguardando seleção. Guardam os arquivos/opções já enviados para a
# fase 2 (confirmar) reaproveitar sem novo upload. Mesma poda FIFO dos jobs.
_extracoes = {}
_extracoes_ordem = []


def _set_extracao(eid, **campos):
    with _jobs_lock:
        if eid not in _extracoes:
            _extracoes[eid] = {}
            _extracoes_ordem.append(eid)
            while len(_extracoes_ordem) > _MAX_JOBS_MEMORIA:
                antigo = _extracoes_ordem.pop(0)
                _extracoes.pop(antigo, None)
        _extracoes[eid].update(campos)


def _rodar_extracao(eid: str, caminho_pdf: str, nome_original: str = None, texto: str = None):
    try:
        from orquestrador.main import extrair_para_selecao
        res = extrair_para_selecao(caminho_pdf, nome_original=nome_original, texto=texto)
        _set_extracao(eid, status="pronto", empresas=res["empresas"], meta=res.get("meta") or {})
    except Exception as e:  # noqa: BLE001 — superfície para o painel
        _set_extracao(eid, status="erro", erro=str(e))
    finally:
        _jobs_semaforo.release()


def _set_job(job_id, **campos):
    with _jobs_lock:
        if job_id not in _jobs:
            _jobs[job_id] = {}
            _jobs_ordem.append(job_id)
            # Poda FIFO: mantém apenas os _MAX_JOBS_MEMORIA jobs mais recentes.
            while len(_jobs_ordem) > _MAX_JOBS_MEMORIA:
                antigo = _jobs_ordem.pop(0)
                _jobs.pop(antigo, None)
        _jobs[job_id].update(campos)


# ------------------------------------------------------------------ endpoints
def _salvar_certidoes(id_: str, certidoes: list):
    """Grava as certidões PDF (opcionais) sob UPLOADS_DIR, com limites. Retorna a
    lista de caminhos gravados."""
    cert_paths = []
    for i, cert in enumerate(certidoes or []):
        if not (cert.filename or "").lower().endswith(".pdf"):
            continue  # ignora campos vazios / não-PDF
        if len(cert_paths) >= MAX_CERTIDOES:
            break  # descarta o excedente para não estourar o disco
        cpath = os.path.join(UPLOADS_DIR, f"{id_}_cert_{i}.pdf")
        _copiar_limitado(cert.file, cpath)
        cert_paths.append(cpath)
    return cert_paths


def _salvar_edital_e_certidoes(id_: str, arquivo: UploadFile, certidoes: list):
    """Valida (só PDF) e grava o edital + certidões sob UPLOADS_DIR, com limites de
    tamanho/quantidade. Retorna (caminho_edital, [caminhos_certidoes])."""
    if not (arquivo.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Envie um arquivo PDF.")
    destino = os.path.join(UPLOADS_DIR, f"{id_}.pdf")
    _copiar_limitado(arquivo.file, destino)
    return destino, _salvar_certidoes(id_, certidoes)


def _remover_uploads(caminhos):
    for p in caminhos:
        try:
            os.remove(p)
        except OSError:
            pass


@app.post("/api/investigacoes")
async def criar_investigacao(arquivo: UploadFile = File(...),
                             aprofundar: bool = Form(False),
                             api_certidoes: bool = Form(False),
                             profundidade: int = Form(0),
                             orcamento: int = Form(120),
                             somente_gratis: bool = Form(False),
                             ignorar_scp: bool = Form(False),
                             certidoes: list[UploadFile] = File(default=[])):
    """
    Recebe o edital + certidões (opcionais), dispara a investigação em background.
    Analisa TODAS as empresas do documento (fluxo direto, sem seleção).
    """
    job_id = uuid.uuid4().hex  # hex puro: sem hífen, seguro como componente de path
    destino, cert_paths = _salvar_edital_e_certidoes(job_id, arquivo, certidoes)
    profundidade = max(0, min(5, profundidade))
    orcamento = max(10, min(TETO_ORCAMENTO, orcamento))

    # Limita pipelines pesados em paralelo. Se estiver no limite, recusa (429) e
    # limpa os uploads deste pedido em vez de enfileirar sem fim.
    if not _jobs_semaforo.acquire(blocking=False):
        _remover_uploads([destino, *cert_paths])
        raise HTTPException(429, "Muitas investigações em andamento. Tente em instantes.")

    _set_job(job_id, status="rodando", arquivo=arquivo.filename, execucao_id=None,
             erro=None, n_certidoes=len(cert_paths))
    threading.Thread(target=_rodar_job,
                     args=(job_id, destino, aprofundar, arquivo.filename, cert_paths,
                           api_certidoes, profundidade, orcamento, somente_gratis,
                           None, None, ignorar_scp),
                     daemon=True).start()
    return {"job_id": job_id, "status": "rodando", "n_certidoes": len(cert_paths),
            "profundidade": profundidade}


@app.post("/api/extracao")
async def criar_extracao(arquivo: UploadFile = File(None),
                         texto: str = Form(""),
                         aprofundar: bool = Form(False),
                         api_certidoes: bool = Form(False),
                         profundidade: int = Form(0),
                         orcamento: int = Form(120),
                         somente_gratis: bool = Form(False),
                         ignorar_scp: bool = Form(False),
                         certidoes: list[UploadFile] = File(default=[])):
    """
    Fase 1 do fluxo com seleção: recebe o documento (PDF enviado OU texto colado)
    + certidões e opções, extrai só a lista de licitantes (rápido) e devolve para
    o painel montar a janela de seleção. A investigação completa só roda depois,
    em /api/extracao/{id}/investigar.
    """
    texto = (texto or "").strip()
    tem_pdf = arquivo is not None and (arquivo.filename or "").lower().endswith(".pdf")
    if not tem_pdf and not texto:
        raise HTTPException(400, "Envie um PDF ou cole o texto do documento.")
    if len(texto) > MAX_TEXTO_CHARS:
        raise HTTPException(413, "Texto excede o tamanho máximo permitido.")

    eid = uuid.uuid4().hex
    if tem_pdf:
        destino, cert_paths = _salvar_edital_e_certidoes(eid, arquivo, certidoes)
        nome = arquivo.filename
        texto_stash = None
    else:
        destino = None
        cert_paths = _salvar_certidoes(eid, certidoes)
        nome = "texto colado"
        texto_stash = texto
    opcoes = {
        "aprofundar": aprofundar,
        "api_certidoes": api_certidoes,
        "profundidade": max(0, min(5, profundidade)),
        "orcamento": max(10, min(TETO_ORCAMENTO, orcamento)),
        "somente_gratis": somente_gratis,
        "ignorar_scp": ignorar_scp,
    }
    if not _jobs_semaforo.acquire(blocking=False):
        _remover_uploads([destino, *cert_paths] if destino else cert_paths)
        raise HTTPException(429, "Muitas operações em andamento. Tente em instantes.")

    _set_extracao(eid, status="extraindo", arquivo=nome, pdf_path=destino, texto=texto_stash,
                  nome_original=nome, cert_paths=cert_paths, opcoes=opcoes,
                  empresas=None, erro=None)
    threading.Thread(target=_rodar_extracao, args=(eid, destino, nome, texto_stash),
                     daemon=True).start()
    return {"extracao_id": eid, "status": "extraindo"}


@app.get("/api/extracao/{eid}")
async def status_extracao(eid: str):
    with _jobs_lock:
        ex = _extracoes.get(eid)
    if not ex:
        raise HTTPException(404, "Extração não encontrada.")
    # Só expõe o necessário ao painel — não vaza os caminhos internos em disco.
    return {"extracao_id": eid, "status": ex.get("status"),
            "arquivo": ex.get("arquivo"), "empresas": ex.get("empresas"),
            "erro": ex.get("erro")}


@app.post("/api/extracao/{eid}/investigar")
async def investigar_selecao(eid: str, selecionados: list[str] = Form(default=[])):
    """
    Fase 2: recebe os ids das empresas escolhidas na janela e dispara a
    investigação completa só sobre elas (reaproveita o PDF/certidões/opções da fase 1).
    """
    with _jobs_lock:
        ex = _extracoes.get(eid)
    if not ex:
        raise HTTPException(404, "Extração não encontrada.")
    if ex.get("status") != "pronto":
        raise HTTPException(409, "Extração ainda não concluída.")
    selecionados = [s for s in (selecionados or []) if s and s.strip()]
    if not selecionados:
        raise HTTPException(400, "Selecione ao menos uma empresa.")

    if not _jobs_semaforo.acquire(blocking=False):
        raise HTTPException(429, "Muitas investigações em andamento. Tente em instantes.")

    opc = ex.get("opcoes") or {}
    job_id = uuid.uuid4().hex
    _set_job(job_id, status="rodando", arquivo=ex.get("arquivo"), execucao_id=None,
             erro=None, n_certidoes=len(ex.get("cert_paths") or []))
    threading.Thread(
        target=_rodar_job,
        args=(job_id, ex.get("pdf_path"), opc.get("aprofundar", False),
              ex.get("nome_original"), ex.get("cert_paths") or [],
              opc.get("api_certidoes", False), opc.get("profundidade", 0),
              opc.get("orcamento", 120), opc.get("somente_gratis", False),
              list(selecionados), ex.get("texto"), opc.get("ignorar_scp", False)),
        daemon=True).start()
    return {"job_id": job_id, "status": "rodando", "n_selecionadas": len(selecionados)}


@app.get("/api/jobs/{job_id}")
async def status_job(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job não encontrado.")
    return {"job_id": job_id, **job}


@app.get("/api/investigacoes")
async def listar():
    conn = db.conectar()
    try:
        return db.listar_execucoes(conn)
    finally:
        conn.close()


@app.get("/api/investigacoes/{eid}")
async def detalhe(eid: str):
    conn = db.conectar()
    try:
        ex = db.execucao(conn, eid)
    finally:
        conn.close()
    if not ex:
        raise HTTPException(404, "Execução não encontrada.")
    ex["artefato_existe"] = bool(ex.get("artefato_path") and
                                 os.path.exists(os.path.join(_RAIZ, ex["artefato_path"])))
    return ex


@app.get("/api/investigacoes/{eid}/artefato")
async def artefato(eid: str):
    """Artefato completo (para o organograma via ?data= e para o detalhe)."""
    caminho = _caminho_artefato(eid)
    with open(caminho, encoding="utf-8") as f:
        return JSONResponse(json.load(f))


@app.get("/api/investigacoes/{eid}/laudo.pdf")
async def laudo_pdf(eid: str):
    """Gera o laudo em PDF sob demanda (se ainda não existir) e devolve."""
    from skills.laudo_pdf.skill import gerar_pdf
    _validar_eid(eid)
    saida = os.path.join(LAUDOS_DIR, f"laudo_{eid}.pdf")
    if not os.path.exists(saida):
        with open(_caminho_artefato(eid), encoding="utf-8") as f:
            art = json.load(f)
        gerar_pdf(art, caminho_saida=saida)
    return FileResponse(saida, media_type="application/pdf",
                        filename=f"laudo_{eid}.pdf")


@app.get("/api/cruzamento/recorrentes")
async def cruzamento(min_ocorrencias: int = Query(2, alias="min")):
    # alias="min" mantém o query param ?min= do frontend sem sombrear o builtin `min`.
    conn = db.conectar()
    try:
        return db.recorrentes(conn, min_ocorrencias=min_ocorrencias)
    finally:
        conn.close()


@app.get("/api/empresas/{cnpj}/editais")
async def empresa_editais(cnpj: str):
    conn = db.conectar()
    try:
        return db.editais_da_empresa(conn, cnpj)
    finally:
        conn.close()


@app.get("/api/socios/{doc}/editais")
async def socio_editais(doc: str):
    conn = db.conectar()
    try:
        return db.editais_do_socio(conn, doc)
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
async def painel():
    with open(os.path.join(FRONTEND_DIR, "dashboard.html"), encoding="utf-8") as f:
        return f.read()


# Estáticos (organograma.html e afins) sob /static.
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


def _caminho_artefato(eid: str) -> str:
    _validar_eid(eid)
    conn = db.conectar()
    try:
        ex = db.execucao(conn, eid)
    finally:
        conn.close()
    if not ex or not ex.get("artefato_path"):
        raise HTTPException(404, "Execução sem artefato.")
    caminho = os.path.join(_RAIZ, ex["artefato_path"])
    if not os.path.exists(caminho):
        raise HTTPException(404, "Arquivo de artefato ausente.")
    return caminho


if __name__ == "__main__":
    import uvicorn
    # Bind local por padrão (sem auth): exponha via proxy/túnel só quando houver
    # controle de acesso. HOST/PORT/RELOAD por env para quem souber o que faz.
    host = os.environ.get("LICITA_HOST", "127.0.0.1")
    port = int(os.environ.get("LICITA_PORT", "8000"))
    reload = os.environ.get("LICITA_RELOAD", "").lower() in ("1", "true", "yes")
    uvicorn.run("web.server:app", host=host, port=port, reload=reload)
