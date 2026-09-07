"""
Skill: scoring_conluio
Regras determinísticas baseadas na metodologia do CADE.
Totalmente determinístico: mesmo grafo → mesmo score (sem LLM).
"""
import re
import unicodedata
from datetime import datetime

RULESET_VERSION = "scoring_conluio.v9"  # + Econodata: capacidade vs lance, porte estimado vs ME/EPP, dívida União
# Externa com mais sócios que isto não vira "ponte"; e no máximo N alertas de ponte.
MAX_QSA_PONTE = 30
# Regra 13: lance anual >= N x faturamento estimado dispara "capacidade incompatível".
CAPACIDADE_FATOR = 3.0
MAX_ALERTAS_PONTE = 25
JANELA_ABERTURA_DIAS = 90    # aberturas dentro desta janela são consideradas próximas
LIMIAR_COBERTURA = 0.005     # lances com diferença relativa <= 0.5% → lance de cobertura
PASSO_REDONDO = 1000         # valor "redondo" = múltiplo de R$ 1.000 sem centavos

# Provedores de e-mail genéricos: compartilhá-los NÃO é sinal de vínculo.
PROVEDORES_GENERICOS = {
    "gmail.com", "hotmail.com", "outlook.com", "outlook.com.br", "hotmail.com.br",
    "yahoo.com", "yahoo.com.br", "live.com", "icloud.com", "bol.com.br",
    "uol.com.br", "terra.com.br", "globo.com", "ig.com.br", "msn.com",
}


# Cargos que conferem poder de administração/controle. Um sócio que é
# administrador em DUAS licitantes é elo bem mais forte para questionar conluio
# do que um mero cotista — daí a regra dedicada com peso maior.
_RE_ADMIN = re.compile(
    r"administrador|administradora|diretor|diretora|presidente|gerente|titular",
    re.IGNORECASE,
)


def _e_administrador(qualificacao: str) -> bool:
    """True se a qualificação do sócio indica poder de administração/controle."""
    return bool(_RE_ADMIN.search(qualificacao or ""))


_RE_VENCEDOR = re.compile(
    r"vencedor|1[ºo°]\s*lugar|primeiro\s+(?:lugar|colocad)|adjudicat|homologad",
    re.IGNORECASE)

# Frases que NEGAM a vitória e devem prevalecer sobre um match positivo — evita
# ler "não homologado" ou "primeiro colocado desclassificado" como vencedor
# (o que dispararia um falso `vencedor_irregular`).
_RE_NAO_VENCEDOR = re.compile(
    r"n[ãa]o\s+(?:foi\s+|é\s+)?(?:o\s+|a\s+)?(?:vencedor|homologad|adjudicat|primeiro)"
    r"|desclassificad|inabilitad|desabilitad|reprovad|perdedor|derrotad",
    re.IGNORECASE)


def _e_vencedor(resultado: str) -> bool:
    """True se o campo 'resultado' indica que a empresa venceu o certame."""
    r = resultado or ""
    if _RE_NAO_VENCEDOR.search(r):
        return False
    return bool(_RE_VENCEDOR.search(r))


PESOS = {
    "socio_administrador_em_comum": 45,
    "socio_em_comum": 35,
    "vencedor_irregular": 30,
    "conexao_indireta": 15,
    "rede_externa_compartilhada": 25,
    "mesmo_dono_dominio": 25,
    "ponte_externa_aprofundada": 20,
    "mesmo_endereco": 20,
    "mesmo_telefone": 20,
    # Econodata (estimativas — pesos menores que vínculo societário)
    "capacidade_incompativel": 15,
    "porte_estimado_vs_declarado": 10,
    "divida_uniao": 10,
    "mesmo_email_dominio": 15,
    "cnpj_sequencial": 15,
    "abertura_proxima": 10,
    "mesmo_contador": 10,
    "lance_redondo": 5,
    "subcontratacao_perdedor": 5,
}

SCORE_CRITICO = 50
SCORE_ALTO = 30
SCORE_MEDIO = 15


