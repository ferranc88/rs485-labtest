# Metodologia: validar mediaconverters de fibra (cobre → fibra)

**Idea:** el mateix banc i les mateixes proves, canviant **només el medi**. El
que canvia entre cobre i fibra és el que hi posen els convertidors.

- Falla en cobre i en fibra → problema del **banc** (adaptadors, cable, PC).
- Passa en cobre i falla en fibra → atribuïble als **convertidors**.
- Les diferències numèriques (latència, marge de baud) mesuren el que
  **afegeix** el convertidor: retard, distorsió d'amplada de pols, jitter.

## El mode `cobre-fibra` (tot d'una tirada)

```bash
rs485-labtest cobre-fibra --port /dev/ttyACM0 --slave-port /dev/ttyACM1 \
    --interface rs485-full --baud 307200 --profile standard --label NDR6
```

(o des del `wizard`, mode `cobre-fibra`)

L'eina fa:

1. **Fase COBRE.** Et demana que connectis el muntatge de referència:
   ```
   adaptador A ──cable curt de coure (120 Ω als extrems)── adaptador B
   ```
   Corre la bateria i, per defecte, el `margin`. Informes amb etiqueta
   `NDR6_cobre`.
2. **Canvi de muntatge.** Et demana que posis els mediaconverters al mig,
   sense tocar res més del banc:
   ```
   adaptador A → conv. → fibra → conv. → adaptador B
   ```
3. **Fase FIBRA.** La mateixa bateria i el mateix `margin`, amb **la mateixa
   seed i els mateixos paràmetres**. Etiqueta `NDR6_fibra`.
4. **Comparació automàtica.** Desa `rs485_NDR6_cobre_vs_fibra_*.md` i surt amb
   codi 1 si hi ha regressions. Si tens Telegram configurat, t'envia el resum.

### El control d'eco local

El primer test després del `sanity` és `local_echo_check`: envia trames que el
slave ignora i exigeix que no torni res. **Si falla en coure, el banc s'enganya
a si mateix** (un adaptador retorna el que el master transmet) i la comparació
no valdria res: la campanya s'atura i et pregunta si vols continuar igualment.

## Com llegir la comparació

- **Regressions**: tests que passen en coure i fallen en fibra. És el resultat
  que importa.
- **Retard afegit**: mediana de Δp50 (anada i tornada; la meitat per sentit).
- **Marge consumit**: punts de desajust de baud que es menja el convertidor.
  Referència: el link sencer hauria d'aguantar **≥ ±2 %** (±1 % és el mínim dur).

## Opcions útils

| Opció | Què fa |
|---|---|
| `--no-margin` | només la bateria a cada fase (més ràpid) |
| `--margin-step`, `--margin-max`, `--margin-duration` | resolució i durada del `margin` |
| `--seed N` | fixa la seed (si no, se'n tria una i es fa servir a les dues fases) |
| `--profile`, `--tests`, `--bauds` | com a la bateria normal |

## Per peces (si no vols la campanya sencera)

```bash
rs485-labtest duo ... --label NDR6_cobre --seed 42
rs485-labtest margin ... --label NDR6_cobre
# canvi de muntatge
rs485-labtest duo ... --label NDR6_fibra --seed 42
rs485-labtest margin ... --label NDR6_fibra
rs485-labtest compare results/rs485_NDR6_cobre_*.json results/rs485_NDR6_fibra_*.json
```

## Què NO fa

Diu **què** falla i **quant**; el **per què** (flancs, reflexions, distorsió de
pols) es mira amb sonda diferencial a l'oscil·loscopi.
