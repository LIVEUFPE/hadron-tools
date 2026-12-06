# Porta de controle do Boson

## Fontes

- [A] Boson+ Software IDD rev410: https://groupgets-files.s3.amazonaws.com/Boson_Plus_CZ/Boson%20Plus_User_SDK_Documentation_rev410.pdf
- [B] Boson datasheet rev340: https://groupgets-files.s3.amazonaws.com/boson/documents/Boson%20datasheet,%20102-2013-40,%20Rev%20340.pdf
- SDK 3.0, códigos das funções: https://github.com/ah-gus/BosonSDK (`ClientFiles_C/FunctionCodes.h`)

## Pacote

Serial a 921600 baud, big-endian.

```
8E | 00 | 00000000 | função (4 bytes) | FFFFFFFF | valor | CRC (2 bytes) | AE
```

- CRC: CRC-16 CCITT com início 0x1D0F (`binascii.crc_hqx(dados, 0x1D0F)`), sobre os bytes entre 8E e o CRC.
- Escape: os bytes 8E, 9E e AE dentro do pacote viram `9E` seguido de (byte − 13).
- Resposta: mesmo formato; no lugar de FFFFFFFF vem o resultado (0 = sucesso) e depois os dados.

## Comandos usados pelo painel

| Função | Ler | Alterar | Formato | Fonte |
|---|---|---|---|---|
| Recalibrar agora (FFC) | – | 0x00050007 | – | SDK |
| Ganho (0 alto, 1 baixo, 2 automático) | 0x00050015 | 0x00050014 | u32 | SDK |
| Reiniciar a câmera | – | 0x00050010 | – (pode não responder) | A p.33 |
| Emissividade (%) | 0x00420078 | 0x00420077 | float | SDK |
| Temperatura ambiente (K) | 0x0042007A | 0x00420079 | float | SDK |
| Transmissão do ar (%) | 0x00420074 | 0x00420073 | float | SDK |
| Temperatura do ar (K) | 0x00420076 | 0x00420075 | float | SDK |
| Janela: transmissão, temperatura, reflexão, temp. refletida | 0x0042006E / 6C / 70 / 72 | 0x0042006D / 6B / 6F / 71 | float | SDK |
| Indicador de precisão (spot meter) | 0x00430001 | 0x00430000 | u32 | A p.226 |
| Troca de ganho automático | 0x000500D2 | 0x000500D3 | u32 %, float K, u32 %, float K | B p.41-42 |
| Quadros para trocar o ganho | 0x000500CB | 0x000500CC | u32 | A p.59-60 |
| Segundos mínimos entre trocas | 0x000500CD | 0x000500CE | float | A p.59-60 |
| Reconstruir tabela de temperatura | – | 0x003E0007 | u32 (0 baixo, 1 alto) | SDK |

A lista completa está em `TUNE`, `GET` e `SET` de `painel/painel_termico.py`.

**Não usados de propósito:** `0x00050018` grava os ajustes atuais como padrão de inicialização ("Save Power-On Defaults", A p.34; B p.31). Restaurar padrões de fábrica também não é enviado.

## Telemetria (2 primeiras linhas do quadro Y16)

| Palavra | Conteúdo | Fonte |
|---|---|---|
| 38 | bits 0-1 estado do obturador, 2-4 modo de ganho, 5 FFC necessária, 6 troca de tabela necessária, 7 baixo consumo, 8 superaquecimento | B, tabela de telemetria |
| 193 | Precisão da medição: 1 ótima, 2 boa, 3 estável, 4 instável, 5 desligada | B p.34 (tabela 4) e p.51 |

A precisão vale 5 enquanto o spot meter estiver desligado.
