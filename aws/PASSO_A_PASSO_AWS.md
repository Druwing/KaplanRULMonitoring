# Passo a passo: integração na AWS (conta nova, plano gratuito)

Arquitetura montada aqui:

```text
docker compose (seu computador)
 sensor-simulator ─▶ inference ─▶ integrations ──invoke──▶ Lambda kaplan-rul-ingest ──▶ S3 (histórico, estado, alertas)
                         │              ▲                        └─ agravamento ─▶ Gemini (LLM) ─▶ SNS ─▶ e-mail
                         └──────────────┴── métricas / alertas / logs ──▶ dashboard (http://localhost:8501)
```

Tempo estimado: 40–60 min. Use **sempre a mesma região** em todos os passos. Este guia usa **us-east-1 (N. Virginia)**; se escolher outra, troque `us-east-1` onde aparecer.

> Os nomes dos menus do console da AWS mudam de tempos em tempos. Se algum botão não estiver exatamente onde o guia diz, use a barra de busca do topo do console (digite "S3", "SNS", "Lambda", "IAM" ou "Budgets").

---

## 0. Antes de começar (no seu computador)

Suba o projeto em modo **local**, em que a Lambda roda dentro do container `integrations`, sem AWS:

```bash
cd KaplanRULMonitoring
cp .env.example .env            # INTEGRATION_MODE=local
docker compose up -d --build
```

Abra <http://localhost:8501>. Se as métricas, os alertas e os logs aparecem, falta só ligar a nuvem.

## 1. Criar a conta e protegê-la

1. Acesse <https://aws.amazon.com/free> → **Create an AWS account**. Informe e-mail, senha, dados de contato e cartão (exigido para verificação).
2. Na escolha do plano, selecione **Free plan** (gratuito). Contas novas recebem créditos promocionais; Lambda e SNS têm cota gratuita permanente, e o pouco que o S3 usa aqui sai dos créditos.
3. Entre como **usuário raiz** → canto superior direito, nome da conta → **Security credentials** → **Assign MFA device** e ative o MFA (app autenticador no celular).
4. No canto superior direito, selecione a região **US East (N. Virginia) us-east-1**.

## 2. Criar um alerta de gastos (recomendado)

1. Busque **Budgets** → **Create budget** → **Use a template** → **Zero spend budget**.
2. Informe seu e-mail → **Create budget**. Você é avisado se algo sair do gratuito.

## 3. Bucket S3 (histórico)

1. Busque **S3** → **Create bucket**.
2. **Bucket name**: um nome único no mundo, por exemplo `kaplan-rul-historico-<seu-nome>-2026` (minúsculas, sem espaços). Anote: é o seu `NOME-DO-BUCKET`.
3. Mantenha **Block all public access** marcado (padrão) → **Create bucket**.

## 4. Tópico SNS (alertas por e-mail)

1. Busque **SNS** → **Topics** → **Create topic**.
2. **Type**: Standard. **Name**: `kaplan-rul-alertas` → **Create topic**.
3. Copie o **ARN** do tópico (ex.: `arn:aws:sns:us-east-1:123456789012:kaplan-rul-alertas`). O número de 12 dígitos é o seu `ID-DA-CONTA`.
4. No tópico → **Create subscription** → **Protocol**: Email → **Endpoint**: seu e-mail → **Create subscription**.
5. Abra o e-mail "AWS Notification – Subscription Confirmation" e clique em **Confirm subscription**. Sem isso nenhum alerta chega.

## 5. Chave do Gemini (LLM)

1. Acesse <https://aistudio.google.com> com uma conta Google → **Get API key** → **Create API key**.
2. Guarde a chave (não a coloque no código nem no Git).
3. Confira em **Models** um modelo Flash disponível no plano gratuito. O padrão do projeto é o alias `gemini-flash-latest`; se ele não existir na sua conta, use o ID exibido no AI Studio na variável `GEMINI_MODEL`.

> No plano gratuito do Gemini, o Google pode usar os prompts para melhorar seus produtos. Aqui só vão dados sintéticos.

Sem a chave, o sistema continua funcionando: o alerta é enviado com um resumo por regras.

