"""Testes da camada LLM: telemetria e ordem de fallback."""
import llm


def test_reset_e_telemetria():
    llm.reset_telemetria()
    assert llm.telemetria() == []


def test_registrar_grava_chamada():
    llm.reset_telemetria()
    res = llm._registrar(llm.LLMResult("texto", "gemini", "modelo-x"), "extracao", 2000)
    assert res.text == "texto"
    tele = llm.telemetria()
    assert len(tele) == 1
    assert tele[0] == {"purpose": "extracao", "provider": "gemini", "model": "modelo-x", "max_tokens": 2000}


def test_fallback_anthropic_para_gemini(monkeypatch):
    monkeypatch.setattr(llm, "_cli_disponivel", lambda: False)  # não depende da máquina
    llm.reset_telemetria()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("GEMINI_API_KEY", "y")

    def anthropic_falha(prompt, mt, temp):
        raise RuntimeError("sem credito")
    monkeypatch.setattr(llm, "_anthropic", anthropic_falha)
    monkeypatch.setattr(llm, "_gemini", lambda p, mt, t: llm.LLMResult("ok", "gemini", "g"))

    res = llm.gerar_texto("oi", max_tokens=10, purpose="laudo")
    assert res.provider == "gemini"
    assert llm.telemetria()[0]["purpose"] == "laudo"


def test_sem_provedor_levanta(monkeypatch):
    monkeypatch.setattr(llm, "_cli_disponivel", lambda: False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    try:
        llm.gerar_texto("oi")
        assert False, "deveria ter levantado"
    except RuntimeError as e:
        assert "Nenhum provedor" in str(e)


# --- provedor claude_cli (Claude Code headless, login da assinatura) ---------

def _fake_claude(tmp_path, stdout, rc=0):
    """Cria um binário `claude` falso no PATH que devolve `stdout`."""
    import stat
    (tmp_path / "out.txt").write_text(stdout)
    b = tmp_path / "claude"
    b.write_text(f"#!/bin/sh\ncat >/dev/null\ncat '{tmp_path / 'out.txt'}'\nexit {rc}\n")
    b.chmod(b.stat().st_mode | stat.S_IEXEC)
    return str(tmp_path)


def test_claude_cli_e_primeiro_na_cadeia(tmp_path, monkeypatch):
    import json
    import llm
    out = json.dumps({"result": "TEXTO DO CLI", "is_error": False,
                      "modelUsage": {"claude-sonnet-4-6": {"inputTokens": 1}}})
    monkeypatch.setenv("PATH", _fake_claude(tmp_path, out) + ":" + __import__("os").environ["PATH"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "chave-que-nao-deve-ser-usada")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("LICITA_LLM_CLI", raising=False)
    res = llm._chamar_provedores("oi", 100, 0)
    assert res.provider == "claude_cli"
    assert res.text == "TEXTO DO CLI"
    assert res.model == "claude-sonnet-4-6"


def test_claude_cli_falha_cai_para_proximo(tmp_path, monkeypatch):
    import llm
    monkeypatch.setenv("PATH", _fake_claude(tmp_path, "boom", rc=1) + ":" + __import__("os").environ["PATH"])
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("LICITA_LLM_CLI", raising=False)
    try:
        llm._chamar_provedores("oi", 100, 0)
        assert False, "deveria levantar"
    except RuntimeError as e:
        assert "claude_cli" in str(e)


def test_claude_cli_desligado_por_env(tmp_path, monkeypatch):
    import json, llm
    out = json.dumps({"result": "NAO DEVERIA", "is_error": False})
    monkeypatch.setenv("PATH", _fake_claude(tmp_path, out) + ":" + __import__("os").environ["PATH"])
    monkeypatch.setenv("LICITA_LLM_CLI", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    try:
        llm._chamar_provedores("oi", 100, 0)
        assert False
    except RuntimeError as e:
        assert "Nenhum provedor" in str(e)
