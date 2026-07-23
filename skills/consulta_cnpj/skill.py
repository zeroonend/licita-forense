"""
Skill: consulta_cnpj
Wrapper da CNPJá API — retorna dados completos da empresa + QSA.
Fallback para BrasilAPI se CNPJá falhar.

Duas edições da CNPJá (https://cnpja.com/api):
- comercial (api.cnpja.com, paga, CNPJA_API_KEY) — QSA em tempo real;
- aberta (open.cnpja.com, gratuita, sem chave, ~5 req/min) — mesmo formato de
  resposta, dados de cache público. Traz e-mail/telefone, que a BrasilAPI não
  tem — no modo gratuito é ela que mantém as regras de domínio funcionando.

Roteamento por economia: empresas SCP (Sociedade em Conta de Participação)
consultam primeiro as fontes gratuitas, economizando créditos da comercial.
"""
import os
import re
from dotenv import load_dotenv
load_dotenv()

import cache

CNPJA_KEY = os.getenv("CNPJA_API_KEY")
CNPJA_BASE = "https://api.cnpja.com"
CNPJA_OPEN_BASE = "https://open.cnpja.com"
BRASILAPI_BASE = "https://brasilapi.com.br/api/cnpj/v1"

_RE_SCP = re.compile(r"\bSCP\b", re.IGNORECASE)


def consultar_cnpj(cnpj: str, razao_social: str = None, preferir_gratis: bool = False,
                   somente_gratis: bool = False) -> dict:
    """
    Consulta dados de uma empresa pelo CNPJ.

    Por padrão tenta CNPJá comercial primeiro (QSA mais rico) e cai para as
    fontes gratuitas (CNPJá aberta, depois BrasilAPI).
    Com `preferir_gratis=True` (ou razão social indicando SCP), inverte a ordem:
    BrasilAPI primeiro (grátis e sem rate limit — é o caminho do volume, na
    expansão recursiva da rede), CNPJá comercial como fallback.
    Com `somente_gratis=True`, zero custo e sem fallback pago: CNPJá aberta
    primeiro (traz e-mail — regras de domínio funcionam), BrasilAPI na falha.
    """
    cnpj_limpo = _limpar_cnpj(cnpj)

    if somente_gratis:
        try:
            return _consultar_cnpja_open(cnpj_limpo)
        except Exception as e:
            print(f"      [CNPJá aberta falhou: {e}] — tentando BrasilAPI...")
            return _consultar_brasilapi(cnpj_limpo)

    if preferir_gratis or _e_scp(razao_social):
        if _e_scp(razao_social):
            print("      [SCP detectada — priorizando BrasilAPI (grátis)]")
        try:
            return _consultar_brasilapi(cnpj_limpo)
        except Exception as e:
            print(f"      [BrasilAPI falhou: {e}] — tentando CNPJá...")
            return _consultar_cnpja(cnpj_limpo)

    try:
        return _consultar_cnpja(cnpj_limpo)
    except Exception as e:
        print(f"      [CNPJá comercial falhou: {e}] — tentando CNPJá aberta...")
        try:
            return _consultar_cnpja_open(cnpj_limpo)
        except Exception as e2:
            print(f"      [CNPJá aberta falhou: {e2}] — tentando BrasilAPI...")
            return _consultar_brasilapi(cnpj_limpo)


def _e_scp(razao_social: str) -> bool:
    """True se a razão social contém o marcador 'SCP' como palavra isolada."""
    return bool(_RE_SCP.search(razao_social or ""))


def _limpar_cnpj(cnpj: str) -> str:
    return "".join(c for c in (cnpj or "") if c.isdigit())


def _consultar_cnpja(cnpj: str) -> dict:
    if not CNPJA_KEY:
        raise RuntimeError("CNPJA_API_KEY não configurada (verifique o .env)")
    headers = {"Authorization": CNPJA_KEY}
    data, _ = cache.http_get(f"{CNPJA_BASE}/office/{cnpj}", headers=headers)
    return _corrigir_texto(_normalizar_cnpja(data))


