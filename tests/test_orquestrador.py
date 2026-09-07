"""Testes dos utilitários do orquestrador: matriz de CNPJ, hash, persistência, aprofundamento."""
import json
import orquestrador.main as om


def test_cnpj_matriz_contra_cnpjs_conhecidos():
    # raiz de 8 dígitos → CNPJ completo da matriz (raiz + 0001 + DV)
    assert om._cnpj_matriz("37083255") == "37083255000175"
    assert om._cnpj_matriz("22008248") == "22008248000131"
    assert om._cnpj_matriz("18946109") == "18946109000181"


def test_cnpj_matriz_invalido():
    assert om._cnpj_matriz("123") == ""
    assert om._cnpj_matriz(None) == ""


def test_hash_arquivo(tmp_path):
    import hashlib
    p = tmp_path / "x.bin"
    conteudo = b"licita forense" * 1000
    p.write_bytes(conteudo)
    sha, n = om._hash_arquivo(str(p))
    assert sha == hashlib.sha256(conteudo).hexdigest()
    assert n == len(conteudo)


def test_ident_empresa():
    assert om._ident_empresa({"cnpj": "12.345.678/0001-99"}) == "cnpj:12345678000199"
    assert om._ident_empresa({"cnpj": "", "razao_social": "Alfa Ltda"}) == "nome:ALFA LTDA"
    assert om._ident_empresa({"razao_social": "  beta s.a. "}) == "nome:BETA S.A."


def test_extrair_para_selecao(monkeypatch):
    monkeypatch.setattr(om, "extrair_licitantes", lambda p, nome_original=None, texto=None: {
        "empresas": [
            {"cnpj": "12345678000199", "razao_social": "ALFA", "lance": "1", "resultado": "VENCEDOR"},
            {"cnpj": "", "razao_social": "BETA", "lance": None, "resultado": None},
        ],
        "meta": {"numero": "1/2026"}})
    r = om.extrair_para_selecao("x.pdf")
    assert [e["id"] for e in r["empresas"]] == ["cnpj:12345678000199", "nome:BETA"]
    assert r["empresas"][0]["razao_social"] == "ALFA"
    assert r["meta"]["numero"] == "1/2026"


def test_investigar_filtra_selecionadas(monkeypatch):
    # Só as empresas selecionadas entram no pipeline; as demais somem por completo.
    monkeypatch.setattr(om, "extrair_licitantes", lambda p, nome_original=None, texto=None: {
        "empresas": [
            {"cnpj": "11111111000111", "razao_social": "ALFA"},
            {"cnpj": "22222222000122", "razao_social": "BETA"},
            {"cnpj": "33333333000133", "razao_social": "GAMA"},
        ],
        "meta": {"numero": "9/2026"}})
    monkeypatch.setattr(om, "_hash_arquivo", lambda p: ("sha-fake", 10))
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, somente_gratis=False:
                        ({"cnpj": cnpj, "razao_social": razao, "qsa": []}, False))
    monkeypatch.setattr(om, "_enriquecer_dominios", lambda dados, conn: None)
    monkeypatch.setattr(om, "investigar_socios", lambda dados, conn=None, somente_gratis=False: {})
    capturado = {}
    def fake_grafo(dados, exp):
        capturado["dados"] = dados
        return {"empresas": dados}
    monkeypatch.setattr(om, "construir_grafo", fake_grafo)
    monkeypatch.setattr(om, "calcular_score",
                        lambda g: {"score_geral": 0, "alertas": [], "ruleset_version": "t"})
    monkeypatch.setattr(om, "gerar_laudo", lambda g, s, m: "laudo")

    art = om.investigar("x.pdf", persistir=False, usar_banco=False,
                        selecionar=["cnpj:11111111000111", "cnpj:33333333000133"])
    cnpjs = [d["cnpj"] for d in capturado["dados"]]
    assert cnpjs == ["11111111000111", "33333333000133"]  # BETA ficou de fora
    assert art["grafo"]["empresas"] == capturado["dados"]


def test_persistir_artefato(tmp_path):
    artefato = {"execution": {"id": "abc-123"}, "x": 1}
    caminho = om._persistir_artefato(artefato, dir_saida=str(tmp_path))
    assert caminho.endswith("investigacao_abc-123.json")
    assert json.load(open(caminho)) == artefato


