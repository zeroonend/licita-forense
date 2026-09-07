"""
Orquestrador principal — pipeline determinístico de investigação.
Recebe caminho de documento (PDF) e retorna grafo de vínculos + laudo.
"""
import os
import re
import sys
import json
import time
import uuid
import hashlib
import datetime

# Permite rodar como script (`python orquestrador/main.py`) garantindo que a
# raiz do repositório esteja no sys.path para os imports de pacote abaixo.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv()

from extrator.extrator import extrair_licitantes, MAX_CHARS, EXTRACTOR_PROMPT_VERSION
from skills.consulta_cnpj.skill import consultar_cnpj
from skills.busca_reversa_socios.skill import buscar_empresas_do_socio
from skills.consulta_dominio.skill import consultar_dono_dominio
from skills.analise_certidoes.skill import (
    analisar_certidao_pdf, resumir_regularidade, buscar_certidoes_api,
    CERTIDAO_PROMPT_VERSION,
)
from skills.scoring_conluio.skill import (
    calcular_score, _dominio_email, PROVEDORES_GENERICOS, _e_administrador,
)
from skills.gera_laudo.skill import gerar_laudo, LAUDO_PROMPT_VERSION
from skills.laudo_pdf.skill import gerar_pdf
from llm import reset_telemetria, telemetria
import cache
import db

# Empresa cacheada há mais de N dias é reconsultada (equilíbrio crédito × frescor).
CACHE_MAX_IDADE_DIAS = 90

SCHEMA_VERSION = "investigation_result.v1"


def _ident_empresa(empresa: dict) -> str:
    """
    Identidade estável de um licitante para seleção: 'cnpj:<dígitos>' quando há
    CNPJ, senão 'nome:<RAZÃO SOCIAL EM CAIXA>'. É a chave que a fase de extração
    devolve ao painel e que o filtro de seleção compara — sem ambiguidade.
    """
    cnpj = "".join(c for c in (empresa.get("cnpj") or "") if c.isdigit())
    if cnpj:
        return "cnpj:" + cnpj
    return "nome:" + (empresa.get("razao_social") or "").strip().upper()


def extrair_para_selecao(caminho_pdf: str = None, nome_original: str = None,
                         texto: str = None) -> dict:
    """
    Fase 1 (rápida) do fluxo com seleção: só extrai os licitantes do documento
    (PDF ou texto colado) e os devolve para o painel montar a janela de seleção.
    Não faz consulta externa nem enriquecimento. Cada empresa vem com um `id`
    estável (ver _ident_empresa).
    """
    reset_telemetria()
    cache.configurar("off")
    licitantes = extrair_licitantes(caminho_pdf, nome_original=nome_original, texto=texto)
    empresas = [{
        "id": _ident_empresa(e),
        "cnpj": e.get("cnpj") or "",
        "razao_social": e.get("razao_social") or "",
        "lance": e.get("lance"),
        "resultado": e.get("resultado"),
    } for e in licitantes.get("empresas", [])]
    return {"empresas": empresas, "meta": licitantes.get("meta") or {}}


def _eh_scp(nome: str) -> bool:
    """True se a razão social identifica uma SCP (Sociedade em Conta de
    Participação). Casa "SCP" como token isolado, evitando falsos positivos
    dentro de outras palavras."""
    return "SCP" in (nome or "").upper().split()


def _remover_scp_expansao(expansao_socios: dict) -> dict:
    """Remove empresas externas SCP dos resultados da busca reversa, para que
    não entrem no grafo, no score nem no organograma."""
    return {
        chave: [e for e in (lst or []) if not _eh_scp(e.get("razao_social", ""))]
        for chave, lst in (expansao_socios or {}).items()
    }


