# A Ponte: um agente A2A com MCP por dentro

Implementação do desafio **A Ponte** em Python 3.10+, com dois processos independentes:

- **`servidor-mcp/`**: servidor MCP v2 (`mcp==2.3.0`, revisão `2026-07-28`) em Streamable HTTP stateless (`http://127.0.0.1:7301/mcp`), expondo as tools `listar_salas`, `consultar_disponibilidade` e `reservar_sala` (com ciclo completo de MRTR), o resource `politica://uso` e registro de todos os requests no `stderr`.
- **`agente/`**: agente determinístico (sem LLM) que atua como **Host MCP** por dentro (descobrindo tools via `tools/list`, lendo `politica://uso` e propagando `traceparent`) e como **Servidor A2A v1.0** por fora (`http://127.0.0.1:7300`, com Agent Card em `/.well-known/agent-card.json` e JSON-RPC em `/a2a`).

---

## Como rodar

Pré-requisito: **Python 3.10 ou superior**.

A partir de um clone limpo do repositório, siga os passos abaixo em terminais separados.

### 1. Terminal 1 — Servidor MCP (porta `7301`)

**Linux / macOS (bash/zsh):**

```bash
cd servidor-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install .
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
python3 server.py
```

**Windows (PowerShell):**

```powershell
cd servidor-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
$env:REQUEST_STATE_SECRET = (python -c "import secrets; print(secrets.token_hex(32))")
.\.venv\Scripts\python.exe server.py
```

> Nunca reutilize nem versione a chave gerada em `REQUEST_STATE_SECRET`. Para testar a sobrevivência do `requestState` após restart do servidor MCP, reinicie `server.py` mantendo o mesmo valor de `REQUEST_STATE_SECRET` exportado no terminal. O servidor registra método, `id` JSON-RPC e `traceparent` de cada request no `stderr`.

### 2. Terminal 2 — Agente A2A / Host MCP (porta `7300`)

**Linux / macOS (bash/zsh):**

```bash
cd agente
python3 -m venv .venv
source .venv/bin/activate
pip install .
python3 server.py
```

**Windows (PowerShell):**

```powershell
cd agente
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe server.py
```

### 3. Terminal 3 — Executar o validador

Na raiz do repositório (com os dois processos recém-iniciados):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

*(No Windows, caso `python3` não esteja no PATH, execute com `python validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301`.)*

---

## Onde a ponte acontece

A tradução entre o estado sem sessão do MCP (MRTR) e a máquina de estados das Tasks A2A ocorre em **`agente/ponte.py`**, na classe `GerenciadorPonte`. Na ida, quando `HostMCP.chamar_tool` (`agente/mcp_host.py`) devolve a resposta crua do servidor MCP sem interceptação de callback de elicitation, o método **`GerenciadorPonte._aplicar_resultado_mcp`** detecta `resultType == "input_required"`, extrai as alternativas do `requestedSchema`, armazena o `requestState` opaco (junto à chave do `inputRequests`, alternativas, argumentos originais e `traceparent`) no dicionário privado `self._pausas_por_task[task.id]` e coloca a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>`. Na volta, ao receber o `SendMessage` de continuação com `taskId` e `escolha=<valor>`, o método **`GerenciadorPonte._continuar_task`** recupera a pausa associada àquela Task, transita para `TASK_STATE_WORKING` e invoca **`HostMCP.chamar_tool`** (que gera um novo `id` JSON-RPC monotônico em `HostMCP._gerar_id`) reenviando os argumentos originais, o `inputResponses` na mesma chave (`accept` com a sala escolhida ou `decline` para `escolha=recusar`) e o `requestState` ecoado sem nenhuma modificação de volta ao servidor MCP.

---

## Decisões técnicas

- **Proteção do `requestState`:** O servidor MCP utiliza o utilitário nativo do SDK oficial `mcp==2.3.0` (`RequestStateSecurity` e o middleware `RequestStateBoundary` instalados no `MCPServer`), que protege cada `requestState` com **`AESGCMRequestStateCodec` (AEAD AES-256-GCM com derivação HKDF-SHA256)** usando a chave fornecida exclusivamente via variável de ambiente `REQUEST_STATE_SECRET` (validada no startup para ter no mínimo 32 bytes). Além de integridade e confidencialidade, o envelope vincula método, nome da tool, digest dos argumentos originais e audience (`"central-de-salas"`), rejeitando tokens adulterados, expirados ou com argumentos divergentes com erro JSON-RPC `-32602`. Todo o contexto necessário para o retry (`sala`, `inicio`, `fim`, `responsavel` e `alternativas`) viaja selado no próprio `requestState`, sem nenhum estado MRTR em memória no servidor, garantindo funcionamento mesmo após restart do processo MCP.
- **Tempo de validade (TTL) do `requestState`:** Configurado em **15 minutos** (`TTL_REQUEST_STATE_SEGUNDOS = 900.0` em `servidor-mcp/server.py`), dentro da faixa obrigatória de 5 a 30 minutos.
- **Armazenamento do estado das Tasks e isolamento do `requestState`:** O estado das Tasks A2A fica em memória no processo `agente`, separado propositalmente em dois mapas indexados por `task_id` dentro de `GerenciadorPonte` (`agente/ponte.py`): `self._tasks` armazena apenas a representação pública da Task (`TaskRecord`: `id`, `contextId`, `status`, `history`, `artifacts`), enquanto `self._pausas_por_task` armazena o estado interno da ponte (`PausaMRTR` com `request_state` opaco). Essa separação assegura isolamento total entre múltiplas Tasks pausadas simultaneamente e garante por construção que o `requestState` jamais seja serializado no Agent Card, em mensagens, no histórico ou em artifacts A2A.
- **Descoberta em runtime e propagação de rastreio:** O `HostMCP` (`agente/mcp_host.py`) executa `tools/list` e `resources/read` (`politica://uso`) antes do primeiro `tools/call`, extraindo dinamicamente a versão da política para o campo `politica` do artifact `reserva`. Todo request MCP leva os headers espelhados (`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`), `_meta` com `{"elicitation": {"form": {}}}` e o `traceparent` preservando o mesmo `trace-id` recebido do cliente A2A com novo `span-id`.

---

## Saída do validador

```text
trace-id desta execucao: 38c692cd1fe6d6f40093c8ee9c41dbe3
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
