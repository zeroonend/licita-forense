"""
Camada de LLM com fallback em cadeia.

Primário: Anthropic (Claude). Fallback: Google Gemini (tier grátis).
Sempre temperature=0 para reduzir variação entre execuções (valor probatório).
Registra qual provedor/modelo gerou cada resposta para rastreabilidade forense.

Uso:
    from llm import gerar_texto
    res = gerar_texto(prompt, max_tokens=2000)
    res.text      # texto gerado
    res.provider  # "anthropic" | "gemini"
    res.model     # id do modelo efetivamente usado
"""
import os
import threading
from dotenv import load_dotenv
load_dotenv()

import cache

ANTHROPIC_MODEL = "claude-sonnet-4-6"
# Modelo pinado (não alias "latest") para reprodutibilidade. O tier grátis do
# Gemini varia a quota por modelo; 3.1-flash-lite tem quota gratuita estável.
GEMINI_MODEL = "gemini-3.1-flash-lite"


class LLMResult:
    """Resultado de uma geração, com a fonte registrada."""
    def __init__(self, text: str, provider: str, model: str):
        self.text = text
        self.provider = provider
        self.model = model


# Telemetria das chamadas LLM da execução corrente — para a trilha auditável.
# O orquestrador chama reset_telemetria() no início e telemetria() no fim.
# Thread-local: o servidor web roda investigações em threads paralelas e cada uma
# precisa da SUA trilha isolada (senão a auditoria de uma contamina a da outra).
_local = threading.local()


def _tel() -> list:
    if not hasattr(_local, "telemetria"):
        _local.telemetria = []
    return _local.telemetria


def reset_telemetria():
    """Zera o registro de chamadas LLM (chamar no início de cada execução)."""
    _tel().clear()


def telemetria() -> list:
    """Retorna cópia dos registros de chamadas LLM da execução corrente."""
    return list(_tel())


def gerar_texto(prompt: str, max_tokens: int = 2000, temperature: float = 0,
                purpose: str = None) -> LLMResult:
    """
    Gera texto tentando os provedores em ordem (Anthropic → Gemini).
    Cai para o próximo provedor em qualquer falha do anterior (sem chave,
    sem crédito, erro de rede). Levanta RuntimeError se nenhum funcionar.

    purpose: rótulo da finalidade ('extracao', 'laudo'...) registrado na
    telemetria para a trilha auditável.

    Passa pela camada de cache: em modo replay, nenhuma chamada nova ao LLM
    ocorre (a resposta vem do store gravado).
    """
    def _chamar():
        res = _chamar_provedores(prompt, max_tokens, temperature)
        return {"text": res.text, "provider": res.provider, "model": res.model}

    d = cache.executar(
        "llm",
        {"purpose": purpose, "prompt": prompt, "max_tokens": max_tokens, "temperature": temperature},
        _chamar,
        rotulo=f"llm:{purpose}",
    )
    res = LLMResult(d["text"], d["provider"], d["model"])
    return _registrar(res, purpose, max_tokens)


def _chamar_provedores(prompt: str, max_tokens: int, temperature: float) -> LLMResult:
    """Tenta os provedores em ordem (Anthropic → Gemini); levanta se todos falharem."""
    erros = []
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            return _anthropic(prompt, max_tokens, temperature)
        except Exception as e:
            erros.append(f"anthropic: {type(e).__name__}: {str(e)[:140]}")
    if os.getenv("GEMINI_API_KEY"):
        try:
            return _gemini(prompt, max_tokens, temperature)
        except Exception as e:
            erros.append(f"gemini: {type(e).__name__}: {str(e)[:140]}")
    if erros:
        raise RuntimeError("Todos os provedores LLM falharam. " + " | ".join(erros))
    raise RuntimeError(
        "Nenhum provedor LLM configurado. Defina ANTHROPIC_API_KEY e/ou "
        "GEMINI_API_KEY no .env."
    )


def _registrar(res: LLMResult, purpose: str, max_tokens: int) -> LLMResult:
    _tel().append({
        "purpose": purpose,
        "provider": res.provider,
        "model": res.model,
        "max_tokens": max_tokens,
    })
    return res


def _anthropic(prompt: str, max_tokens: int, temperature: float) -> LLMResult:
    import anthropic
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=max_tokens,
        temperature=temperature,
        messages=[{"role": "user", "content": prompt}],
    )
    # Concatena só os blocos de texto (a resposta pode não começar por texto, ou
    # vir vazia se cortada). Vazio → falha do provedor, cai para o fallback.
    texto = "".join(b.text for b in (resp.content or [])
                    if getattr(b, "type", None) == "text" and getattr(b, "text", None))
    if not texto:
        raise RuntimeError("Anthropic retornou resposta sem conteúdo de texto.")
    return LLMResult(texto, "anthropic", ANTHROPIC_MODEL)


def _gemini(prompt: str, max_tokens: int, temperature: float) -> LLMResult:
    import time
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
    config = types.GenerateContentConfig(
        max_output_tokens=max_tokens,
        temperature=temperature,
    )
    # Retry curto em erros transitórios (503 high demand, 429 momentâneo).
    tentativas = 3
    for i in range(tentativas):
        try:
            resp = client.models.generate_content(
                model=GEMINI_MODEL, contents=prompt, config=config
            )
            texto = resp.text
            if not texto:
                # Bloqueio por filtro de segurança ou corte por max_output_tokens
                # sem texto: NÃO devolve None (estouraria .strip() a jusante) — trata
                # como falha. finish_reason não casa 503/429, então não faz retry.
                motivo = ""
                try:
                    motivo = str(getattr(resp.candidates[0], "finish_reason", "") or "")
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(f"Gemini retornou resposta vazia (finish_reason={motivo}).")
            return LLMResult(texto, "gemini", GEMINI_MODEL)
        except Exception as e:
            transitorio = any(s in str(e) for s in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
            if transitorio and i < tentativas - 1:
                time.sleep(2 * (i + 1))
                continue
            raise