def investigar(caminho_pdf: str = None, aprofundar: bool = False,
               limite_aprofundamento: int = 30, persistir: bool = True,
               gravar_cache: bool = False, replay_store: dict = None,
               usar_banco: bool = False, nome_original: str = None,
               certidoes_pdfs: list = None, api_certidoes: bool = False,
               profundidade: int = 0, orcamento_consultas: int = 120,
               somente_gratis: bool = False, selecionar: list = None,
               texto: str = None, ignorar_scp: bool = False,
               api_econodata: bool = False, econodata_top: int = 6,
               econodata_tokens: int = 15000) -> dict:
    """
    Pipeline completo de investigação.
    Retorna um artefato `investigation_result.v1` (schema versionado, com
    metadados de execução para rastreabilidade/auditoria forense).

    aprofundar: se True, executa o 2º nível (consulta o QSA das empresas
        externas da busca reversa; SCPs via BrasilAPI grátis). Opt-in porque
        faz dezenas de chamadas adicionais.
    limite_aprofundamento: teto de empresas externas a aprofundar.
    persistir: se True, grava o artefato em execucoes/<id>.json.
    gravar_cache: se True, grava no artefato o store de chamadas (cache_store)
        para permitir replay determinístico depois.
    replay_store: se fornecido, roda em modo replay (nenhuma chamada externa
        nova; respostas vêm deste store).
    usar_banco: se True, usa o SQLite como cache persistente de consultas
        (economia de crédito entre execuções) e indexa a execução para
        cruzamento entre editais. Desligado nos modos record/replay para não
        interferir na captura/reprodução determinística da trilha.
    """
    reset_telemetria()
    if replay_store is not None:
        cache.configurar("replay", store=replay_store)
    elif gravar_cache:
        cache.configurar("record")
    else:
        cache.configurar("off")
    # O cache de banco só atua no modo "off": em record perderíamos a chamada na
    # trilha; em replay a resposta tem de vir do store gravado.
    conn = db.conectar() if (usar_banco and replay_store is None and not gravar_cache) else None
    try:
        warnings = []
        execucao_id = str(uuid.uuid4())
        started_at = _agora()
        # Hash de integridade do input: do arquivo (PDF) ou dos bytes do texto colado.
        if texto is not None:
            _b = texto.encode("utf-8")
            pdf_sha256, pdf_bytes = hashlib.sha256(_b).hexdigest(), len(_b)
            fonte_nome = nome_original or "texto-colado"
        else:
            pdf_sha256, pdf_bytes = _hash_arquivo(caminho_pdf)
            fonte_nome = nome_original or os.path.basename(caminho_pdf)

        print(f"\n[1/5] Extraindo licitantes de {'texto colado' if texto is not None else caminho_pdf}...")
        licitantes = extrair_licitantes(caminho_pdf, nome_original=nome_original, texto=texto)
        # Fluxo com seleção: analisa só as empresas escolhidas no painel (as demais
        # ficam totalmente fora da rede e do score). `selecionar` é uma lista de ids
        # de _ident_empresa; None significa "todas" (comportamento original).
        if selecionar is not None:
            alvo = set(selecionar)
            todas = licitantes["empresas"]
            licitantes["empresas"] = [e for e in todas if _ident_empresa(e) in alvo]
            encontrados = {_ident_empresa(e) for e in licitantes["empresas"]}
            for faltante in sorted(alvo - encontrados):
                warnings.append(f"Empresa selecionada não reencontrada na extração: {faltante}")
            if not licitantes["empresas"]:
                warnings.append("Nenhuma das empresas selecionadas foi reencontrada — "
                                "investigação sem licitantes.")
        print(f"      → {len(licitantes['empresas'])} empresas encontradas")

        print("\n[2/5] Consultando CNPJá para cada licitante...")
        dados_empresas = []
        for empresa in licitantes["empresas"]:
            cnpj = empresa.get("cnpj")
            # Documentos de "resultado" muitas vezes trazem só o nome, sem CNPJ.
            # Sem CNPJ não há como puxar o QSA — registra a empresa, avisa e segue.
            if not "".join(c for c in (cnpj or "") if c.isdigit()):
                aviso = f"Empresa '{empresa.get('razao_social', 'N/A')}' sem CNPJ no documento — enriquecimento e busca de sócios pulados."
                warnings.append(aviso)
                dados_empresas.append({
                    "cnpj": cnpj or "",
                    "razao_social": empresa.get("razao_social", ""),
                    "qsa": [],
                    "endereco": "",
                    "fonte": "sem_cnpj",
                    "lance": empresa.get("lance"),
                    "resultado": empresa.get("resultado"),
                })
                print(f"      → [sem CNPJ] {empresa.get('razao_social', 'N/A')}")
                continue
            dados, do_cache = _cnpj_com_cache(conn, cnpj, empresa.get("razao_social"),
                                              somente_gratis=somente_gratis)
            dados["lance"] = empresa.get("lance")
            dados["resultado"] = empresa.get("resultado")
            for extra in ("me_epp_declarado", "participante_bll"):
                if empresa.get(extra) is not None:
                    dados[extra] = empresa[extra]
            dados_empresas.append(dados)
            print(f"      → {cnpj} — {dados.get('razao_social', 'N/A')}"
                  + (" [cache]" if do_cache else ""))

        print("\n[2.5] Enriquecendo domínios de e-mail (registro.br)...")
        _enriquecer_dominios(dados_empresas, conn)

        if certidoes_pdfs or api_certidoes:
            print("\n[2.6] Analisando certidões de regularidade fiscal...")
            warnings.extend(_enriquecer_certidoes(dados_empresas, certidoes_pdfs,
                                                  licitantes.get("meta"), usar_api=api_certidoes))

        if api_econodata:
            print("\n[2.7] Enriquecendo via Econodata (faturamento/porte/dívidas/contatos)...")
            from skills.enriquecimento_econodata.skill import enriquecer as _eco
            warnings.extend(_eco(dados_empresas, top_pesado=econodata_top,
                                 orcamento_tokens=econodata_tokens, conn=conn))

        rede = None
        if profundidade and profundidade >= 1:
            print(f"\n[3/5] Expandindo rede societária recursiva "
                  f"({profundidade} nível(is), "
                  + ("100% gratuito" if somente_gratis
                     else f"orçamento {orcamento_consultas} consultas") + ")...")
            rede = expandir_rede(dados_empresas, profundidade, orcamento_consultas,
                                 conn=conn, somente_gratis=somente_gratis)
            # Compatibilidade: o nível 1 alimenta as estruturas que o grafo, o
            # scoring e o cruzamento já usam (expansao_socios / aprofundamento).
            expansao_socios = {}
            for chave, p in rede["pessoas"].items():
                if p["nivel"] != 1:
                    continue
                expansao_socios[chave] = [
                    {"cnpj": raiz, "razao_social": rede["empresas"].get(raiz, {}).get("razao_social", ""),
                     "qualificacao": q, "data_entrada": ""}
                    for raiz, q in p["empresas"].items()
                    if rede["empresas"].get(raiz, {}).get("nivel", 0) > 0
                ]
            if ignorar_scp:
                expansao_socios = _remover_scp_expansao(expansao_socios)
            grafo = construir_grafo(dados_empresas, expansao_socios)
            grafo["aprofundamento"] = {
                info["cnpj"]: {"razao_social": info["razao_social"],
                               "qsa": info.get("qsa") or [], "fonte": info.get("fonte")}
                for raiz, info in rede["empresas"].items()
                if info["nivel"] > 0 and info.get("qsa") is not None
                and not (ignorar_scp and _eh_scp(info.get("razao_social", "")))
            }
            grafo["rede_profunda"] = rede
            if rede["truncado"]:
                warnings.append(f"Expansão da rede truncada no orçamento "
                                f"({rede['consultas_pagas']}/{rede['orcamento']} consultas pagas).")
            if rede.get("falhas_reversa"):
                warnings.append(f"{rede['falhas_reversa']} busca(s) reversa(s) falharam "
                                f"(provável rate limit) — não contadas no orçamento.")
        elif somente_gratis:
            print("\n[3/5] Modo 100% gratuito — busca reversa só do cache (sem custo)...")
            expansao_socios = investigar_socios(dados_empresas, conn=conn, somente_gratis=True)
            if ignorar_scp:
                expansao_socios = _remover_scp_expansao(expansao_socios)
            grafo = construir_grafo(dados_empresas, expansao_socios)
        else:
            print("\n[3/5] Investigando sócios (busca reversa)...")
            expansao_socios = investigar_socios(dados_empresas, conn=conn)
            if ignorar_scp:
                expansao_socios = _remover_scp_expansao(expansao_socios)
            grafo = construir_grafo(dados_empresas, expansao_socios)

            if aprofundar and not ignorar_scp:
                print("\n[3.5] Aprofundando rede externa (SCPs via BrasilAPI grátis)...")
                grafo["aprofundamento"] = aprofundar_rede(grafo, limite=limite_aprofundamento, conn=conn)

        print("\n[4/5] Calculando score de conluio...")
        score = calcular_score(grafo)
        print(f"      → Score: {score['score_geral']} | Alertas: {len(score['alertas'])}")

        print("\n[5/5] Gerando laudo...")
        laudo_texto = gerar_laudo(grafo, score, licitantes["meta"])

        # Monta o artefato versionado com a trilha de execução.
        chamadas_llm = telemetria()
        por_finalidade = {c["purpose"]: c for c in chamadas_llm}
        call_extr = por_finalidade.get("extracao")
        call_laudo = por_finalidade.get("laudo")

        artefato = {
            "schema_version": SCHEMA_VERSION,
            "execution": {
                "id": execucao_id,
                "started_at": started_at,
                "finished_at": _agora(),
                "status": "partial" if warnings else "success",
                "input_pdf_sha256": pdf_sha256,
                "input_pdf_bytes": pdf_bytes,
                "source_file_name": fonte_nome,
                "parameters": {
                    "extractor_max_chars": MAX_CHARS,
                    "aprofundar": aprofundar,
                    "limite_aprofundamento": limite_aprofundamento,
                    "profundidade_rede": profundidade or 0,
                    "orcamento_consultas": orcamento_consultas,
                    "somente_gratis": somente_gratis,
                    "api_certidoes": api_certidoes,
                    "api_econodata": api_econodata,
                    "certidoes_pdf": len(certidoes_pdfs or []),
                    "usar_banco": usar_banco,
                    "replay": replay_store is not None,
                },
                "external_calls": cache.registros(),
                "components": {
                    "extractor_model": call_extr["model"] if call_extr else None,
                    "laudo_model": call_laudo["model"] if call_laudo else None,
                    "prompt_versions": {
                        "extractor": EXTRACTOR_PROMPT_VERSION,
                        "laudo": LAUDO_PROMPT_VERSION,
                        "certidao": CERTIDAO_PROMPT_VERSION,
                    },
                    "ruleset_version": score.get("ruleset_version"),
                    "llm_calls": chamadas_llm,
                },
            },
            "licitacao": licitantes["meta"],
            "grafo": grafo,
            "score": score,
            "laudo": {
                "mode": "llm" if call_laudo else "template",
                "text": laudo_texto,
                "provider": call_laudo["provider"] if call_laudo else None,
                "model": call_laudo["model"] if call_laudo else None,
                "generated_at": _agora(),
            },
            "warnings": warnings,
        }

        # Em modo record, anexa o store de chamadas para permitir replay posterior.
        if gravar_cache:
            artefato["cache_store"] = cache.store()

        if persistir:
            artefato["execution"]["artifact_path"] = _persistir_artefato(artefato)
            print(f"      [artefato salvo: {artefato['execution']['artifact_path']}]")

        if conn is not None:
            db.registrar_execucao(conn, artefato)
            print("      [execução indexada no banco para cruzamento entre editais]")

        return artefato
    finally:
        if conn is not None:
            conn.close()