def test_exportar_frontend(tmp_path):
    artefato = {"execution": {"id": "z"}, "grafo": {}, "score": {}}
    caminho = om._exportar_frontend(artefato, base_dir=str(tmp_path))
    assert caminho.endswith("resultado-ultimo.json")
    assert json.load(open(caminho)) == artefato


def test_construir_grafo_detecta_socio_em_comum():
    dados = [
        {"cnpj": "11111111000111", "qsa": [{"nome_socio": "JOAO", "cpf_cnpj_socio": "***1**"}]},
        {"cnpj": "22222222000122", "qsa": [{"nome_socio": "JOAO", "cpf_cnpj_socio": "***1**"}]},
    ]
    g = om.construir_grafo(dados)
    assert len(g["vinculos_suspeitos"]) == 1
    assert set(g["vinculos_suspeitos"][0]["empresas"]) == {"11111111000111", "22222222000122"}
    assert g["vinculos_suspeitos"][0]["admin_em_todas"] is False  # sócios sem cargo


def test_construir_grafo_marca_socio_administrador_em_ambas():
    dados = [
        {"cnpj": "11111111000111", "qsa": [
            {"nome_socio": "MARIA", "cpf_cnpj_socio": "***9**", "qualificacao": "Sócio-Administrador"}]},
        {"cnpj": "22222222000122", "qsa": [
            {"nome_socio": "MARIA", "cpf_cnpj_socio": "***9**", "qualificacao": "Administrador"}]},
    ]
    v = om.construir_grafo(dados)["vinculos_suspeitos"][0]
    assert v["admin_em_todas"] is True
    assert v["qualificacoes"]["11111111000111"] == "Sócio-Administrador"


def test_enriquecer_certidoes_casa_por_cnpj(monkeypatch):
    dados = [{"cnpj": "11.111.111/0001-11", "razao_social": "ALFA", "resultado": "VENCEDOR"}]
    # Evita LLM/pdfplumber: analisar_certidao_pdf devolve registros fake por caminho.
    fakes = {
        "fed.pdf": {"cnpj": "11111111000111", "esfera": "federal", "regular": False,
                    "valida_ate": "31/12/2999"},
        "outra.pdf": {"cnpj": "99999999000199", "esfera": "municipal", "regular": True},
    }
    monkeypatch.setattr(om, "analisar_certidao_pdf", lambda c: fakes[c])
    avisos = om._enriquecer_certidoes(dados, ["fed.pdf", "outra.pdf"], {"data": "01/06/2026"})
    assert len(dados[0]["certidoes"]) == 1                       # só a federal casou
    assert dados[0]["regularidade_fiscal"]["regular"] is False
    assert any("sem licitante" in a for a in avisos)            # a outra virou aviso


def test_enriquecer_certidoes_via_api(monkeypatch):
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "resultado": "VENCEDOR",
              "uf": "GO"}]
    # API devolve federal (irregular) + estadual (regular); PDF tem prioridade.
    def fake_api(cnpj, uf=None, municipio=None):
        assert uf == "GO"
        return [{"cnpj": cnpj, "esfera": "federal", "regular": False, "fonte": "infosimples"},
                {"cnpj": cnpj, "esfera": "estadual", "regular": True, "fonte": "infosimples"}]
    monkeypatch.setattr(om, "buscar_certidoes_api", fake_api)
    om._enriquecer_certidoes(dados, certidoes_pdfs=None, meta={"data": "01/06/2026"}, usar_api=True)
    assert len(dados[0]["certidoes"]) == 2
    assert dados[0]["regularidade_fiscal"]["regular"] is False


def test_expandir_rede_socio_pj_vira_ficha_sem_reversa(monkeypatch):
    # Sócio PJ (CNPJ no QSA) deve virar empresa (ficha grátis), nunca busca reversa.
    chamadas_reversa = []
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: chamadas_reversa.append(nome) or [])
    fichadas = []
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        fichadas.append(cnpj) or ({"razao_social": razao, "fonte": "brasilapi",
                                                   "qsa": []}, False))
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "HOLDING XYZ LTDA", "cpf_cnpj_socio": "99999999000199"},
        {"nome_socio": "FULANO", "cpf_cnpj_socio": "***1**"},
    ]}]
    rede = om.expandir_rede(dados, profundidade=2, orcamento=50)
    assert "HOLDING XYZ LTDA" not in chamadas_reversa    # PJ não vai à reversa
    assert "FULANO" in chamadas_reversa                  # PF vai
    assert "99999999" in rede["empresas"]                # PJ virou empresa fichada
    assert "99999999000199" in fichadas
    assert rede["consultas_pagas"] == 1                  # só a reversa do FULANO


