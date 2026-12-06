# hadron-tools

Ferramentas para a câmera térmica da Teledyne FLIR **Hadron 640R** (núcleo térmico Boson 640) ligada por USB.

## Conteúdo

| Pasta | O que tem |
|---|---|
| `painel/` | Painel local no navegador: imagem ao vivo, temperaturas, paletas, faixas de temperatura, medição de região, ajustes da câmera, gravação e reprodução de logs |
| `scripts/` | Scripts avulsos (`medir_temperatura.py`: lê uma imagem e salva `temperatura.png` com a escala) |
| `docs/` | Ligação das placas e protocolo da porta de controle |

## Requisitos

- Windows 10 ou 11 (o vídeo é lido pelo Media Foundation)
- Python 3.10 ou mais novo
- Câmera ligada ao PC pelo CON3 (veja `docs/ligacao.md`)

```powershell
pip install -r requirements.txt
```

## Painel

Dê dois cliques em `painel.bat`, na raiz do projeto, ou rode:

```powershell
.\painel.bat
```

Abre `http://localhost:8640`. Feche o Boson GUI e o app Câmera antes: eles disputam a câmera com o painel.

O painel só muda a câmera quando você pede (recalibrar, ganho, ajustes, reiniciar) e nunca grava nada como padrão de inicialização. Os ajustes valem até a câmera ser desligada.

Arquivos criados ao lado do painel (fora do git):

- `logs/`: gravações (imagens, telemetria, comunicação TX/RX). Cada log tem `config.json` explicando os arquivos.
- `capturas/`: fotos, vídeos e relatórios.
- `ajustes_originais_<série>.json`: valores encontrados na primeira leitura, para o botão "Valores originais".

## Câmera

- Boson `20640AS32-6PMRX`, USB `09CB:4007`
- Vídeo Y16 640x514 a 60 quadros/s: 2 linhas de telemetria + 512 de imagem
- Kelvin = valor x 0,01 no ganho alto, x 0,02 no ganho baixo
- Precisão de ±5 °C
