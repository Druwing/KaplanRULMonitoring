# Copia o pacote exportado pelo repositorio de treino para este projeto (Windows).
# Uso, a partir da raiz do projeto:
#   powershell -ExecutionPolicy Bypass -File scripts\importar_pacote.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\importar_pacote.ps1 -Treino C:\caminho\KaplanRULPredictionModel
param(
  [string]$Treino = "..\KaplanRULPredictionModel",
  [string]$Dataset = "realistic"
)
$ErrorActionPreference = "Stop"

$Raiz = Split-Path -Parent $PSScriptRoot
if (-not [System.IO.Path]::IsPathRooted($Treino)) { $Treino = Join-Path $Raiz $Treino }
$Pacote = Join-Path $Treino "outputs\$Dataset\servico"

if (-not (Test-Path (Join-Path $Pacote "model_card.json"))) {
  throw "Pacote nao encontrado em $Pacote. Rode 'python main.py' no repositorio de treino."
}

Copy-Item (Join-Path $Pacote "modelo_rul_bucha.joblib") (Join-Path $Raiz "models") -Force
Copy-Item (Join-Path $Pacote "model_card.json") (Join-Path $Raiz "models") -Force
Copy-Item (Join-Path $Pacote "dados_replay_teste.csv.gz") (Join-Path $Raiz "data") -Force
Copy-Item (Join-Path $Pacote "features.py") (Join-Path $Raiz "services\inference\features.py") -Force

Write-Host "Pacote importado de $Pacote"
Write-Host "Proximo passo: docker compose up -d --build inference"