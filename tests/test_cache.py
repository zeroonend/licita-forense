"""Testes da camada de cache/replay (sem rede — fn é uma função fake)."""
import threading

import pytest
import cache


def test_estado_isolado_por_thread():
    # Duas investigações concorrentes (threads) não podem contaminar o modo/trilha
    # uma da outra — o determinismo/valor probatório depende desse isolamento.
    resultados = {}
    barreira = threading.Barrier(2)

    def worker(nome, modo):
        cache.configurar(modo)
        barreira.wait()  # ambas já configuraram os modos (força o entrelaçamento)
        cache.executar("http_get", {"url": nome}, lambda: {"v": nome})
        barreira.wait()
        resultados[nome] = (cache.modo(), len(cache.registros()))

    t1 = threading.Thread(target=worker, args=("a", "record"))
    t2 = threading.Thread(target=worker, args=("b", "off"))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert resultados["a"] == ("record", 1)
    assert resultados["b"] == ("off", 1)


def test_off_chama_sempre_e_registra():
    cache.configurar("off")
    chamadas = []
    fn = lambda: (chamadas.append(1), {"v": 1})[1]
    assert cache.executar("t", {"k": 1}, fn, rotulo="r") == {"v": 1}
    assert cache.executar("t", {"k": 1}, fn, rotulo="r") == {"v": 1}
    assert len(chamadas) == 2            # off não cacheia: chama toda vez
    assert cache.store() == {}           # nada gravado
    assert len(cache.registros()) == 2
    assert cache.registros()[0]["fonte"] == "rede"


def test_record_grava_e_replay_serve_sem_chamar():
    cache.configurar("record")
    chamadas = []
    fn = lambda: (chamadas.append(1), {"v": 42})[1]
    cache.executar("http_get", {"url": "x"}, fn)
    assert len(chamadas) == 1
    store = cache.store()
    assert len(store) == 1

    # replay com o store gravado: NÃO chama fn
    cache.configurar("replay", store=store)
    chamadas.clear()
    boom = lambda: (_ for _ in ()).throw(AssertionError("não deveria chamar"))
    assert cache.executar("http_get", {"url": "x"}, boom) == {"v": 42}
    assert chamadas == []
    assert cache.registros()[0]["fonte"] == "replay"


def test_replay_miss_levanta():
    cache.configurar("replay", store={})
    with pytest.raises(cache.ReplayMiss):
        cache.executar("http_get", {"url": "ausente"}, lambda: {"v": 0})


def test_chave_estavel_independe_da_ordem():
    cache.configurar("record")
    fn = lambda: {"v": 1}
    cache.executar("t", {"a": 1, "b": 2}, fn)
    # mesma chamada com params em ordem diferente → mesma chave (não regrava)
    cache.executar("t", {"b": 2, "a": 1}, lambda: {"v": 999})
    assert len(cache.store()) == 1


def test_modo_invalido():
    with pytest.raises(ValueError):
        cache.configurar("turbo")


class _FakeResp:
    def __init__(self, payload):
        self._p = payload
        self.status_code = 200
    def raise_for_status(self):
        pass
    def json(self):
        return self._p


def test_http_get_record_e_replay(monkeypatch):
    chamadas = []
    def fake_get(url, headers=None, params=None, timeout=15):
        chamadas.append(url)
        return _FakeResp({"ok": True, "url": url})
    monkeypatch.setattr(cache.httpx, "get", fake_get)

    cache.configurar("record")
    body, status = cache.http_get("https://api/x", headers={"Authorization": "SECRETO"})
    assert body == {"ok": True, "url": "https://api/x"} and status == 200
    assert len(chamadas) == 1
    # headers (segredo) não vazam na trilha
    assert "SECRETO" not in str(cache.registros())

    store = cache.store()
    cache.configurar("replay", store=store)
    chamadas.clear()
    body2, _ = cache.http_get("https://api/x", headers={"Authorization": "SECRETO"})
    assert body2 == body
    assert chamadas == []  # replay não acessa a rede


def test_http_post_token_fora_da_chave_e_trilha(monkeypatch):
    capturado = {}
    def fake_post(url, data=None, timeout=30):
        capturado["data"] = data
        return _FakeResp({"code": 200})
    monkeypatch.setattr(cache.httpx, "post", fake_post)

    cache.configurar("record")
    body, status = cache.http_post("https://api/cnd", dados={"cnpj": "1"},
                                   segredos={"token": "SECRETO"})
    assert body == {"code": 200} and status == 200
    assert capturado["data"]["token"] == "SECRETO"   # token vai no corpo
    # mas não aparece na trilha nem no store (chave não inclui segredos)
    assert "SECRETO" not in str(cache.registros())
    assert "SECRETO" not in str(cache.store())

    # replay serve pela chave SEM o token (só dados)
    cache.configurar("replay", store=cache.store())
    body2, _ = cache.http_post("https://api/cnd", dados={"cnpj": "1"},
                               segredos={"token": "OUTRO"})
    assert body2 == body