def test_expandir_rede_falha_reversa_nao_conta_orcamento(monkeypatch):
    monkeypatch.setattr(om, "PAUSA_FALHA_REVERSA", 0)
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: None)   # tudo falha (rate limit)
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "P1", "cpf_cnpj_socio": "***1**"},
        {"nome_socio": "P2", "cpf_cnpj_socio": "***2**"},
    ]}]
    rede = om.expandir_rede(dados, profundidade=1, orcamento=10)
    assert rede["consultas_pagas"] == 0
    assert rede["falhas_reversa"] == 2
    assert rede["truncado"] is False


def test_expandir_rede_prioriza_hubs(monkeypatch):
    # HUB é sócio de ALFA e BETA (2 empresas); UNICO só de ALFA — HUB vai primeiro.
    ordem = []
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: ordem.append(nome) or [])
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [
        {"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
            {"nome_socio": "UNICO", "cpf_cnpj_socio": "***1**"},
            {"nome_socio": "HUB", "cpf_cnpj_socio": "***9**"}]},
        {"cnpj": "22222222000122", "razao_social": "BETA", "qsa": [
            {"nome_socio": "HUB", "cpf_cnpj_socio": "***9**"}]},
    ]
    om.expandir_rede(dados, profundidade=1, orcamento=50)
    assert ordem[0] == "HUB"


def test_expandir_rede_somente_gratis_pula_reversa(monkeypatch):
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: (_ for _ in ()).throw(
                            AssertionError("não deveria chamar reversa")))
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        ({"razao_social": razao, "fonte": "brasilapi",
                          "qsa": [{"nome_socio": "SOCIO PJ2", "cpf_cnpj_socio": "***7**"}]}, False))
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "HOLDING PJ LTDA", "cpf_cnpj_socio": "88888888000188"},
        {"nome_socio": "PESSOA FISICA", "cpf_cnpj_socio": "***5**"},
    ]}]
    rede = om.expandir_rede(dados, profundidade=2, orcamento=50, somente_gratis=True)
    assert rede["consultas_pagas"] == 0
    assert rede["somente_gratis"] is True
    assert "88888888" in rede["empresas"]     # expansão seguiu pelo elo PJ (grátis)


def test_expandir_rede_pula_qsa_gigante(monkeypatch):
    # Empresa nível 1 com QSA > MAX_QSA_EXPANSAO não gera pessoas novas.
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None:
                        [{"cnpj": "33333333", "razao_social": "POOL GIGANTE"}])
    qsa_gigante = [{"nome_socio": f"S{i}", "cpf_cnpj_socio": f"***{i:03d}**"}
                   for i in range(om.MAX_QSA_EXPANSAO + 5)]
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        ({"razao_social": razao, "fonte": "brasilapi", "qsa": qsa_gigante}, False))
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "P1", "cpf_cnpj_socio": "***1**"}]}]
    rede = om.expandir_rede(dados, profundidade=3, orcamento=200)
    # nível 2 pararia na POOL GIGANTE: nenhum dos S0..S34 entra na rede
    assert not any(p["nome"].startswith("S") for p in rede["pessoas"].values())


def test_uf_empresa_campo_e_fallback():
    assert om._uf_empresa({"uf": "go"}) == "GO"
    assert om._uf_empresa({"endereco": "Rua X, 10, Goiânia, GO"}) == "GO"
    assert om._uf_empresa({"endereco": "Rua X, 10, Goiânia/GO"}) == "GO"
    assert om._uf_empresa({}) is None


