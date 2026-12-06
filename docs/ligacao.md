# Ligação USB

Caminho que funciona:

```
PC (USB) -> CON3 da placa da câmera -> CON4 -> cabo coaxial -> CON2 da segunda placa -> Hadron
```

- **Use o CON3.** Nesta montagem o CON1 só alimenta.
- **Cabo coaxial invertido:** se a câmera não aparecer no USB, meça a continuidade entre TP6 e TP4. Em curto, o cabo do CON4 está ao contrário. Girar o conector 180° resolveu o problema em 04/12/2026.
- A câmera visível (64 MP) não chega por este USB. Só a térmica aparece.

No Windows, a câmera aparece como:

- câmera de vídeo "FLIR Video" (formatos Y16, entre outros);
- porta serial USB (por exemplo COM14), usada para os comandos.