def _consultar_cnpja_open(cnpj: str) -> dict:
    """Edição aberta da CNPJá: gratuita, sem chave, mesmo formato da comercial."""
    data, _ = cache.http_get(f"{CNPJA_OPEN_BASE}/office/{cnpj}")
    ficha = _corrigir_texto(_normalizar_cnpja(data))
    ficha["fonte"] = "cnpja_open"
    return ficha


def _consultar_brasilapi(cnpj: str) -> dict:
    data, _ = cache.http_get(f"{BRASILAPI_BASE}/{cnpj}")
    return _corrigir_texto(_normalizar_brasilapi(data))


def _corrigir_texto(obj):
    """
    Conserta mojibake (UTF-8 lido como latin-1: 'SÃ³cio' → 'Sócio') que algumas
    fontes devolvem, recursivamente em dicts/listas. Best-effort: se a
    reconversão falhar, mantém o texto original.
    """
    if isinstance(obj, str):
        if "Ã" not in obj and "Â" not in obj:
            return obj
        try:
            return obj.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return obj
    if isinstance(obj, list):
        return [_corrigir_texto(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _corrigir_texto(v) for k, v in obj.items()}
    return obj


def _normalizar_cnpja(data: dict) -> dict:
    """Normaliza resposta CNPJá para formato interno."""
    company = data.get("company", {})
    return {
        "cnpj": data.get("taxId", ""),
        "razao_social": company.get("name", ""),
        "nome_fantasia": data.get("alias", ""),
        "situacao": data.get("status", {}).get("text", ""),
        "data_abertura": data.get("founded", ""),
        "natureza_juridica": company.get("nature", {}).get("text", ""),
        "capital_social": company.get("equity", 0),
        "cnae_principal": data.get("mainActivity", {}).get("text", ""),
        "endereco": _montar_endereco(data.get("address", {})),
        "uf": data.get("address", {}).get("state", ""),
        "telefone": _extrair_telefone(data.get("phones", [])),
        "email": _extrair_email(data.get("emails", [])),
        "qsa": _extrair_qsa_cnpja(company.get("members", [])),
        "fonte": "cnpja"
    }


def _normalizar_brasilapi(data: dict) -> dict:
    """Normaliza resposta BrasilAPI para formato interno."""
    return {
        "cnpj": data.get("cnpj", ""),
        "razao_social": data.get("razao_social", ""),
        "nome_fantasia": data.get("nome_fantasia", ""),
        "situacao": data.get("descricao_situacao_cadastral", ""),
        "data_abertura": data.get("data_inicio_atividade", ""),
        "natureza_juridica": data.get("descricao_natureza_juridica", ""),
        "capital_social": data.get("capital_social", 0),
        "cnae_principal": data.get("cnae_fiscal_descricao", ""),
        "endereco": f"{data.get('logradouro','')}, {data.get('numero','')}, {data.get('municipio','')}/{data.get('uf','')}",
        "uf": data.get("uf", ""),
        "telefone": data.get("ddd_telefone_1", ""),
        "email": None,
        "qsa": _extrair_qsa_brasilapi(data.get("qsa", [])),
        "fonte": "brasilapi"
    }


def _montar_endereco(addr: dict) -> str:
    partes = [addr.get("street",""), addr.get("number",""), addr.get("city",""), addr.get("state","")]
    return ", ".join(p for p in partes if p)


def _extrair_telefone(phones: list) -> str:
    return phones[0].get("number","") if phones else ""


def _extrair_email(emails: list) -> str:
    return emails[0].get("address","") if emails else ""


def _extrair_qsa_cnpja(members: list) -> list:
    return [
        {
            "nome_socio": m.get("person", {}).get("name", ""),
            "cpf_cnpj_socio": m.get("person", {}).get("taxId", ""),
            "qualificacao": m.get("role", {}).get("text", ""),
            "data_entrada": m.get("since", "")
        }
        for m in members
    ]


def _extrair_qsa_brasilapi(qsa: list) -> list:
    return [
        {
            "nome_socio": s.get("nome_socio", ""),
            "cpf_cnpj_socio": s.get("cnpj_cpf_do_socio", ""),
            "qualificacao": s.get("qualificacao_socio", ""),
            "data_entrada": s.get("data_entrada_sociedade", "")
        }
        for s in qsa
    ]