def calcular_score(grafo: dict) -> dict:
    """
    Calcula score de conluio para o conjunto de licitantes.
    Retorna score, nível de risco, alertas e justificativas.
    """
    alertas = []
    score = 0

    empresas = grafo.get("empresas", [])
    vinculos = grafo.get("vinculos_suspeitos", [])

    # Regra 1: Sócio em comum — administrador em ambas pesa mais (vínculo de controle).
    for vinculo in vinculos:
        emp = vinculo["empresas"]
        quals = vinculo.get("qualificacoes") or {}
        cargos = ", ".join(
            f"{q}" for q in dict.fromkeys(quals.values()) if q
        )
        if vinculo.get("admin_em_todas"):
            tipo = "socio_administrador_em_comum"
            desc = (f"Sócio ADMINISTRADOR '{vinculo['socio']}' em {len(emp)} licitantes "
                    f"(poder de controle nas duas — elo forte para questionar): "
                    f"{', '.join(emp)}" + (f". Cargos: {cargos}" if cargos else ""))
        else:
            tipo = "socio_em_comum"
            desc = (f"Sócio '{vinculo['socio']}' aparece em {len(emp)} empresas licitantes: "
                    f"{', '.join(emp)}" + (f". Cargos: {cargos}" if cargos else ""))
        alertas.append({"tipo": tipo, "peso": PESOS[tipo], "descricao": desc, "empresas": emp})
        score += PESOS[tipo]

    # Regra 2: Mesmo endereço entre licitantes.
    # Normaliza para forma canônica (sem acento/pontuação, caixa única, espaços
    # colapsados) para não dar falso-negativo entre fontes diferentes (CNPJá × BrasilAPI).
    enderecos = {}
    for emp in empresas:
        end = _normalizar_endereco(emp.get("endereco", ""))
        if end:
            enderecos.setdefault(end, []).append(emp.get("cnpj", ""))
    for end, cnpjs in enderecos.items():
        if len(cnpjs) > 1:
            alertas.append({
                "tipo": "mesmo_endereco",
                "peso": PESOS["mesmo_endereco"],
                "descricao": f"Mesmo endereço entre licitantes: {end}",
                "empresas": cnpjs
            })
            score += PESOS["mesmo_endereco"]

    # Regra 3: CNPJs sequenciais (8 primeiros dígitos próximos).
    # Só considera empresas com raiz numérica de 8 dígitos; CNPJs vazios/ilegíveis
    # (campo null da extração) são ignorados para não derrubar o pipeline em int().
    # Dedup por raiz: matriz e filiais compartilham a mesma raiz de 8 dígitos e
    # são a MESMA empresa — não são dois licitantes com CNPJs próximos.
    raizes_por_raiz = {}
    for emp in empresas:
        raiz = _so_digitos(emp.get("cnpj", ""))[:8]
        if len(raiz) == 8:
            raizes_por_raiz.setdefault(raiz, emp.get("cnpj", ""))
    raizes_sorted = sorted(raizes_por_raiz.items(), key=lambda x: x[0])
    for i in range(len(raizes_sorted) - 1):
        # 0 < diff: raízes idênticas (matriz/filial) já foram deduplicadas, mas a
        # guarda deixa explícito que "sequencial" exige raízes DISTINTAS e próximas.
        diff = abs(int(raizes_sorted[i][0]) - int(raizes_sorted[i+1][0]))
        if 0 < diff < 1000:
            alertas.append({
                "tipo": "cnpj_sequencial",
                "peso": PESOS["cnpj_sequencial"],
                "descricao": f"CNPJs possivelmente sequenciais: {raizes_sorted[i][1]} e {raizes_sorted[i+1][1]}",
                "empresas": [raizes_sorted[i][1], raizes_sorted[i+1][1]]
            })
            score += PESOS["cnpj_sequencial"]

    # Regra 4: Rede externa compartilhada (busca reversa de sócios).
    # Cruza a expansão da busca reversa com o índice de sócios: se uma empresa
    # de FORA do edital concentra sócios de dois ou mais licitantes distintos,
    # há um vínculo oculto que os licitantes não declaram entre si.
    socios_index = grafo.get("socios_index", {})
    expansao = grafo.get("expansao_socios", {})
    # A busca reversa devolve raiz de CNPJ (8 dígitos); comparamos por raiz.
    raizes_licitantes = {_so_digitos(e.get("cnpj", ""))[:8] for e in empresas}
    externas_idx = {}  # raiz_externa → {"razao", "licitantes": set, "socios": set}
    for chave, externas in expansao.items():
        licitantes_do_socio = socios_index.get(chave, [])
        if not licitantes_do_socio:
            continue
        nome_socio = chave.split("|", 1)[1] if "|" in chave else chave
        for ext in externas:
            cnpj_ext = _so_digitos(ext.get("cnpj", ""))[:8]
            # Ignora empresas do próprio edital — já cobertas por outras regras.
            if not cnpj_ext or cnpj_ext in raizes_licitantes:
                continue
            reg = externas_idx.setdefault(cnpj_ext, {
                "razao": ext.get("razao_social", ""),
                "licitantes": set(),
                "socios": set(),
            })
            reg["licitantes"].update(licitantes_do_socio)
            reg["socios"].add(nome_socio)
    for cnpj_ext, reg in externas_idx.items():
        if len(reg["licitantes"]) > 1:
            alertas.append({
                "tipo": "rede_externa_compartilhada",
                "peso": PESOS["rede_externa_compartilhada"],
                "descricao": (
                    f"Empresa externa '{reg['razao'] or cnpj_ext}' ({cnpj_ext}) "
                    f"conecta {len(reg['licitantes'])} licitantes via sócios: "
                    f"{', '.join(sorted(reg['socios']))}"
                ),
                "empresas": sorted(reg["licitantes"]),
                "empresa_externa": cnpj_ext
            })
            score += PESOS["rede_externa_compartilhada"]

    # Regra 5: Abertura próxima — empresas constituídas em datas muito próximas
    # podem indicar criação coordenada de licitantes "de fachada".
    datas = []
    for emp in empresas:
        d = _parse_data(emp.get("data_abertura"))
        if d:
            datas.append((d, emp.get("cnpj", "")))
    datas.sort(key=lambda x: x[0])
    for i in range(len(datas) - 1):
        delta = abs((datas[i][0] - datas[i + 1][0]).days)
        if delta <= JANELA_ABERTURA_DIAS:
            alertas.append({
                "tipo": "abertura_proxima",
                "peso": PESOS["abertura_proxima"],
                "descricao": (
                    f"Aberturas próximas ({delta} dias) entre {datas[i][1]} "
                    f"({datas[i][0].isoformat()}) e {datas[i+1][1]} "
                    f"({datas[i+1][0].isoformat()})"
                ),
                "empresas": [datas[i][1], datas[i + 1][1]]
            })
            score += PESOS["abertura_proxima"]

    # Regra 6: Ponte via aprofundamento — sócio (pessoa/empresa) que aparece em
    # empresas externas aprofundadas (ex.: SCPs) ligadas a 2+ licitantes distintos.
    # Capta vínculo oculto de 2º nível (ex.: mesma pessoa em SCPs de licitantes
    # diferentes). Só roda quando o aprofundamento foi executado.
    aprof = grafo.get("aprofundamento", {})
    if aprof:
        cnpjs_lic = {_so_digitos(e.get("cnpj", "")): e.get("razao_social", "") for e in empresas}
        # Chave pessoa = CPF mascarado + nome: só nome dá homônimo em pooling
        # médico com centenas de cotistas (foi o que gerou 6.6k falsos alertas
        # no PE 047/2026 CPSVTP).
        socios_lic = {}
        for e in empresas:
            for s in e.get("qsa", []):
                nm = (s.get("nome_socio", "") or "").upper()
                doc = _so_digitos(s.get("cpf_cnpj_socio", ""))
                if nm:
                    socios_lic[f"{doc}|{nm}"] = e.get("razao_social", "")

        def _chave_pessoa(s):
            nm = (s.get("nome_socio", "") or "").upper()
            doc = _so_digitos(s.get("cpf_cnpj_socio", ""))
            return doc, nm, f"{doc}|{nm}"

        def _assoc_licitantes(qsa):
            lic = set()
            for s in qsa:
                doc, nm, k = _chave_pessoa(s)
                if doc and doc in cnpjs_lic:
                    lic.add(cnpjs_lic[doc])
                elif nm and k in socios_lic:
                    lic.add(socios_lic[k])
            return lic

        pontes = {}
        for info in aprof.values():
            qsa = info.get("qsa", []) or []
            # Externa com QSA gigante (cooperativa/pooling) não é ponte: todo
            # mundo está lá, o vínculo não diz nada.
            if len(qsa) > MAX_QSA_PONTE:
                continue
            lic = _assoc_licitantes(qsa)
            if not lic:
                continue
            for s in qsa:
                doc, nm, k = _chave_pessoa(s)
                if doc and doc in cnpjs_lic:
                    continue  # o próprio licitante não é "sócio-ponte"
                if not nm and not doc:
                    continue
                if k in socios_lic:
                    continue  # sócio direto de licitante já é coberto pelas regras 1/4
                reg = pontes.setdefault(k, {"nome": nm or doc, "licitantes": set(), "externas": set()})
                reg["licitantes"] |= lic
                reg["externas"].add(info.get("razao_social", ""))
        achados = sorted((r for r in pontes.values() if len(r["licitantes"]) >= 2),
                         key=lambda r: (len(r["licitantes"]), len(r["externas"])), reverse=True)
        for reg in achados[:MAX_ALERTAS_PONTE]:
            alertas.append({
                "tipo": "ponte_externa_aprofundada",
                "peso": PESOS["ponte_externa_aprofundada"],
                "descricao": (
                    f"'{reg['nome']}' conecta {len(reg['licitantes'])} licitantes "
                    f"via empresas externas aprofundadas (SCPs): "
                    f"{', '.join(sorted(reg['externas'])[:4])}"
                ),
                "empresas": sorted(reg["licitantes"]),
            })
            score += PESOS["ponte_externa_aprofundada"]
        if len(achados) > MAX_ALERTAS_PONTE:
            alertas.append({
                "tipo": "ponte_externa_aprofundada",
                "peso": 0,
                "descricao": (f"+{len(achados) - MAX_ALERTAS_PONTE} outras pontes externas "
                              f"omitidas (rede densa — ver rede_profunda no artefato)"),
                "empresas": [],
            })

    # Regra 7: Lance de cobertura / valores redondos.
    # - Cobertura: dois lances quase idênticos (diferença relativa <= 0,5%)
    #   sugerem proposta "de cobertura" combinada.
    # - Redondos: dois ou mais lances em valores redondos (múltiplos de R$1.000
    #   sem centavos) é um padrão atípico para propostas reais.
    lances = []
    for emp in empresas:
        v = _parse_valor(emp.get("lance"))
        if v and v > 0:
            lances.append((v, emp.get("cnpj", "")))

    lances_ord = sorted(lances, key=lambda x: x[0])
    for i in range(len(lances_ord) - 1):
        a, ca = lances_ord[i]
        b, cb = lances_ord[i + 1]
        if abs(a - b) / max(a, b) <= LIMIAR_COBERTURA:
            alertas.append({
                "tipo": "lance_cobertura",
                "peso": PESOS["lance_redondo"],
                "descricao": (
                    f"Lances quase idênticos (dif. {abs(a-b)/max(a,b)*100:.2f}%): "
                    f"{ca} (R$ {a:,.2f}) e {cb} (R$ {b:,.2f})"
                ),
                "empresas": [ca, cb],
            })
            score += PESOS["lance_redondo"]

    redondos = [(v, c) for v, c in lances if v == int(v) and int(v) % PASSO_REDONDO == 0]
    if len(redondos) >= 2:
        alertas.append({
            "tipo": "lance_redondo",
            "peso": PESOS["lance_redondo"],
            "descricao": (
                "Múltiplos lances em valores redondos (múltiplos de "
                f"R$ {PASSO_REDONDO:,}): " + ", ".join(f"{c} (R$ {v:,.2f})" for v, c in redondos)
            ),
            "empresas": [c for _, c in redondos],
        })
        score += PESOS["lance_redondo"]

    # Regra 8: Mesmo telefone entre licitantes.
    telefones = {}
    for emp in empresas:
        for t in [emp.get("telefone", "")] + list(emp.get("telefones_extra") or []):
            tel = _so_digitos(t)
            if len(tel) >= 8:
                telefones.setdefault(tel, set()).add(emp.get("cnpj", ""))
    for tel, cnpjs in telefones.items():
        if len(cnpjs) > 1:
            alertas.append({
                "tipo": "mesmo_telefone",
                "peso": PESOS["mesmo_telefone"],
                "descricao": f"Mesmo telefone entre licitantes: {tel}",
                "empresas": sorted(cnpjs),
            })
            score += PESOS["mesmo_telefone"]

    # Regra 9: Mesmo domínio de e-mail (ignorando provedores genéricos).
    dominios = {}
    for emp in empresas:
        for m in [emp.get("email", "")] + list(emp.get("emails_extra") or []):
            d = _dominio_email(m)
            if d and d not in PROVEDORES_GENERICOS:
                dominios.setdefault(d, set()).add(emp.get("cnpj", ""))
    for d, cnpjs in dominios.items():
        if len(cnpjs) > 1:
            alertas.append({
                "tipo": "mesmo_email_dominio",
                "peso": PESOS["mesmo_email_dominio"],
                "descricao": f"Mesmo domínio de e-mail entre licitantes: @{d}",
                "empresas": sorted(cnpjs),
            })
            score += PESOS["mesmo_email_dominio"]

    # Regra 10: Mesmo dono de domínio (registro.br) — depende do enriquecimento
    # (campo dominio_dono); sem ele, a regra simplesmente não dispara.
    donos = {}
    for emp in empresas:
        dono = (emp.get("dominio_dono") or "").strip()
        if dono:
            reg = donos.setdefault(dono, {"cnpjs": set(), "nome": ""})
            reg["cnpjs"].add(emp.get("cnpj", ""))
            if not reg["nome"] and emp.get("dominio_dono_nome"):
                reg["nome"] = emp["dominio_dono_nome"]
    for dono, reg in donos.items():
        if len(reg["cnpjs"]) > 1:
            rotulo = f"{reg['nome']} ({dono})" if reg["nome"] else dono
            alertas.append({
                "tipo": "mesmo_dono_dominio",
                "peso": PESOS["mesmo_dono_dominio"],
                "descricao": f"Mesmo titular de domínio (registro.br) entre licitantes: {rotulo}",
                "empresas": sorted(reg["cnpjs"]),
            })
            score += PESOS["mesmo_dono_dominio"]

    # Regra 11: Vencedor com regularidade fiscal irregular — depende do
    # enriquecimento de certidões (campo regularidade_fiscal); sem ele não dispara.
    # Vencer estando irregular indica que deveria ter sido inabilitado (favorecimento).
    for emp in empresas:
        reg = emp.get("regularidade_fiscal") or {}
        if reg.get("regular") is False and _e_vencedor(emp.get("resultado")):
            motivos = []
            if reg.get("irregulares"):
                motivos.append("irregular em: " + ", ".join(reg["irregulares"]))
            if reg.get("vencidas"):
                motivos.append("vencida(s): " + ", ".join(reg["vencidas"]))
            detalhe = ("; ".join(motivos)) or "regularidade fiscal irregular"
            nome = emp.get("razao_social") or emp.get("cnpj") or "Licitante"
            alertas.append({
                "tipo": "vencedor_irregular",
                "peso": PESOS["vencedor_irregular"],
                "descricao": (f"{nome} venceu com regularidade fiscal irregular "
                              f"({detalhe}) — deveria ter sido inabilitada (favorecimento)."),
                "empresas": [emp.get("cnpj", "")],
            })
            score += PESOS["vencedor_irregular"]

    # Regras 13-15 (Econodata, quando enriquecido): estimativas de mercado —
    # indício para diligência, não prova; por isso pesos menores.
    for emp in empresas:
        eco = emp.get("econodata") or {}
        if not eco:
            continue
        nome = emp.get("razao_social", emp.get("cnpj", ""))
        lance = _parse_valor(emp.get("lance"))
        fat = eco.get("faturamento_estimado")
        # Regra 13: lance anual muito acima da capacidade estimada (faturamento).
        if lance and fat and lance >= CAPACIDADE_FATOR * fat:
            alertas.append({
                "tipo": "capacidade_incompativel",
                "peso": PESOS["capacidade_incompativel"],
                "descricao": (f"{nome}: lance R$ {lance:,.2f} é {lance / fat:.1f}x o faturamento "
                              f"estimado (R$ {fat:,.0f}, {eco.get('faturamento_origem')}); "
                              f"funcionários estimados: {eco.get('funcionarios_estimado')}. "
                              f"Indício de inexequibilidade/incapacidade — pedir diligência."),
                "empresas": [emp.get("cnpj", "")],
            })
            score += PESOS["capacidade_incompativel"]
        # Regra 14: declarou ME/EPP mas porte estimado é MÉDIO/GRANDE.
        decl = str(emp.get("me_epp_declarado", "")).upper() in ("S", "SIM", "TRUE", "1")
        if decl and (eco.get("porte_estimado") or "").upper() in ("MEDIO", "GRANDE"):
            alertas.append({
                "tipo": "porte_estimado_vs_declarado",
                "peso": PESOS["porte_estimado_vs_declarado"],
                "descricao": (f"{nome}: declarou ME/EPP, mas porte estimado é "
                              f"{eco.get('porte_estimado')} (faturamento estimado R$ {fat or 0:,.0f}). "
                              f"Diligência sobre o enquadramento da LC 123/2006."),
                "empresas": [emp.get("cnpj", "")],
            })
            score += PESOS["porte_estimado_vs_declarado"]
        # Regra 15: dívida ativa com a União (regularidade fiscal).
        if (eco.get("divida_uniao_total") or 0) > 0:
            alertas.append({
                "tipo": "divida_uniao",
                "peso": PESOS["divida_uniao"],
                "descricao": (f"{nome}: dívida ativa com a União de R$ {eco['divida_uniao_total']:,.2f} "
                              f"(desde {eco.get('divida_uniao_desde')}). Conferir CND federal na habilitação."),
                "empresas": [emp.get("cnpj", "")],
            })
            score += PESOS["divida_uniao"]

    # Regra 12: Conexão indireta entre licitantes via rede profunda — caminhos de
    # 6+ saltos (licitante→sócio→empresa→sócio→empresa→sócio→licitante), que só a
    # expansão recursiva encontra. 4 saltos já é coberto por rede_externa_compartilhada.
    rede = grafo.get("rede_profunda") or {}
    for cx in rede.get("conexoes_indiretas", []):
        if (cx.get("saltos") or 0) < 6:
            continue
        nomes = cx.get("par_nomes") or cx.get("par") or []
        caminho = " → ".join(cx.get("caminho", []))
        alertas.append({
            "tipo": "conexao_indireta",
            "peso": PESOS["conexao_indireta"],
            "descricao": (f"Conexão indireta ({cx['saltos']} saltos) entre "
                          f"{' e '.join(nomes)} via: {caminho}"),
            "empresas": cx.get("par", []),
        })
        score += PESOS["conexao_indireta"]

    # Classificação usa o score bruto (aditivo); score_geral é normalizado a 0–100
    # para exibição, mas score_bruto preserva o valor real para auditoria.
    nivel = _classificar_nivel(score)

    return {
        "score_geral": min(score, 100),
        "score_bruto": score,
        "nivel_risco": nivel,
        "alertas": alertas,
        "total_alertas": len(alertas),
        "ruleset_version": RULESET_VERSION
    }


