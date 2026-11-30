#!/usr/bin/env bash
# Copia o pacote exportado pelo repositório de treino para este projeto.
# Uso: scripts/importar_pacote.sh [caminho/do/KaplanRULPredictionModel] [dataset]
set -euo pipefail
TREINO="${1:-../KaplanRULPredictionModel}"
DATASET="${2:-realistic}"
PACOTE="$TREINO/outputs/$DATASET/servico"
RAIZ="$(cd "$(dirname "$0")/.." && pwd)"

if [[ ! -f "$PACOTE/model_card.json" ]]; then
  echo "Pacote não encontrado em $PACOTE — rode 'python main.py --dataset $DATASET' no repositório de treino." >&2
  exit 1
fi
cp "$PACOTE/modelo_rul_bucha.joblib" "$PACOTE/model_card.json" "$RAIZ/models/"
cp "$PACOTE/dados_replay_teste.csv.gz" "$RAIZ/data/"
cp "$PACOTE/features.py" "$RAIZ/services/inference/features.py"
echo "Pacote importado de $PACOTE:"
python3 -c "import json,sys;c=json.load(open('$RAIZ/models/model_card.json'));print(' modelo:',c['model_type'],'| alvo:',c['target_transform'],'| criado:',c['created_utc']);print(' versões:',c['versions'])"
echo "Lembre de rebuildar a inferência: docker compose up -d --build inference"