# ---------------------------------------------------------- expansão recursiva
def _rede_fake(monkeypatch):
    """
    Cenário: ALFA e BETA (licitantes) não compartilham nada direto, mas se
    conectam via cadeia: ALFA → P1 → INTER1 → P2 → INTER2 → P3 → BETA? Não —
    para o teste, P2 (sócio de INTER1, nível 2) também é sócio de BETA... A
    cadeia montada abaixo dá 6 saltos: ALFA→P1→INTER1→P2→INTER2→P3→BETA.
    """
    reversa = {
        "P1": [{"cnpj": "33333333", "razao_social": "INTER1", "qualificacao": "Sócio"}],
        "P2": [{"cnpj": "44444444", "razao_social": "INTER2", "qualificacao": "Sócio"}],
        "P3": [{"cnpj": "22222222", "razao_social": "BETA", "qualificacao": "Sócio"}],
    }
    fichas = {
        "33333333": {"razao_social": "INTER1", "fonte": "brasilapi",
                     "qsa": [{"nome_socio": "P2", "cpf_cnpj_socio": "***2**"}]},
        "44444444": {"razao_social": "INTER2", "fonte": "brasilapi",
                     "qsa": [{"nome_socio": "P3", "cpf_cnpj_socio": "***3**"}]},
    }
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: reversa.get(nome, []))
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        (fichas[cnpj[:8]], False))
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    return [
        {"cnpj": "11111111000111", "razao_social": "ALFA",
         "qsa": [{"nome_socio": "P1", "cpf_cnpj_socio": "***1**"}]},
        {"cnpj": "22222222000122", "razao_social": "BETA",
         "qsa": [{"nome_socio": "P9", "cpf_cnpj_socio": "***9**"}]},
    ]


def test_expandir_rede_niveis_e_conexao_indireta(monkeypatch):
    dados = _rede_fake(monkeypatch)
    rede = om.expandir_rede(dados, profundidade=3, orcamento=50)
    # níveis atribuídos: P1/P9 nível 1; INTER1 nível 1; P2 nível 2; INTER2 nível 2; P3 nível 3
    assert rede["pessoas"]["***1**|P1"]["nivel"] == 1
    assert rede["empresas"]["33333333"]["nivel"] == 1
    assert rede["pessoas"]["***2**|P2"]["nivel"] == 2
    assert rede["empresas"]["44444444"]["nivel"] == 2
    # conexão indireta ALFA↔BETA em 6 saltos, com o caminho nomeado
    cx = [c for c in rede["conexoes_indiretas"] if c["saltos"] == 6]
    assert cx and set(cx[0]["par_nomes"]) == {"ALFA", "BETA"}
    assert "INTER1" in cx[0]["caminho"] and "INTER2" in cx[0]["caminho"]


def test_expandir_rede_respeita_orcamento(monkeypatch):
    dados = _rede_fake(monkeypatch)
    rede = om.expandir_rede(dados, profundidade=5, orcamento=1)
    assert rede["truncado"] is True
    assert rede["consultas_pagas"] <= 2  # 1 reversa + no máx. a em curso


def test_investigar_com_profundidade_alimenta_compat(monkeypatch):
    # a expansão recursiva deve preencher expansao_socios (nível 1) p/ o grafo atual
    dados = _rede_fake(monkeypatch)
    rede = om.expandir_rede(dados, profundidade=2, orcamento=50)
    nivel1 = {c: p for c, p in rede["pessoas"].items() if p["nivel"] == 1}
    assert "***1**|P1" in nivel1
    assert any(r == "33333333" for r in nivel1["***1**|P1"]["empresas"])


def test_construir_grafo_completa_cnpj_das_externas():
    dados = [{"cnpj": "11111111000111", "qsa": []}]
    expansao = {"x|FULANO": [{"cnpj": "37083255", "razao_social": "BRAIN CARE"}]}
    g = om.construir_grafo(dados, expansao)
    assert g["expansao_socios"]["x|FULANO"][0]["cnpj_completo"] == "37083255000175"


def test_aprofundar_rede_apenas_scp_e_limite(monkeypatch):
    # Evita rede: consultar_cnpj devolve QSA fake com a fonte conforme SCP/normal.
    def fake_consultar(cnpj, razao_social=None, preferir_gratis=False, somente_gratis=False):
        scp = "SCP" in (razao_social or "").upper().split()
        return {"razao_social": razao_social, "qsa": [], "fonte": "brasilapi" if scp else "cnpja"}
    monkeypatch.setattr(om, "consultar_cnpj", fake_consultar)

    grafo = {
        "empresas": [{"cnpj": "11111111000111"}],
        "expansao_socios": {
            "k": [
                {"cnpj": "33333333", "razao_social": "FOO SCP 01"},
                {"cnpj": "44444444", "razao_social": "BAR SCP 02"},
                {"cnpj": "55555555", "razao_social": "EMPRESA NORMAL LTDA"},
                {"cnpj": "11111111", "razao_social": "LICITANTE SCP"},  # é licitante → ignora
            ]
        },
    }
    # apenas_scp=True ignora a normal e a licitante; limite corta em 1
    out = om.aprofundar_rede(grafo, limite=1, apenas_scp=True)
    assert len(out) == 1
    assert all(v["fonte"] == "brasilapi" for v in out.values())

    out2 = om.aprofundar_rede(grafo, limite=10, apenas_scp=True)
    razoes = {v["razao_social"] for v in out2.values()}
    assert razoes == {"FOO SCP 01", "BAR SCP 02"}  # normal e licitante fora


