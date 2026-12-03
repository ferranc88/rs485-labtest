# Metodologia: validar mediaconverters de fibra (cobre → fibra)

**Idea:** el mateix banc i les mateixes proves, canviant **només el medi**. El
que canvia entre cobre i fibra és el que hi posen els convertidors.

- Falla en cobre i en fibra → problema del **banc** (adaptadors, cable, PC).
- Passa en cobre i falla en fibra → atribuïble als **convertidors**.
- Les diferències numèriques (latència, marge de baud) mesuren el que
  **afegeix** el convertidor: retard, distorsió d'amplada de pols, jitter.

## Regles perquè la comparació sigui justa

Mateixa `--seed`, mateix `--profile`, mateix `--baud`, mateixa `--interface`,
mateixos adaptadors i mateix PC. El cable de coure de referència, **curt i ben
terminat** (120 Ω als dos extrems en RS-485). Etiquetes clares.

## Fase 1 — Referència en coure

```
[PC] → adaptador A ──cable curt de coure──→ adaptador B → [PC]
```

```bash
rs485-labtest duo --port /dev/ttyACM0 --slave-port /dev/ttyACM1 \
    --interface rs485-full --baud 307200 --profile standard --seed 42 \
    --label NDR6_cobre
rs485-labtest margin --port /dev/ttyACM0 --slave-port /dev/ttyACM1 \
    --baud 307200 --label NDR6_cobre
```

El primer test després del `sanity` és el **control d'eco local**
(`local_echo_check`): envia trames que el slave ignora i exigeix que no torni
res. **Si falla, el banc s'enganya a si mateix** (un adaptador o convertidor
retorna el que el master transmet) i la resta de PASS poden ser falsos:
atura't i arregla-ho abans de seguir.

## Fase 2 — El mateix, a través de fibra

```
[PC] → adaptador A → NDR6 ══fibra══ NDR6 → adaptador B → [PC]
```

Exactament les mateixes dues ordres, canviant només l'etiqueta:
`--label NDR6_fibra`.

## Fase 3 — Comparar

```bash
rs485-labtest compare results/rs485_NDR6_cobre_*.json results/rs485_NDR6_fibra_*.json \
    --out results/cobre_vs_fibra.md
rs485-labtest compare results/rs485margin_NDR6_cobre_*.json results/rs485margin_NDR6_fibra_*.json
```

- **Regressions**: tests que passen en coure i fallen en fibra (codi de sortida 1
  si n'hi ha).
- **Retard afegit**: mediana de Δp50 (anada i tornada; la meitat per sentit).
- **Marge consumit**: punts de desajust de baud que es menja el convertidor.
  Referència: el link sencer hauria d'aguantar **≥ ±2 %** (±1 % és el mínim dur).

## Fase 4 — Proves guiades (només en fibra)

```bash
rs485-labtest fiber-events --port /dev/ttyACM0 --slave-port /dev/ttyACM1 \
    --baud 307200 --label NDR6_fibra
```

L'eina demana accions físiques i mesura el bus mentre les fas:

| Prova | Què exigeix |
|---|---|
| `fiber_cut_glitch` | cap brossa mentre desconnectes la fibra |
| `fiber_cut_isolates` | amb la fibra fora, el senyal NO arriba (si arriba, la fibra no és al camí: pont de coure o cablejat equivocat) |
| `fiber_cut_silent` | amb la fibra fora, el bus de coure queda mut |
| `fiber_reconnect_glitch` | cap brossa en reconnectar |
| `fiber_recovery` | es recupera sol, i torna a anar net (s'apunta el temps) |
| `power_off_glitch` / `power_on_glitch` | cap brossa en apagar ni en arrencar el convertidor |
| `power_recovery` | es recupera sol després del reinici |

`--no-power` salta la part del reinici; `--window` són els segons que tens per
fer cada acció. Tot això també és al `wizard` (modes `margin` i `fiber-events`).

## Què NO fa

Diu **què** falla i **quant**; el **per què** (flancs, reflexions, distorsió de
pols) es mira amb sonda diferencial a l'oscil·loscopi. El pressupost òptic
(atenuador variable) no està automatitzat.