def _so_digitos(valor: str) -> str:
    """Normaliza um CNPJ/CPF para apenas dígitos (formato canônico de comparação)."""
    return "".join(c for c in (valor or "") if c.isdigit())


def _normalizar_endereco(valor: str) -> str:
    """
    Forma canônica de um endereço: sem acentos, caixa única, só alfanumérico,
    espaços colapsados. Reduz falso-negativo entre fontes com formatos distintos.
    """
    s = unicodedata.normalize("NFKD", valor or "").encode("ascii", "ignore").decode()
    s = "".join(ch if ch.isalnum() else " " for ch in s.upper())
    return " ".join(s.split())


def _dominio_email(email: str) -> str:
    """Extrai o domínio (minúsculo) de um e-mail; '' se inválido."""
    s = (email or "").strip().lower()
    if "@" not in s:
        return ""
    return s.rsplit("@", 1)[1].strip()


def _parse_valor(valor) -> float:
    """
    Converte um lance em float. Aceita formato BR ('R$ 1.234.567,89') e número.
    Retorna None se não houver valor numérico reconhecível.
    """
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    s = re.sub(r"[^0-9,\.]", "", str(valor))
    if not s:
        return None
    s = s.replace(".", "").replace(",", ".")  # BR: . milhar, , decimal
    try:
        return float(s)
    except ValueError:
        return None


def _parse_data(valor: str):
    """Converte data ISO (AAAA-MM-DD) ou BR (DD/MM/AAAA) em date; None se inválida."""
    s = (valor or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _classificar_nivel(score: int) -> str:
    if score >= SCORE_CRITICO:
        return "CRÍTICO"
    elif score >= SCORE_ALTO:
        return "ALTO"
    elif score >= SCORE_MEDIO:
        return "MÉDIO"
    return "BAIXO"