def test_expandir_rede_gratis_usa_cache_de_reversa(monkeypatch):
    # Modo 100% gratuito reaproveita reversa já paga (cache SQLite) — sem custo.
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: (_ for _ in ()).throw(
                            AssertionError("não deveria pagar reversa")))
    cacheado = {"***1**|P1": [{"cnpj": "33333333", "razao_social": "INTER1",
                               "qualificacao": "Sócio"}]}
    monkeypatch.setattr(om.db, "reversa_cacheada",
                        lambda conn, chave, max_idade=None: cacheado.get(chave))
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        ({"razao_social": razao, "fonte": "brasilapi", "qsa": []}, False))
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "P1", "cpf_cnpj_socio": "***1**"}]}]
    rede = om.expandir_rede(dados, profundidade=2, orcamento=50,
                            conn=object(), somente_gratis=True)
    assert rede["consultas_pagas"] == 0
    assert rede["reversas_cache"] == 1
    assert "33333333" in rede["empresas"]      # rede cresceu só com o cache


def test_expandir_rede_paga_alimenta_cache(monkeypatch):
    salvos = {}
    monkeypatch.setattr(om.db, "reversa_cacheada", lambda conn, chave, max_idade=None: None)
    monkeypatch.setattr(om.db, "salvar_reversa",
                        lambda conn, chave, empresas: salvos.__setitem__(chave, empresas))
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None:
                        [{"cnpj": "44444444", "razao_social": "NOVA"}])
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": "P1", "cpf_cnpj_socio": "***1**"}]}]
    rede = om.expandir_rede(dados, profundidade=1, orcamento=50, conn=object())
    assert rede["consultas_pagas"] == 1
    assert salvos["***1**|P1"][0]["cnpj"] == "44444444"   # reversa paga foi cacheada


# --- expansão dirigida (sociedades-de-médicos com centenas de cotistas) ---------

def test_expansao_dirigida_licitante_com_qsa_gigante(monkeypatch):
    # Licitante com 120 cotistas: só quem tem controle (ou é PJ) ganha busca
    # reversa; cotista — mesmo recém-chegado — não consome orçamento.
    from datetime import date
    consultados = []
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: consultados.append(nome) or [])
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    recente = date.today().replace(day=1).isoformat()
    qsa = [{"nome_socio": f"COTISTA {i}", "cpf_cnpj_socio": f"***{i:03d}**",
            "qualificacao": "Sócio", "data_entrada": "2015-01-01"} for i in range(120)]
    qsa.append({"nome_socio": "CHEFE", "cpf_cnpj_socio": "***900**",
                "qualificacao": "Sócio-Administrador", "data_entrada": "2015-01-01"})
    qsa.append({"nome_socio": "NOVATO", "cpf_cnpj_socio": "***901**",
                "qualificacao": "Sócio", "data_entrada": recente})
    dados = [{"cnpj": "11111111000111", "razao_social": "POOL MEDICO", "qsa": qsa}]
    rede = om.expandir_rede(dados, profundidade=1, orcamento=500)
    assert consultados == ["CHEFE"]     # em pooling: só controle; ingresso recente não basta
    assert "NOVATO" not in consultados
    assert rede["consultas_pagas"] == len(consultados)


def test_teto_de_pessoas_nao_aborta_reversa(monkeypatch):
    # Bater no MAX_PESSOAS_REDE marca truncado, mas a reversa dos já incluídos roda.
    consultados = []
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: consultados.append(nome) or [])
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    monkeypatch.setattr(om, "MAX_PESSOAS_REDE", 3)
    dados = [{"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [
        {"nome_socio": f"P{i}", "cpf_cnpj_socio": f"***{i}**", "qualificacao": "Sócio-Administrador"}
        for i in range(6)]}]
    rede = om.expandir_rede(dados, profundidade=1, orcamento=50)
    assert rede["truncado"] is True
    assert len(consultados) == 3


def test_prioridade_socio():
    assert om._prioridade_socio({"qualificacao": "Sócio-Administrador"}, 2) == 5
    assert om._prioridade_socio({"qualificacao": "Sócio"}, 200) == -5
    assert om._prioridade_socio({"qualificacao": "Sócio Ostensivo"}, 200) == 3


