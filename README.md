# Kaplan RUL — monitoramento em tempo real

Projeto de **operação** do modelo de vida útil remanescente (RUL) da bucha do cubo de turbinas Kaplan. O modelo é treinado no repositório [`KaplanRULPredictionModel`](../KaplanRULPredictionModel); aqui ele só é **usado**: leituras de sensores entram, previsões e alertas saem, e um dashboard mostra métricas e logs em tempo real.

> Demonstração acadêmica com dados sintéticos. Alertas e sugestões do LLM exigem revisão de um engenheiro responsável e não comandam nenhuma ação automática.

## Arquitetura

```mermaid
flowchart LR
    S[sensor-simulator] -->|POST /readings| I[inference]
    I -->|fila em 2º plano| G[integrations]
    G -->|local: mesmo código no container<br/>aws: boto3 invoke| L[AWS Lambda]
    L --> S3[(S3: histórico, estado, alertas)]
    L -->|nível piorou| LLM[Gemini]
    LLM --> SNS[SNS: e-mail]
    D[dashboard] -->|/metrics /events| I
    D -->|/status /alerts| G
    I & G & S -. logs JSONL .-> V[(volume runtime)]
    V -.-> D
```

| Serviço | Função | Porta |
|---|---|---|
| `sensor-simulator` | Reproduz as 10 unidades de teste (nunca vistas no treino) como uma frota em operação | — |
| `inference` | FastAPI. Carrega o modelo, recalcula os atributos causais por unidade, prevê RUL com intervalo de 90% e classifica o risco | 127.0.0.1:8000 (`/docs`) |
| `integrations` | FastAPI. Entrega lotes de eventos à Lambda e guarda o nível oficial de risco e os alertas | 127.0.0.1:8001 |
| `dashboard` | Streamlit. Métricas em tempo real e logs de todos os serviços | **127.0.0.1:8501** |

## Pré-requisitos

O modelo treinado e os dados de replay **não vêm no Git** (`models/*.joblib` e `data/*.csv.gz` estão no `.gitignore`). Antes do `docker compose up`:

1. Treine o modelo no repositório [`KaplanRULPredictionModel`](https://github.com/Druwing/KaplanRULPredictionModel) (`python main.py`), usando as **mesmas versões de bibliotecas** do `models/model_card.json` (scikit-learn 1.9.1, numpy 2.5.5, pandas 3.1.1), ou receba a pasta `outputs/realistic/servico/` pronta.
2. Importe o pacote para este projeto:
   - Linux, macOS, WSL ou Git Bash: `scripts/importar_pacote.sh ../KaplanRULPredictionModel`
   - Windows PowerShell: `powershell -ExecutionPolicy Bypass -File scripts\importar_pacote.ps1`
3. No Windows, abra o Docker Desktop e espere "Engine running" antes de subir os serviços.

Problemas frequentes:

- **Docker não conecta (`dockerDesktopLinuxEngine`)**: o Docker Desktop não está aberto.
- **O `.env` parece ignorado**: uma variável definida na sessão do PowerShell tem prioridade sobre o arquivo. Confira com `docker compose config | Select-String INTEGRATION_MODE` e, se preciso, `Remove-Item Env:INTEGRATION_MODE`.
- **Mudou o `.env` e nada mudou**: recrie o serviço com `docker compose up -d --force-recreate integrations`.

## Como rodar

Requisitos: Docker com Compose v2 e o pacote do modelo.

```bash
# 1. Importar o pacote exportado pelo repositório de treino (modelo, model card, features.py, dados de replay)
scripts/importar_pacote.sh ../KaplanRULPredictionModel

# 2. Configurar (modo local não precisa de conta AWS)
cp .env.example .env

# 3. Subir
docker compose up -d --build
```

Abra **<http://localhost:8501>**.

Comandos úteis:

```bash
docker compose ps                        # estado e healthchecks
docker compose logs -f inference         # logs de um serviço
docker compose restart sensor-simulator  # recomeça o replay do zero
docker compose down                      # para tudo (-v também apaga logs/estado local)
```

## Dashboard

- **Métricas**: eventos/s, latência de inferência (p95), previsões, MAE online (previsão contra a referência sintética), alertas, fila de integração e modo (`local`/`aws`); tabela da frota com RUL, intervalo p05–p95 e nível oficial de risco; gráfico do RUL de uma unidade com os limiares; alertas com a análise do LLM.
- **Logs**: registros JSON de todos os serviços, filtráveis por serviço, nível e texto.

## Integrações

| `INTEGRATION_MODE` | O que acontece |
|---|---|
| `local` (padrão) | `aws/lambda_function.py` roda dentro do container `integrations`. "S3" e "SNS" são gravados no volume (`/runtime/aws_local`). Com `GEMINI_API_KEY` no `.env`, o LLM é chamado de verdade; sem ela, os alertas usam um resumo por regras. |
| `aws` | Invoca a Lambda real (S3, SNS e Gemini na nuvem). Passo a passo para uma conta nova no plano gratuito: **[aws/PASSO_A_PASSO_AWS.md](aws/PASSO_A_PASSO_AWS.md)**. |

Regras de risco (Lambda, fonte da verdade): NORMAL acima de 720 h, ALERTA a partir de 720 h e CRÍTICO a partir de 168 h. Só gera alerta quando o nível **piora**, e há histerese de 15% para o nível voltar a cair, o que evita alarmes repetidos.

O RUL de referência (gabarito sintético) só é usado na inferência para calcular o MAE online. Ele é retirado antes de qualquer envio às integrações e à AWS.

## Atualizar o modelo

```bash
cd ../KaplanRULPredictionModel && python main.py      # retreina e exporta outputs/realistic/servico/
cd ../KaplanRULMonitoring && scripts/importar_pacote.sh && docker compose up -d --build inference
```

Proteções contra divergência entre treino e serviço:

- `services/inference/features.py` é uma cópia da engenharia de atributos do treino; na inicialização a inferência compara o SHA-256 com o `model_card.json` e registra um WARNING se divergir;
- as versões de scikit-learn, numpy e pandas da imagem são as mesmas do treino (`services/inference/requirements.txt`; confira `models/model_card.json` ao retreinar com versões novas);
- o teste de paridade (stream × lote, unidade `Turbine_2-U021`) deu diferença máxima de 0,05 h.

## Resiliência

- **Simulador**: se a inferência cair, repete o mesmo tick até conseguir, sem pular leituras. Se a inferência voltar sem o histórico das unidades (o estado fica em memória), o ciclo de replay recomeça do zero, porque atributos acumulados calculados sem histórico sairiam errados.
- **Inferência**: encaminha às integrações por uma fila em segundo plano, com 5 tentativas e espera crescente. Uma queda da AWS ou do LLM nunca atrasa a ingestão. Também registra um WARNING se receber uma unidade no meio da vida sem histórico.
- **Integrações / Lambda**: sem chave do Gemini, ou com erro dele, o alerta sai com um resumo por regras.
- Todos os serviços usam `restart: unless-stopped` e healthchecks; a ordem de subida respeita `depends_on: service_healthy`.

## Estrutura

```text
docker-compose.yml
.env.example                  configuração (copie para .env; nunca versione o .env)
models/                       modelo_rul_bucha.joblib + model_card.json (importados)
data/                         dados_replay_teste.csv.gz (importado)
scripts/importar_pacote.sh    copia o pacote do repositório de treino
services/
  common/jsonlog.py           logger JSON compartilhado (stdout + volume)
  sensor_simulator/           simulador da frota
  inference/                  API de inferência (+ features.py do treino)
  integrations/               ponte para a Lambda (local ou aws)
  dashboard/                  Streamlit: métricas e logs
aws/
  lambda_function.py          código da Lambda (arquivo único)
  iam_politica_*.json         políticas IAM de menor privilégio
  evento_teste.json           evento para testar no console
  PASSO_A_PASSO_AWS.md        guia de implantação
```

## Ajustes de velocidade e carga

No `.env`: `TICK_SECONDS` e `ROWS_PER_TICK` (o padrão, 12 leituras de 2 h a cada 2 s, simula 1 dia a cada 2 s; um ciclo completo leva ~23 min, porque a unidade mais longa tem ~690 dias), `UNITS` (subconjunto de unidades) e `LOOP` (repetir o replay). A inferência calcula a frota inteira numa única chamada ao modelo (no container, ~155 ms p50 e ~260 ms p95 por tick com 10 unidades). Se a latência p95 do dashboard passar de `TICK_SECONDS`, aumente o tick ou reduza as unidades.