## 6. Função Lambda

1. Busque **Lambda** → **Create function** → **Author from scratch**.
   - **Function name**: `kaplan-rul-ingest`
   - **Runtime**: Python 3.13 (ou a versão Python mais recente da lista)
   - **Architecture**: arm64 (mais barata) ou x86_64
   - Em **Permissions**, deixe **Create a new role with basic Lambda permissions** (dá acesso ao CloudWatch Logs).
   - **Create function**.
2. Aba **Code**: abra `lambda_function.py`, apague o conteúdo, cole **todo** o conteúdo de [`aws/lambda_function.py`](lambda_function.py) e clique em **Deploy**. O arquivo tem o mesmo nome do padrão do console, então o handler `lambda_function.lambda_handler` já funciona.
3. **Configuration → General configuration → Edit**: **Timeout** de 45 s (a chamada ao LLM leva alguns segundos) e **Memory** de 256 MB → **Save**.
4. **Configuration → Environment variables → Edit → Add**:

   | Key | Value |
   |---|---|
   | `S3_BUCKET` | seu `NOME-DO-BUCKET` |
   | `SNS_TOPIC_ARN` | ARN do passo 4 |
   | `GEMINI_API_KEY` | chave do passo 5 |
   | `GEMINI_MODEL` | `gemini-flash-latest` (ou o ID do AI Studio) |
   | `RISK_THRESHOLD_HOURS` | `720` |
   | `CRITICAL_THRESHOLD_HOURS` | `168` |

5. **Permissões para S3 e SNS**: **Configuration → Permissions** → clique no nome da **Execution role** (abre o IAM) → **Add permissions → Create inline policy → JSON**. Cole [`aws/iam_politica_lambda.json`](iam_politica_lambda.json), troque `NOME-DO-BUCKET`, `REGIAO` (`us-east-1`) e `ID-DA-CONTA` → **Next** → nome `kaplan-rul-s3-sns` → **Create policy**.

## 7. Testar a Lambda no console

1. Aba **Test** → **Create new event** → nome `teste-alerta` → cole o conteúdo de [`aws/evento_teste.json`](evento_teste.json) → **Save** → **Test**.
2. Resultado esperado: `statusCode: 200`, com `"alerts"` contendo uma transição `NORMAL → ALERTA` e `llm_source: "gemini"`.
3. Confira:
   - **e-mail**: chega `[ALERTA] RUL bucha Kaplan — Turbine_2-TESTE` com a análise do LLM;
   - **S3**: pastas `kaplan-rul/historico/`, `kaplan-rul/estado/` e `kaplan-rul/alertas/`;
   - **logs**: aba **Monitor → View CloudWatch logs**.

Se `llm_source` vier como `regras (...)`, o texto entre parênteses diz o motivo (chave errada, modelo inexistente, cota). Ajuste `GEMINI_MODEL` ou `GEMINI_API_KEY` e teste de novo.

## 8. Usuário IAM para o seu computador

Não use o usuário raiz para isso: crie um usuário que **só** pode invocar a função.

1. Busque **IAM** → **Users** → **Create user** → nome `kaplan-rul-cliente` (sem acesso ao console) → **Next**.
2. **Attach policies directly** → **Next** → **Create user**.
3. Abra o usuário → **Add permissions → Create inline policy → JSON**. Cole [`aws/iam_politica_cliente.json`](iam_politica_cliente.json), troque `REGIAO` e `ID-DA-CONTA` → nome `kaplan-rul-invocar` → **Create policy**.
4. Aba **Security credentials** → **Create access key** → **Command Line Interface (CLI)** → confirme → **Create access key**. Copie o *Access key ID* e o *Secret access key*: o secret só aparece uma vez.

## 9. Configurar o projeto para usar a AWS

Edite o `.env` do projeto (ele não vai para o Git):

```bash
INTEGRATION_MODE=aws
AWS_REGION=us-east-1
LAMBDA_FUNCTION_NAME=kaplan-rul-ingest
AWS_ACCESS_KEY_ID=...        # do passo 8
AWS_SECRET_ACCESS_KEY=...    # do passo 8
```