def _cnpj_com_cache(conn, cnpj: str, razao_social: str, preferir_gratis: bool = False,
                    somente_gratis: bool = False):
    """
    Consulta a empresa usando o banco como cache persistente quando disponível.
    Retorna (dados, veio_do_cache). Dados de empresa são fatos estáveis; lance e
    resultado (específicos do edital) são anexados pelo chamador, fora do cache.
    """
    if conn is not None:
        cacheado = db.empresa_cacheada(conn, cnpj, CACHE_MAX_IDADE_DIAS)
        if cacheado is not None:
            return dict(cacheado), True
    dados = consultar_cnpj(cnpj, razao_social=razao_social,
                           preferir_gratis=preferir_gratis, somente_gratis=somente_gratis)
    if conn is not None:
        db.salvar_empresa(conn, cnpj, dados)
    return dados, False


def reexecutar_replay(caminho_artefato: str, caminho_pdf: str,
                      aprofundar: bool = False, persistir: bool = False) -> dict:
    """
    Reexecuta uma investigação em modo replay a partir de um artefato gravado
    com `gravar_cache=True` — nenhuma chamada externa nova ocorre. Útil para
    reproduzir um laudo de forma determinística (valor probatório).
    """
    with open(caminho_artefato, encoding="utf-8") as f:
        artefato = json.load(f)
    store = artefato.get("cache_store")
    if not store:
        raise ValueError("Artefato não contém cache_store (grave com gravar_cache=True).")
    return investigar(caminho_pdf, aprofundar=aprofundar, persistir=persistir,
                      replay_store=store)


