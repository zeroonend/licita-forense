# Licita Forense

Sistema de investigação profunda de licitações públicas brasileiras.
Detecta potencial conluio e cartel entre licitantes via cruzamento de dados societários.

## Arquitetura

Pipeline com encanamento determinístico (LLM só na extração e no laudo), com
saída versionada e trilha de execução para valor probatório:

1. Upload de documentos (edital, ata, resultado, propostas)
2. Extração estruturada via LLM (Anthropic→Gemini, fallback) → {cnpjs, lances, resultado}
3. Investigação societária via CNPJá API (QSA, busca reversa de sócios); 2º nível opcional
4. Scoring de conluio (regras determinísticas CADE)
5. Laudo via LLM (com fallback para template determinístico)
6. Artefato `investigation_result.v1` persistido por execução (hash do PDF, modelos, timestamps)
7. Visualização em organograma interativo

## Skills

- `consulta_cnpj` — wrapper CNPJá: dados da empresa + QSA. Duas edições
  (https://cnpja.com/api): comercial (paga, tempo real) e aberta (gratuita,
  sem chave, ~5 req/min, com e-mail/telefone). Ordem: comercial → aberta →
  BrasilAPI; no modo gratuito, aberta → BrasilAPI (sem tocar a paga)
- `busca_reversa_socios` — dado sócio (nome + CPF 6 dígitos), retorna todas as empresas
- `consulta_dominio` — titular de domínio via RDAP do registro.br (.br)
- `consulta_contratos_pncp` — dado um CNPJ, todos os contratos públicos
  divulgados no PNCP (fornecedor ou órgão comprador). Gratuito, sem chave.
  Busca textual do portal + conferência do `niFornecedor` no registro oficial
  (contratos confirmados ganham `verificado`; divergentes são descartados).
  CLI: `python skills/consulta_contratos_pncp/skill.py <cnpj>`
- `consulta_contratos_transparencia` — contratos do Executivo **federal** por
  CNPJ via Portal da Transparência (CGU); alcança contratos anteriores à Lei
  14.133 (SIASG/Comprasnet). Chave gratuita (`TRANSPARENCIA_API_KEY`); filtro
  oficial por CNPJ, contratos já nascem `verificado`. Mesmo formato de saída
  da skill PNCP. CLI: `python skills/consulta_contratos_transparencia/skill.py <cnpj>`
- `analise_certidoes` — regularidade fiscal (Federal RFB/PGFN, FGTS, Trabalhista/
  CNDT, Estadual, Municipal). Duas fontes: **upload de PDF** (parse LLM) e **API
  Infosimples** (`buscar_certidoes_api`, devolve o PDF oficial). Federal/FGTS/
  trabalhista sempre; estadual pela UF; municipal por município configurado
  (cobertura parcial). Confirme os caminhos das consultas na doc da sua conta.
- `laudo_pdf` — gera o laudo investigativo em PDF (rede de vínculos + alertas + texto)
- `scoring_conluio` — regras determinísticas (CADE); sem LLM, mesmo grafo → mesmo score
- `gera_laudo` — síntese Claude API
- `certidao_junta` — passo manual: certidão JUCEG para CPF completo nos licitantes do edital

## Fontes de Dados

- **CNPJá (primário)** — QSA em tempo real, busca reversa de sócios
- **BrasilAPI (fallback)** — gratuito, dados mensais
- **PNCP** — contratos públicos por CNPJ (Lei 14.133/2021; cobertura nacional
  a partir de ~2021, obrigatório desde 2023). Gratuito, sem chave. A API
  oficial de consulta não filtra por fornecedor (o `niFornecedor` é ignorado);
  usamos a API de busca do portal com conferência no endpoint de detalhe
- **Portal da Transparência (CGU)** — contratos do Executivo federal por CNPJ,
  inclusive anteriores à Lei 14.133. Chave gratuita por e-mail em
  https://api.portaldatransparencia.gov.br (env `TRANSPARENCIA_API_KEY`);
  sem chave, a busca unificada segue só com o PNCP
- **Junta Comercial** — certidão oficial com CPF completo e fé pública (passo manual)
- **SQLite local (`--banco`)** — cache persistente de consultas + índice de execuções
  (cruzamento entre editais). Camada portável: vira Postgres no dia do dump RFB.
- **Base RFB local (fase 2)** — Postgres com dump nacional da Receita Federal

## Setup

```bash
cp .env.example .env
# preencha as variáveis (ANTHROPIC_API_KEY e/ou GEMINI_API_KEY, CNPJA_API_KEY)
pip install -r requirements.txt
python orquestrador/main.py <caminho_do_pdf> [--aprofundar] [--frontend] [--pdf] [--banco] [--api-certidoes]
```

`--gratis` roda a investigação em modo **100% gratuito**: fichas pela CNPJá
aberta (com e-mail — regras de domínio funcionam) com fallback BrasilAPI, e sem
busca reversa (CPF → empresas, que é paga). A rede ainda expande pelos elos
societários PJ; alcance menor, custo zero. No painel é o checkbox
"100% gratuito".

`--api-certidoes` busca a regularidade fiscal de cada licitante via Infosimples
(requer `INFOSIMPLES_TOKEN`). No painel web, o mesmo está no checkbox
"Buscar certidões automaticamente". Sem token/sem PDF, a etapa é pulada.

Cada execução grava o artefato versionado em `execucoes/<id>.json`.
`--pdf` gera o laudo formatado em `laudos/laudo_<id>.pdf`.
`--banco` liga o SQLite (`dados/licita.db`): cache persistente de consultas
(CNPJ/domínio) que economiza créditos entre execuções e índice de execuções
para cruzamento entre editais. Desligado nos modos `--gravar-cache`/replay
para não interferir na trilha determinística.

Para visualizar no organograma:

```bash
python orquestrador/main.py <pdf> --frontend     # exporta para o frontend
python -m http.server 8000 -d frontend           # serve o organograma
# abra http://localhost:8000/organograma.html (carrega o último resultado)
```

## Painel web (para funcionários, sem terminal)

Camada FastAPI sobre o pipeline: subir PDF e investigar pelo navegador,
histórico de execuções e cruzamento entre editais (lê o SQLite). Sem
login/multi-tenant por enquanto — estrutura preparada para virar SaaS depois.

```bash
pip install -r requirements.txt
uvicorn web.server:app --reload      # ou: python -m web.server
# abra http://localhost:8000
```

- `POST /api/investigacoes` — sobe o edital + certidões fiscais (PDF, opcionais)
  e dispara a investigação (background). Certidões são casadas por CNPJ ao licitante;
  vencedor fiscalmente irregular vira alerta `vencedor_irregular`
- `GET /api/investigacoes` — histórico · `GET /api/cruzamento/recorrentes` — recorrentes
- `GET /api/contratos-publicos/<cnpj>` — contratos do CNPJ unificando PNCP +
  Portal da Transparência (cache SQLite de 7 dias; `?atualizar=true` força nova
  busca; falha em uma fonte não derruba a outra — o erro vai em
  `fontes.<nome>.erro`). No painel, o card "Contratos públicos por CNPJ"
- `GET /api/investigacoes/<id>/laudo.pdf` — laudo · organograma via `?data=/api/investigacoes/<id>/artefato`

## O que NUNCA vai ao git

`.env`, PDFs de editais (incl. `uploads/`), laudos gerados, artefatos de
execução (`execucoes/`, `frontend/resultado-*.json`), o banco (`dados/`,
`*.db`), dumps da Receita Federal.