def test_fronteira_prioriza_empresa_que_liga_dois_licitantes(monkeypatch):
    # Nível 1 descobre 3 externas; só MAX_FRONTEIRA_NIVEL=1 ganha ficha — deve
    # ser a que conecta ALFA e BETA, não a que só um cotista trouxe.
    fichas = []
    monkeypatch.setattr(om, "MAX_FRONTEIRA_NIVEL", 1)
    monkeypatch.setattr(om, "PAUSA_REVERSA", 0)
    reversa = {"A1": [{"cnpj": "77777777", "razao_social": "PONTE"}, {"cnpj": "55555555", "razao_social": "SO A"}],
               "B1": [{"cnpj": "77777777", "razao_social": "PONTE"}, {"cnpj": "66666666", "razao_social": "SO B"}]}
    monkeypatch.setattr(om, "buscar_empresas_do_socio",
                        lambda nome, cpf_parcial=None: reversa.get(nome, []))
    monkeypatch.setattr(om, "_cnpj_com_cache",
                        lambda conn, cnpj, razao, preferir_gratis=False, somente_gratis=False:
                        (fichas.append(cnpj) or {"razao_social": razao, "fonte": "brasilapi", "qsa": []}, False))
    dados = [
        {"cnpj": "11111111000111", "razao_social": "ALFA", "qsa": [{"nome_socio": "A1", "cpf_cnpj_socio": "***1**", "qualificacao": "Sócio"}]},
        {"cnpj": "22222222000122", "razao_social": "BETA", "qsa": [{"nome_socio": "B1", "cpf_cnpj_socio": "***2**", "qualificacao": "Sócio"}]},
    ]
    rede = om.expandir_rede(dados, profundidade=2, orcamento=50)
    assert fichas == ["77777777000177"] or fichas[0].startswith("77777777")
    assert "55555555" in rede["empresas"] and rede["empresas"]["55555555"]["qsa"] is None


def test_fronteira_cota_por_pessoa_e_scp_por_ultimo():
    # Uma administradora com 8 SCPs não pode ocupar a fronteira inteira; a
    # externa trazida por outra pessoa entra antes do 6º clone.
    pessoas = {"adm": {"nome": "ADM", "nivel": 1, "prioridade": 3,
                       "empresas": {"11111111": "Sócio-Administrador",
                                    **{f"5000000{i}": "Administrador" for i in range(8)}}},
               "cot": {"nome": "COT", "nivel": 1, "prioridade": 0,
                       "empresas": {"22222222": "Sócio", "60000000": "Sócio"}}}
    empresas = {f"5000000{i}": {"razao_social": f"X SERVICOS SCP {i}"} for i in range(8)}
    empresas["60000000"] = {"razao_social": "CLINICA NORMAL LTDA"}
    raizes = {"11111111": {}, "22222222": {}}
    ordem = om._selecionar_fronteira(list(empresas), pessoas, raizes, empresas)
    assert ordem[0] == "60000000"                      # SCP penalizada, normal vai primeiro
    assert ordem.index("60000000") < om.MAX_FRONTEIRA_POR_PESSOA + 1
    # os 8 clones: só MAX_FRONTEIRA_POR_PESSOA ficam antes do "resto"
    escolhidas_scp = [r for r in ordem[:om.MAX_FRONTEIRA_POR_PESSOA + 1] if r.startswith("5")]
    assert len(escolhidas_scp) == om.MAX_FRONTEIRA_POR_PESSOA


def test_selecao_de_socios_tem_teto_mesmo_com_ingresso_recente():
    # 300 cotistas que entraram mês passado num pooling: NÃO podem virar 300
    # buscas reversas (custou 200 consultas no PE 047). Controle entra sempre.
    from datetime import date
    recente = date.today().replace(day=1).isoformat()
    qsa = [{"nome_socio": f"C{i}", "cpf_cnpj_socio": f"***{i:03d}**", "qualificacao": "Sócio",
            "data_entrada": recente} for i in range(300)]
    qsa += [{"nome_socio": f"ADM{i}", "cpf_cnpj_socio": f"***9{i:02d}**", "qualificacao": "Sócio-Administrador",
             "data_entrada": "2015-01-01"} for i in range(3)]
    sel = om._selecionar_socios(qsa)
    assert len(sel) <= om.MAX_QSA_EXPANSAO + 3
    assert all(any(s["nome_socio"] == f"ADM{i}" for s in sel) for i in range(3))