def _agora() -> str:
    """Timestamp UTC em ISO-8601 (para a trilha de execução)."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _hash_arquivo(caminho: str):
    """SHA-256 e tamanho em bytes do arquivo de entrada (integridade do input)."""
    h = hashlib.sha256()
    total = 0
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(8192), b""):
            h.update(bloco)
            total += len(bloco)
    return h.hexdigest(), total


def _persistir_artefato(artefato: dict, dir_saida: str = "execucoes") -> str:
    """Grava o artefato versionado em execucoes/<id>.json e retorna o caminho."""
    # Ancora o diretório padrão na raiz do repo (não no cwd), como _exportar_frontend
    # — a trilha de auditoria cai sempre no mesmo lugar, rode de onde rodar.
    if not os.path.isabs(dir_saida):
        dir_saida = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), dir_saida)
    os.makedirs(dir_saida, exist_ok=True)
    caminho = os.path.join(dir_saida, f"investigacao_{artefato['execution']['id']}.json")
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(artefato, f, ensure_ascii=False, indent=2)
    return caminho


def _exportar_frontend(artefato: dict, base_dir: str = None) -> str:
    """
    Exporta o artefato para o organograma consumir automaticamente
    (frontend/resultado-ultimo.json — carregado por padrão pela página).
    """
    base = base_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")
    os.makedirs(base, exist_ok=True)
    caminho = os.path.join(base, "resultado-ultimo.json")
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(artefato, f, ensure_ascii=False, indent=2)
    return caminho


def investigar_socios(dados_empresas: list, conn=None, somente_gratis: bool = False) -> dict:
    """
    Busca reversa: para cada sócio único dos licitantes, consulta a CNPJá
    todas as outras empresas onde ele aparece (fora do edital corrente).
    Usa o banco como cache persistente (reversas já pagas não repetem custo);
    no modo `somente_gratis`, consome APENAS o cache — "grátis com memória".
    Retorna { chave_socio → [empresas externas] }.
    """
    expansao = {}
    for empresa in dados_empresas:
        for socio in empresa.get("qsa", []):
            nome = socio.get("nome_socio", "")
            cpf = socio.get("cpf_cnpj_socio", "")
            chave = f"{cpf}|{nome.upper()}"
            if not nome or chave in expansao:
                continue
            externas = (db.reversa_cacheada(conn, chave, CACHE_MAX_IDADE_DIAS)
                        if conn is not None else None)
            do_cache = externas is not None
            if externas is None and not somente_gratis:
                externas = buscar_empresas_do_socio(nome=nome, cpf_parcial=cpf)
                if externas is not None and conn is not None:
                    db.salvar_reversa(conn, chave, externas)
            expansao[chave] = externas if externas is not None else []
            print(f"      → {nome}: {len(expansao[chave])} empresa(s) vinculada(s)"
                  + (" [cache]" if do_cache else ""))
    return expansao


# Tetos absolutos da expansão recursiva (proteção contra explosão combinatória,
# além do orçamento de consultas pagas — BrasilAPI é grátis mas não é infinita).
MAX_EMPRESAS_REDE = 2000     # nós no grafo (fichas só para as priorizadas)
MAX_PESSOAS_REDE = 800
# Expansão dirigida de EMPRESAS: por nível, só as N externas mais promissoras
# ganham ficha (QSA) e viram fronteira do próximo nível. Prioridade: liga 2+
# licitantes, trazida por sócio com controle/ingresso recente, pequena e
# recente (após a ficha), mesma UF do certame.
MAX_FRONTEIRA_NIVEL = 80
# Uma mesma pessoa não ocupa mais que isto na fronteira (senão a administradora
# de 158 SCPs enche as vagas com clones e a externa que liga dois licitantes
# fica de fora).
MAX_FRONTEIRA_POR_PESSOA = 5
# QSA acima disto (cooperativas/pooling médico com 70-180 sócios) é baixo sinal:
# não vale gastar reversa em cada sócio; a empresa continua no grafo pelo elo.
MAX_QSA_EXPANSAO = 30
# Pausa entre buscas reversas — a CNPJá limita disparos em sequência.
PAUSA_REVERSA = 0.4
# Após falha (429 já com backoff no cache.http_get): espera longa e repete a
# mesma pessoa; N falhas seguidas = rate limit de verdade, para a expansão
# (o que já foi buscado fica no cache do banco e a próxima execução retoma).
PAUSA_FALHA_REVERSA = 30
MAX_FALHAS_REVERSA = 3
# Expansão dirigida: ingresso societário até este nº de meses atrás conta como
# "recente" (troca de controle às vésperas do certame é sinal forte).
INGRESSO_RECENTE_MESES = 24
_QUALIF_CONTROLE = ("ADMINISTRADOR", "OSTENSIVO", "PRESIDENTE", "DIRETOR", "TITULAR")


def _prioridade_socio(socio: dict, tamanho_qsa: int) -> int:
    """
    Pontua um sócio PF para a expansão dirigida da rede: quem tem controle real
    (administrador/ostensivo/diretor), quem entrou há pouco tempo e quem está
    numa sociedade pequena rende mais busca reversa do que o cotista nº 214 de
    uma sociedade-de-médicos (que costuma ser plantonista pejotizado).
    """
    pts = 0
    qual = (socio.get("qualificacao") or "").upper()
    if any(q in qual for q in _QUALIF_CONTROLE):
        pts += 3
    if tamanho_qsa <= 5:
        pts += 2
    d = _parse_data_iso(socio.get("data_entrada"))
    # Ingresso recente só vale em sociedade pequena (troca de controle às
    # vésperas do certame). Em pooling médico as levas de entrada são rotina —
    # contar isso custou 200 reversas em cotistas no PE 047.
    if d is not None and tamanho_qsa <= MAX_QSA_EXPANSAO:
        from datetime import date
        meses = (date.today().year - d.year) * 12 + (date.today().month - d.month)
        if meses <= INGRESSO_RECENTE_MESES:
            pts += 4
    if tamanho_qsa > MAX_QSA_EXPANSAO and pts == 0:
        pts -= 5   # cotista de pooling médico sem controle nem ingresso recente: baixo sinal
    return pts


def _parse_data_iso(valor):
    from datetime import date
    if not valor:
        return None
    v = str(valor)[:10]
    try:
        if "-" in v:
            a, m, d = v.split("-")
        elif "/" in v:
            d, m, a = v.split("/")
        else:
            return None
        return date(int(a), int(m), int(d))
    except (ValueError, TypeError):
        return None


def _prioridade_empresa(raiz: str, pessoas: dict, raizes_licitantes: dict,
                        empresas_nome: dict = None) -> int:
    """
    Pontua uma empresa externa ANTES da ficha, só com o que a rede já sabe:
    quantos licitantes distintos chegam nela e por quem (pessoa com controle /
    ingresso recente vale mais que cotista). Sócia-PJ direta de licitante
    (holding) entra com bônus — é onde grupo econômico se esconde.
    """
    licitantes = set()
    pts = 0
    if _eh_scp(empresas_nome.get(raiz, "") if empresas_nome else ""):
        pts -= 6           # SCP: veículo de um plantonista, não elo de grupo
    for p in pessoas.values():
        if raiz not in p["empresas"]:
            continue
        lic = [r for r in p["empresas"] if r in raizes_licitantes]
        licitantes.update(lic)
        if p.get("pj") and lic:
            pts += 4           # holding/PJ sócia direta de licitante
        pts += max(0, p.get("prioridade", 0))
    if len(licitantes) >= 2:
        pts += 10 * len(licitantes)   # já conecta licitantes: prioridade máxima
    return pts


def _selecionar_fronteira(empresas_novas: list, pessoas: dict, raizes_licitantes: dict,
                          empresas: dict) -> list:
    """Ordena por prioridade e aplica a cota por pessoa de origem."""
    nomes = {r: (empresas.get(r) or {}).get("razao_social", "") for r in empresas_novas}
    ordem = sorted(empresas_novas,
                   key=lambda r: _prioridade_empresa(r, pessoas, raizes_licitantes, nomes),
                   reverse=True)
    origem = {}   # raiz → chaves das pessoas que a trouxeram
    for chave, p in pessoas.items():
        for r in p["empresas"]:
            if r in nomes:
                origem.setdefault(r, []).append(chave)
    usado = {}
    escolhidas, resto = [], []
    for r in ordem:
        donos = origem.get(r, [])
        if donos and all(usado.get(c, 0) >= MAX_FRONTEIRA_POR_PESSOA for c in donos):
            resto.append(r)
            continue
        for c in donos:
            usado[c] = usado.get(c, 0) + 1
        escolhidas.append(r)
    return escolhidas + resto


def _selecionar_socios(qsa: list) -> list:
    """
    Expansão dirigida: numa sociedade com QSA maior que MAX_QSA_EXPANSAO devolve
    só os sócios PJ, os com controle e os melhores pontuados até o teto; nas
    demais devolve todos. A empresa inteira continua no grafo pelo QSA original —
    o corte é só sobre quem ganha busca reversa.
    """
    if len(qsa) <= MAX_QSA_EXPANSAO:
        return list(qsa)
    n = len(qsa)
    pj = [s for s in qsa if len(_so_dig(s.get("cpf_cnpj_socio"))) == 14]
    pf = [s for s in qsa if len(_so_dig(s.get("cpf_cnpj_socio"))) != 14]
    pf.sort(key=lambda s: _prioridade_socio(s, n), reverse=True)
    # Controle (administrador/ostensivo/diretor) entra sempre; o resto só até o
    # teto — o teto vale para TODOS os demais, inclusive os bem pontuados.
    controle = [s for s in pf if any(q in (s.get("qualificacao") or "").upper()
                                     for q in _QUALIF_CONTROLE)]
    escolhidos = list(controle)
    for s in pf:
        if len(escolhidos) >= MAX_QSA_EXPANSAO:
            break
        if s not in escolhidos and _prioridade_socio(s, n) >= 0:
            escolhidos.append(s)
    return pj + escolhidos


def expandir_rede(dados_empresas: list, profundidade: int, orcamento: int = 120,
                  conn=None, somente_gratis: bool = False) -> dict:
    """
    Expansão recursiva da rede societária, em níveis alternados pessoa/empresa:

      nível N = sócios das empresas descobertas no nível N-1
                → busca reversa (CPF) e fichas (PJ) → empresas vinculadas.

    Custos: fichas de empresa via BrasilAPI (grátis) com CNPJá só de fallback;
    sócios PJ (CNPJ no QSA) viram ficha direta — grátis, nunca busca reversa.
    A busca reversa (CPF → empresas) é CNPJá (paga): consome `orcamento` apenas
    quando SUCEDE (falha por rate limit não conta e vira `falhas_reversa`), e é
    priorizada para os hubs (pessoas em 2+ empresas primeiro). Com
    `somente_gratis=True`, a reversa é pulada e a expansão segue apenas pelos
    elos PJ + fichas BrasilAPI — custo zero, alcance menor.
    Dedup global por raiz de CNPJ e chave de pessoa; para no orçamento/tetos.

    Retorna a rede completa + conexões indiretas entre licitantes (caminhos no
    grafo pessoa↔empresa; `saltos` = nº de arestas do caminho).
    """
    profundidade = max(1, min(5, int(profundidade or 1)))
    pessoas = {}    # chave → {nome, cpf, nivel, empresas: {raiz: qualificacao}}
    empresas = {}   # raiz → {cnpj, razao_social, nivel, fonte, qsa}
    consultas_pagas = 0
    falhas_reversa = 0
    reversas_cache = 0
    truncado = False

    raizes_licitantes = {}
    for emp in dados_empresas:
        raiz = _so_dig(emp.get("cnpj"))[:8]
        if raiz:
            raizes_licitantes[raiz] = emp
            empresas[raiz] = {"cnpj": _so_dig(emp.get("cnpj")),
                              "razao_social": emp.get("razao_social", ""),
                              "nivel": 0, "fonte": emp.get("fonte"),
                              "qsa": emp.get("qsa", [])}

    fronteira = list(raizes_licitantes)  # empresas cujo QSA vira o próximo nível
    for nivel in range(1, profundidade + 1):
        # 1) Sócios novos no QSA da fronteira (grátis — QSA já veio na ficha).
        #    PF entra na fila de reversa; PJ vira empresa nova (ficha direta).
        pessoas_novas = []
        empresas_novas = []
        for raiz in fronteira:
            qsa = empresas[raiz].get("qsa") or []
            if len(qsa) > MAX_QSA_EXPANSAO and raiz not in raizes_licitantes:
                print(f"      [QSA de {empresas[raiz]['razao_social'] or raiz} tem "
                      f"{len(qsa)} sócios — expansão pulada (baixo sinal)]")
                continue
            tamanho_qsa = len(qsa)
            selecionados = _selecionar_socios(qsa)
            if len(selecionados) < tamanho_qsa:
                print(f"      [QSA de {empresas[raiz]['razao_social'] or raiz} tem "
                      f"{tamanho_qsa} sócios — expansão dirigida: {len(selecionados)} "
                      f"com controle/ingresso recente/PJ]")
            for s in selecionados:
                nome = s.get("nome_socio", "")
                if not nome:
                    continue
                doc = _so_dig(s.get("cpf_cnpj_socio"))
                chave = f"{s.get('cpf_cnpj_socio', '')}|{nome.upper()}"
                p = pessoas.get(chave)
                if p is None:
                    if len(pessoas) >= MAX_PESSOAS_REDE:
                        truncado = True      # para de incluir, mas a rodada segue
                        continue
                    p = pessoas[chave] = {"nome": nome,
                                          "cpf": s.get("cpf_cnpj_socio", ""),
                                          "nivel": nivel, "empresas": {},
                                          "prioridade": _prioridade_socio(s, tamanho_qsa)}
                    if len(doc) != 14:          # PJ não entra na fila de reversa
                        pessoas_novas.append(chave)
                p["empresas"].setdefault(raiz, s.get("qualificacao", ""))
                if len(doc) == 14:
                    # Sócio PJ: o elo empresa↔PJ entra no grafo e a PJ vira
                    # empresa nova para ficha gratuita — nunca busca reversa.
                    p["pj"] = True
                    raiz_pj = doc[:8]
                    p["empresas"].setdefault(raiz_pj, "PJ")
                    if raiz_pj not in empresas and len(empresas) < MAX_EMPRESAS_REDE:
                        empresas[raiz_pj] = {"cnpj": doc, "razao_social": nome,
                                             "nivel": nivel, "fonte": None, "qsa": None}
                        empresas_novas.append(raiz_pj)

        if not pessoas_novas and not empresas_novas:
            break

        # 2) Busca reversa — hubs primeiro: quem já aparece em mais empresas tem
        #    mais chance de revelar conexão entre licitantes. Cache do banco vem
        #    antes (não custa nem conta); no modo gratuito, SÓ o cache é usado —
        #    reaproveita reversas pagas em execuções anteriores.
        pessoas_novas.sort(key=lambda c: (len(pessoas[c]["empresas"]),
                                          pessoas[c].get("prioridade", 0)), reverse=True)
        for chave in pessoas_novas:
            p = pessoas[chave]
            if p.get("prioridade", 0) < 0 and len(p["empresas"]) < 2:
                continue   # cotista de pooling sem controle e sem outro elo: não gasta reversa
            externas = (db.reversa_cacheada(conn, chave, CACHE_MAX_IDADE_DIAS)
                        if conn is not None else None)
            if externas is not None:
                reversas_cache += 1
            elif somente_gratis:
                continue
            else:
                if consultas_pagas >= orcamento:
                    truncado = True
                    break
                externas = buscar_empresas_do_socio(nome=p["nome"], cpf_parcial=p["cpf"])
                if externas is None:            # falha (rate limit/rede): recua e repete UMA vez
                    time.sleep(PAUSA_FALHA_REVERSA)
                    externas = buscar_empresas_do_socio(nome=p["nome"], cpf_parcial=p["cpf"])
                if externas is None:            # falha persistente: não conta no orçamento
                    falhas_reversa += 1
                    if falhas_reversa >= MAX_FALHAS_REVERSA:
                        print(f"      [{falhas_reversa} falhas seguidas de busca reversa — "
                              f"rate limit da CNPJá; interrompendo a expansão para não perder a fila]")
                        truncado = True
                        break
                    continue
                falhas_reversa = 0
                consultas_pagas += 1
                if conn is not None:
                    db.salvar_reversa(conn, chave, externas)
                time.sleep(PAUSA_REVERSA)
            for ext in externas:
                raiz = _so_dig(ext.get("cnpj"))[:8]
                if not raiz:
                    continue
                p["empresas"].setdefault(raiz, ext.get("qualificacao", ""))
                if raiz in empresas:
                    continue
                if len(empresas) >= MAX_EMPRESAS_REDE:
                    truncado = True
                    break
                empresas[raiz] = {"cnpj": _cnpj_matriz(raiz),
                                  "razao_social": ext.get("razao_social", ""),
                                  "nivel": nivel, "fonte": None, "qsa": None}
                empresas_novas.append(raiz)

        # 3) Ficha (QSA) das empresas novas — grátis-primeiro (BrasilAPI). Busca
        #    em TODOS os níveis, inclusive o último: mesmo sem uso para expandir
        #    mais um nível de pessoas, o artefato expõe `rede_profunda.empresas`
        #    e o usuário espera razão social/QSA reais até a profundidade pedida
        #    (antes: nível == profundidade ficava com fonte/qsa nulos).
        empresas_novas = _selecionar_fronteira(empresas_novas, pessoas, raizes_licitantes, empresas)
        if len(empresas_novas) > MAX_FRONTEIRA_NIVEL:
            print(f"      [nível {nivel}: {len(empresas_novas)} empresas externas — ficha só "
                  f"nas {MAX_FRONTEIRA_NIVEL} mais promissoras (ligam licitantes / "
                  f"trazidas por sócio com controle); as demais ficam no grafo sem QSA]")
        for raiz in empresas_novas[:MAX_FRONTEIRA_NIVEL]:
            info = empresas[raiz]
            try:
                dados, do_cache = _cnpj_com_cache(conn, info["cnpj"],
                                                  info["razao_social"],
                                                  preferir_gratis=True,
                                                  somente_gratis=somente_gratis)
            except Exception as e:  # noqa: BLE001 — best-effort por empresa
                print(f"      [ficha falhou para {info['cnpj']}: {e}]")
                continue
            info["razao_social"] = dados.get("razao_social") or info["razao_social"]
            info["fonte"] = dados.get("fonte")
            info["qsa"] = dados.get("qsa", [])
            if not do_cache and dados.get("fonte") == "cnpja":
                consultas_pagas += 1
                if consultas_pagas >= orcamento:
                    truncado = True
                    break

        print(f"      → nível {nivel}: +{len(pessoas_novas)} pessoa(s), "
              f"+{len(empresas_novas)} empresa(s) | {consultas_pagas}/{orcamento} "
              f"consultas pagas"
              + (f" | {reversas_cache} do cache" if reversas_cache else "")
              + (f" | {falhas_reversa} falha(s)" if falhas_reversa else ""))
        fronteira = [r for r in empresas_novas if empresas[r].get("qsa")]
        if truncado or not fronteira:
            break

    conexoes = _conexoes_indiretas(pessoas, empresas, list(raizes_licitantes))
    if truncado:
        print(f"      [expansão truncada — orçamento/tetos atingidos]")
    return {"profundidade": profundidade, "orcamento": orcamento,
            "consultas_pagas": consultas_pagas, "falhas_reversa": falhas_reversa,
            "reversas_cache": reversas_cache,
            "somente_gratis": somente_gratis, "truncado": truncado,
            "pessoas": pessoas, "empresas": empresas,
            "conexoes_indiretas": conexoes}


def _conexoes_indiretas(pessoas: dict, empresas: dict, raizes_licitantes: list) -> list:
    """
    Menor caminho entre cada par de licitantes no grafo pessoa↔empresa.
    `saltos` = nº de arestas (licitante→sócio→empresa→sócio→licitante = 4).
    Caminhos de 4 saltos já são cobertos pelas regras existentes; os de 6+ só
    aparecem com a expansão recursiva (vínculo através de intermediárias).
    """
    adj = {}  # nó → set(vizinhos); nós "E:raiz" e "P:chave"
    for chave, p in pessoas.items():
        for raiz in p.get("empresas", {}):
            if raiz in empresas:
                adj.setdefault("P:" + chave, set()).add("E:" + raiz)
                adj.setdefault("E:" + raiz, set()).add("P:" + chave)

    def rotulo(no):
        if no.startswith("E:"):
            e = empresas.get(no[2:], {})
            return e.get("razao_social") or e.get("cnpj") or no[2:]
        return pessoas.get(no[2:], {}).get("nome") or no[2:]

    conexoes = []
    vistos = set()
    for i, a in enumerate(raizes_licitantes):
        for b in raizes_licitantes[i + 1:]:
            par = tuple(sorted((a, b)))
            if par in vistos:
                continue
            vistos.add(par)
            caminho = _menor_caminho(adj, "E:" + a, "E:" + b)
            if caminho and len(caminho) > 1:
                conexoes.append({
                    "par": [empresas[a]["cnpj"], empresas[b]["cnpj"]],
                    "par_nomes": [rotulo("E:" + a), rotulo("E:" + b)],
                    "saltos": len(caminho) - 1,
                    "caminho": [rotulo(n) for n in caminho],
                    "caminho_nos": caminho,  # ids E:<raiz>/P:<chave> p/ o organograma
                })
    conexoes.sort(key=lambda c: c["saltos"])
    return conexoes


def _menor_caminho(adj: dict, origem: str, destino: str) -> list:
    """BFS simples; devolve a lista de nós do caminho (ou None)."""
    if origem not in adj:
        return None
    from collections import deque
    fila = deque([[origem]])
    visitados = {origem}
    while fila:
        caminho = fila.popleft()
        for viz in adj.get(caminho[-1], ()):
            if viz == destino:
                return caminho + [viz]
            if viz not in visitados:
                visitados.add(viz)
                fila.append(caminho + [viz])
    return None


def _so_dig(v) -> str:
    return "".join(c for c in (v or "") if c.isdigit())


def _enriquecer_dominios(dados_empresas: list, conn=None) -> None:
    """
    Anexa a cada empresa o domínio do e-mail e o titular do domínio (registro.br),
    para as regras mesmo_email_dominio e mesmo_dono_dominio. Ignora provedores
    genéricos; consulta cada domínio uma única vez. Mutação in-place.
    Usa o banco como cache persistente do titular quando `conn` é fornecido.
    """
    donos = {}  # domínio → titular (memoização por execução)
    for emp in dados_empresas:
        dom = _dominio_email(emp.get("email", ""))
        if not dom or dom in PROVEDORES_GENERICOS:
            continue
        emp["email_dominio"] = dom
        if dom not in donos:
            cacheado = db.dominio_cacheado(conn, dom, CACHE_MAX_IDADE_DIAS) if conn else None
            if cacheado is not None:
                donos[dom] = cacheado if (cacheado.get("id") or cacheado.get("nome")) else None
            else:
                donos[dom] = consultar_dono_dominio(dom)
                if conn is not None:
                    db.salvar_dominio(conn, dom, donos[dom] or {})
            d = donos[dom] or {}
            print(f"      → {dom}: titular {d.get('nome') or d.get('id') or '—'}")
        dono = donos[dom]
        if dono:
            emp["dominio_dono"] = dono.get("id") or dono.get("nome")
            if dono.get("nome"):
                emp["dominio_dono_nome"] = dono["nome"]


def _enriquecer_certidoes(dados_empresas: list, certidoes_pdfs: list = None,
                          meta: dict = None, usar_api: bool = False) -> list:
    """
    Reúne as certidões de regularidade fiscal de cada licitante — por PDF
    enviado e/ou pela API (Infosimples) — casa por CNPJ, anexa `certidoes` +
    `regularidade_fiscal` (resumo). Mutação in-place. Retorna avisos.
    Dado temporal — não entra no cache de empresas.
    """
    por_cnpj = {}
    for emp in dados_empresas:
        digitos = "".join(c for c in (emp.get("cnpj") or "") if c.isdigit())
        if digitos:
            por_cnpj[digitos] = emp

    avisos = []
    # 1) Certidões em PDF (habilitação): casadas por CNPJ.
    for caminho in certidoes_pdfs or []:
        registro = analisar_certidao_pdf(caminho)
        if not registro or not registro.get("cnpj"):
            avisos.append(f"Certidão não interpretada ({os.path.basename(caminho)}).")
            continue
        emp = por_cnpj.get(registro["cnpj"])
        if not emp:
            avisos.append(f"Certidão de CNPJ {registro['cnpj']} sem licitante "
                          f"correspondente no edital — ignorada.")
            continue
        emp.setdefault("certidoes", []).append(registro)
        print(f"      → [pdf] {registro.get('esfera', '?')} de "
              f"{emp.get('razao_social', registro['cnpj'])}: "
              f"{_rotulo_regular(registro.get('regular'))}")

    # 2) API (Infosimples): completa as esferas que ainda faltam por licitante.
    # O aviso de token ausente vem ANTES do loop (não repete por CNPJ). A busca em
    # si é best-effort: sem token, buscar_certidoes_api já devolve [] sem rede.
    if usar_api and not os.getenv("INFOSIMPLES_TOKEN"):
        avisos.append("Busca por API solicitada, mas INFOSIMPLES_TOKEN não configurado.")
    if usar_api:
        for emp in dados_empresas:
            cnpj = "".join(c for c in (emp.get("cnpj") or "") if c.isdigit())
            if not cnpj:
                continue
            existentes = {c.get("esfera") for c in emp.get("certidoes", [])}
            try:
                novos = buscar_certidoes_api(cnpj, uf=_uf_empresa(emp))
            except Exception as e:  # noqa: BLE001 — best-effort
                avisos.append(f"API de certidões falhou para {cnpj}: {e}")
                continue
            for reg in novos:
                if reg.get("esfera") not in existentes:   # PDF tem prioridade
                    emp.setdefault("certidoes", []).append(reg)
                    print(f"      → [api] {reg.get('esfera')} de "
                          f"{emp.get('razao_social', cnpj)}: {_rotulo_regular(reg.get('regular'))}")

    data_ref = (meta or {}).get("data")
    for emp in dados_empresas:
        if emp.get("certidoes"):
            emp["regularidade_fiscal"] = resumir_regularidade(emp["certidoes"], data_ref)
    return avisos


def _rotulo_regular(regular) -> str:
    """Rótulo legível do estado de regularidade (True/False/None=indeterminado)."""
    if regular is None:
        return "indeterminado"
    return "regular" if regular else "irregular"


def _uf_empresa(emp: dict) -> str:
    """UF do licitante (campo `uf`, com fallback no fim do endereço)."""
    uf = (emp.get("uf") or "").strip().upper()
    if len(uf) == 2 and uf.isalpha():
        return uf
    cauda = re.split(r"[,/]", emp.get("endereco") or "")[-1].strip().upper()
    return cauda if len(cauda) == 2 and cauda.isalpha() else None


def construir_grafo(dados_empresas: list, expansao_socios: dict = None) -> dict:
    """
    Monta o grafo de vínculos entre empresas e sócios.
    Detecta sócios em comum entre licitantes e anexa a expansão da busca
    reversa (empresas externas por sócio), quando disponível.
    """
    expansao_socios = expansao_socios or {}
    socios_index = {}   # chave (cpf|nome) → [cnpjs]
    qualif_index = {}   # chave → {cnpj: qualificação do sócio naquela empresa}

    for empresa in dados_empresas:
        cnpj = empresa.get("cnpj", "")
        if not cnpj:
            continue
        for socio in empresa.get("qsa", []):
            chave = f"{socio.get('cpf_cnpj_socio', '')}|{socio.get('nome_socio', '').upper()}"
            socios_index.setdefault(chave, [])
            if cnpj not in socios_index[chave]:
                socios_index[chave].append(cnpj)
            qualif_index.setdefault(chave, {})[cnpj] = socio.get("qualificacao", "")

    vinculos_suspeitos = []
    for chave, cnpjs in socios_index.items():
        if len(cnpjs) <= 1:
            continue
        quals = qualif_index.get(chave, {})
        admins = [c for c in cnpjs if _e_administrador(quals.get(c, ""))]
        vinculos_suspeitos.append({
            "socio": chave.split("|")[1],
            "cpf": chave.split("|")[0],
            "empresas": cnpjs,
            "qualificacoes": quals,
            # administrador em TODAS as licitantes ligadas → vínculo de controle.
            "admin_em_todas": len(admins) == len(cnpjs),
            "admin_em_alguma": bool(admins),
        })

    # CNPJ completo (14 dígitos) das externas: a busca reversa só devolve a raiz
    # de 8 dígitos; reconstruímos a matriz para exibir o número inteiro no grafo.
    for lst in expansao_socios.values():
        for ext in lst:
            raiz = "".join(c for c in (ext.get("cnpj") or "") if c.isdigit())[:8]
            if raiz and not ext.get("cnpj_completo"):
                ext["cnpj_completo"] = _cnpj_matriz(raiz)

    return {
        "empresas": dados_empresas,
        "socios_index": socios_index,
        "vinculos_suspeitos": vinculos_suspeitos,
        "expansao_socios": expansao_socios
    }


def _cnpj_matriz(raiz: str) -> str:
    """
    Constrói o CNPJ da matriz (raiz + 0001 + 2 dígitos verificadores) a partir
    da raiz de 8 dígitos que a busca reversa devolve. Necessário porque CNPJá e
    BrasilAPI consultam pelo CNPJ completo, não pela raiz.
    """
    base = "".join(c for c in (raiz or "") if c.isdigit())[:8]
    if len(base) != 8:
        return ""
    base += "0001"

    def _dv(nums, pesos):
        soma = sum(int(n) * p for n, p in zip(nums, pesos))
        resto = soma % 11
        return "0" if resto < 2 else str(11 - resto)

    d1 = _dv(base, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    d2 = _dv(base + d1, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    return base + d1 + d2


def aprofundar_rede(grafo: dict, limite: int = 30, apenas_scp: bool = True, conn=None) -> dict:
    """
    2º nível de investigação: consulta o QSA das empresas externas encontradas
    na busca reversa. SCPs são roteadas para a BrasilAPI (grátis); as demais
    para a CNPJá. Limitado por `limite` para não disparar centenas de chamadas.

    Retorna { cnpj_externo_matriz: {razao_social, qsa, fonte, raiz} }.
    """
    # Coleta externas únicas por raiz (e ignora as que já são licitantes).
    raizes_licitantes = {
        "".join(c for c in e.get("cnpj", "") if c.isdigit())[:8]
        for e in grafo.get("empresas", [])
    }
    externas = {}
    for lst in grafo.get("expansao_socios", {}).values():
        for e in lst:
            raiz = "".join(c for c in e.get("cnpj", "") if c.isdigit())[:8]
            if raiz and raiz not in raizes_licitantes and raiz not in externas:
                externas[raiz] = e.get("razao_social", "")

    itens = list(externas.items())
    if apenas_scp:
        itens = [(r, n) for r, n in itens if "SCP" in (n or "").upper().split()]
    total_candidatas = len(itens)
    itens = itens[:limite]
    if total_candidatas > limite:
        print(f"      [aprofundamento limitado a {limite} de {total_candidatas} candidatas]")
    print(f"      → aprofundando {len(itens)} externa(s)" + (" (apenas SCP)" if apenas_scp else ""))

    aprofundamento = {}
    n_free = n_cnpja = n_cache = 0
    for raiz, nome in itens:
        cnpj = _cnpj_matriz(raiz)
        if not cnpj:
            continue
        try:
            d, do_cache = _cnpj_com_cache(conn, cnpj, nome)
        except Exception as ex:
            print(f"        [falha ao aprofundar {raiz} {nome[:30]}: {ex}]")
            continue
        if do_cache:
            n_cache += 1
        elif d.get("fonte") == "brasilapi":
            n_free += 1
        else:
            n_cnpja += 1
        aprofundamento[cnpj] = {
            "razao_social": d.get("razao_social") or nome,
            "qsa": d.get("qsa", []),
            "fonte": d.get("fonte"),
            "raiz": raiz,
        }
    print(f"      → aprofundamento: {n_cache} do cache (banco), "
          f"{n_free} via BrasilAPI (grátis), {n_cnpja} via CNPJá (crédito)")
    return aprofundamento


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    aprofundar = "--aprofundar" in sys.argv
    frontend = "--frontend" in sys.argv
    gravar_cache = "--gravar-cache" in sys.argv
    pdf = "--pdf" in sys.argv
    usar_banco = "--banco" in sys.argv
    api_certidoes = "--api-certidoes" in sys.argv
    somente_gratis = "--gratis" in sys.argv
    profundidade = 0
    orcamento = 120

    def _arg_int(valor: str, rotulo: str) -> int:
        try:
            return int(valor)
        except ValueError:
            print(f"Valor inválido para {rotulo}: {valor!r} (esperado inteiro).")
            sys.exit(2)

    for a in sys.argv[1:]:
        if a.startswith("--profundidade="):
            profundidade = _arg_int(a.split("=", 1)[1], "--profundidade")
        if a.startswith("--orcamento="):
            orcamento = _arg_int(a.split("=", 1)[1], "--orcamento")
    if not args:
        print("Uso: python orquestrador/main.py <caminho_do_pdf> "
              "[--aprofundar] [--frontend] [--gravar-cache] [--pdf] [--banco] "
              "[--api-certidoes] [--profundidade=N] [--orcamento=N] [--gratis]")
        sys.exit(1)
    resultado = investigar(args[0], aprofundar=aprofundar, gravar_cache=gravar_cache,
                           usar_banco=usar_banco, api_certidoes=api_certidoes,
                           profundidade=profundidade, orcamento_consultas=orcamento,
                           somente_gratis=somente_gratis)
    ex = resultado["execution"]
    print(f"\n=== EXECUÇÃO {ex['id']} ({ex['status']}) ===")
    print(f"PDF sha256: {ex['input_pdf_sha256'][:16]}... | extrator: {ex['components']['extractor_model']}"
          f" | laudo: {resultado['laudo']['mode']}/{ex['components']['laudo_model']}")
    if frontend:
        cam = _exportar_frontend(resultado)
        print(f"\n[frontend] Exportado para {cam}")
        print("Abra http://localhost:8000/organograma.html — o resultado carrega automaticamente.")
    if pdf:
        cam_pdf = gerar_pdf(resultado)
        print(f"\n[pdf] Laudo gerado em {cam_pdf}")
    print("\n=== LAUDO ===")
    print(resultado["laudo"]["text"])
