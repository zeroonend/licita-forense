"""
Camada de LLM com fallback em cadeia.

Ordem: Claude Code CLI (`claude -p`, usa o login da assinatura Claude — sem
API key nem crédito pré-pago) → Anthropic API → Google Gemini (tier grátis).
O CLI só entra se estiver instalado e logado na máquina (ou se LICITA_LLM_CLI
não estiver definido como "0"); desligue com LICITA_LLM_CLI=0.
Sempre temperature=0 para reduzir variação entre execuções (valor probatório).
Registra qual provedor/modelo gerou cada resposta para rastreabilidade forense.

Uso:
    from llm import gerar_texto
    res = gerar_texto(prompt, max_tokens=2000)
    res.text      # texto gerado
    res.provider  # "claude_cli" | "anthropic" | "gemini"
    res.model     # id do modelo efetivamente usado
"""
import os
import threading
from dotenv import load_dotenv
load_dotenv()

import cache

ANTHROPIC_MODEL = "claude-sonnet-4-6"
# Modelo pedido ao Claude Code CLI (`claude -p --model`). Alias "sonnet" resolve
# para o Sonnet corrente da assinatura; o id efetivo devolvido pelo CLI é o que
# vai para a telemetria (reprodutibilidade registra o modelo real).
CLAUDE_CLI_MODEL = os.getenv("LICITA_CLI_MODEL", "sonnet")
CLAUDE_CLI_BIN = os.getenv("LICITA_CLI_BIN", "claude")
CLAUDE_CLI_TIMEOUT = int(os.getenv("LICITA_CLI_TIMEOUT", "300"))
CLAUDE_CLI_SYSTEM = ("Você é um componente de extração e redação do sistema Licita Forense. "
                     "Responda exatamente no formato pedido no prompt, sem comentários extras.")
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
    Gera texto tentando os provedores em ordem (Claude CLI → Anthropic → Gemini).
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
    """Tenta os provedores em ordem (Claude CLI → Anthropic → Gemini); levanta se todos falharem."""
    erros = []
    if os.getenv("LICITA_LLM_CLI", "1") != "0" and _cli_disponivel():
        try:
            return _claude_cli(prompt, max_tokens, temperature)
        except Exception as e:
            erros.append(f"claude_cli: {type(e).__name__}: {str(e)[:140]}")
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
        "Nenhum provedor LLM configurado. Instale e logue o Claude Code "
        "(`claude login`) ou defina ANTHROPIC_API_KEY e/ou GEMINI_API_KEY no .env."
    )


def _registrar(res: LLMResult, purpose: str, max_tokens: int) -> LLMResult:
    _tel().append({
        "purpose": purpose,
        "provider": res.provider,
        "model": res.model,
        "max_tokens": max_tokens,
    })
    return res


def _cli_disponivel() -> bool:
    import shutil
    return shutil.which(CLAUDE_CLI_BIN) is not None


def _claude_cli(prompt: str, max_tokens: int, temperature: float) -> LLMResult:
    """
    Chama o Claude Code em modo headless (`claude -p`), que autentica com o
    login da assinatura (Pro/Max) — uso previsto pela Anthropic para projetos
    próprios. Sem sessão persistente, sem ferramentas: só o prompt → texto.
    `max_tokens`/`temperature` não são configuráveis no CLI; o prompt já pede
    saída compacta e a temperatura do CLI é a padrão do produto — por isso a
    telemetria registra provider="claude_cli" para distinguir da API.
    """
    import json
    import subprocess
    # Sem ferramentas, sem MCPs e com system prompt mínimo: o prompt padrão do
    # Claude Code (+ plugins/MCPs da máquina) custa ~120k tokens por chamada e
    # não serve para nada aqui — só consome o limite da assinatura.
    cmd = [CLAUDE_CLI_BIN, "-p", "--output-format", "json", "--model", CLAUDE_CLI_MODEL,
           "--tools", "", "--no-session-persistence",
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--system-prompt", CLAUDE_CLI_SYSTEM]
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # força login da assinatura
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                              timeout=CLAUDE_CLI_TIMEOUT, env=env)
    except FileNotFoundError:
        raise RuntimeError("binário `claude` não encontrado no PATH")
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p saiu com {proc.returncode}: {(proc.stderr or proc.stdout)[:200].strip()}")
    try:
        d = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude -p devolveu JSON inválido: {proc.stdout[:120]!r}")
    if d.get("is_error"):
        raise RuntimeError(f"claude -p retornou erro: {str(d.get('result'))[:200]}")
    texto = d.get("result") or ""
    if not texto.strip():
        raise RuntimeError("claude -p retornou resposta vazia.")
    # id do modelo efetivo (o CLI expõe em modelUsage); cai no alias se ausente.
    modelo = CLAUDE_CLI_MODEL
    try:
        usados = list((d.get("modelUsage") or {}).keys())
        if usados:
            modelo = usados[0]
    except Exception:  # noqa: BLE001
        pass
    return LLMResult(texto, "claude_cli", modelo)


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