No modo `aws`, a chave do Gemini fica **só na Lambda** (passo 6.4): pode deixar `GEMINI_API_KEY` vazia no `.env`.

## 10. Rodar o sistema completo

```bash
docker compose up -d --force-recreate integrations
docker compose logs -f integrations     # deve mostrar "modo aws: invocando Lambda real"
```

O simulador reinicia o replay sozinho a cada ciclo. Para começar do zero agora, rode `docker compose restart sensor-simulator`.

No dashboard (<http://localhost:8501>) o card **Integrações** passa a mostrar `aws`. Os alertas trazem a análise do Gemini gerada na Lambda, o e-mail do SNS chega e os arquivos se acumulam no S3.

Teste rápido da função sem o projeto (exige a AWS CLI v2 configurada com as chaves do passo 8):

```bash
aws lambda invoke --function-name kaplan-rul-ingest --cli-binary-format raw-in-base64-out --payload file://aws/evento_teste.json resposta.json && cat resposta.json
```

## Custos de uma execução completa

| Serviço | Uso por ciclo de replay (10 unidades, ≈46 mil eventos em lotes de 50) | Situação |
|---|---|---|
| Lambda | ~920 invocações | cota gratuita permanente (1 milhão/mês) |
| SNS | ~20 e-mails (ALERTA e CRÍTICO por unidade) | cota gratuita permanente (1.000 e-mails/mês) |
| S3 | ~13 mil requisições e ~20 MB | poucos centavos de dólar, descontados dos créditos |
| CloudWatch Logs | poucos KB | cota gratuita |
| Gemini | ~20 chamadas | plano gratuito do Google |

Com `LOOP=true` o replay se repete indefinidamente. Para economizar, use `LOOP=false` ou limite as unidades com `UNITS=Turbine_2-U021` no `.env`, e pare tudo com `docker compose down` quando não estiver usando.

## Ao terminar o projeto (limpeza)

1. **IAM → Users → kaplan-rul-cliente → Security credentials**: desative e exclua a access key.
2. Exclua a função Lambda, o tópico SNS (e a assinatura) e o bucket S3 (esvazie antes com **Empty**).
3. No projeto: `docker compose down -v` remove containers e o volume de logs.
4. Revogue a chave no Google AI Studio.

## Problemas comuns

| Sintoma | Causa provável |
|---|---|
| `AccessDenied` ao invocar pelo computador | política do passo 8 com região, ID da conta ou nome da função errados |
| Lambda com `AccessDenied` no S3 | política do passo 6.5 sem o nome correto do bucket (incluindo `s3:ListBucket`) |
| Nenhum e-mail chega | assinatura SNS não confirmada (passo 4.5) ou caiu no spam |
| `Task timed out` | timeout da Lambda ainda em 3 s (passo 6.3) |
| `llm_source: regras (Gemini HTTP 404 ...)` | modelo inexistente: ajuste `GEMINI_MODEL` |
| `llm_source: regras (Gemini HTTP 429 ...)` | cota gratuita do Gemini excedida: aguarde ou reduza alertas |
| Dashboard sem dados | veja `docker compose logs sensor-simulator inference`; confira se `models/` e `data/` foram importados (`scripts/importar_pacote.sh`) |
| Erros de integração no dashboard | aba **Logs**, filtro `integrations` / `ERROR`: o texto mostra a resposta da AWS |
| `Invalid bucket name "... "` na Lambda | Espaço no começo ou no fim do valor de uma variável de ambiente (ex.: `S3_BUCKET`). Reedite a variável e apague o espaço |
| `llm_source: regras (The read operation timed out)` ou `Gemini HTTP 503` | O Gemini demorou ou estava sobrecarregado. O alerta sai com o resumo por regras; tente de novo ou troque `GEMINI_MODEL` |
| `docker compose config` mostra `INTEGRATION_MODE: local` com `aws` no `.env` | Uma variável da sessão do PowerShell sobrepõe o `.env`. Rode `Remove-Item Env:INTEGRATION_MODE` e recrie o serviço |