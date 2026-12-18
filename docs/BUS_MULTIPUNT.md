# Mode `bus`: una central i N mòduls, fins que peta

Simula un bus d'intrusió (una central que interroga expansors i teclats) sobre
els mediaconverters de fibra, i l'empeny per sobre del normal fins a trobar on
falla, quin mòdul falla primer i en quin sentit.

## Muntatge

Tot penja d'un sol PC: un adaptador USB-RS485 per a la central i un per a cada
mòdul, cadascun connectat al seu mediaconverter.

```
            ┌─ USB ─ adaptador 0 ─ conv. ─┐
            │        (central)            │
   PC ──────┼─ USB ─ adaptador 1 ─ conv. ─┤
            │        (mòdul 1)            ├── bus de fibra
            ├─ USB ─ adaptador 2 ─ conv. ─┤
            │        (mòdul 2)            │
            └─ USB ─ adaptador 3 ─ conv. ─┘
                     (mòdul 3)
```

## Configuració

Amb l'assistent: `rs485-labtest wizard`, mode `bus`. Pregunta, per ordre:

1. **Instal·lació a imitar.** Fixa baud, format i pauses de partida.
2. **Port de la central.**
3. **Quants mòduls i el port de cadascun.** Les adreces (1, 2, 3...) les posa
   l'eina en aquest ordre; no cal configurar res als equips.
4. **Velocitat màxima** a provar i **minuts sostinguts** al límit.
5. **Etiqueta**, notes i Telegram.

O directament:

```bash
rs485-labtest bus --port /dev/ttyACM0 \
    --slave-ports /dev/ttyACM1 /dev/ttyACM2 /dev/ttyACM3 \
    --install spc --label BUS_fibra
```

`--slave-ports auto` agafa com a mòduls **tots** els altres ports sèrie del PC:
fes-ho servir només si no hi ha res més connectat.

## Instal·lacions

| `--install` | Partida | D'on surt |
|---|---|---|
| `spc` | 307200 8N1 | Baud: manual Vanderbilt I-200572-b. Format i pauses: suposats |
| `galaxy` | 9600 8N2, ~10 ms | Enginyeria inversa publicada a revk.uk, no document oficial |
| `osdp` | 9600 8N1 | Baud habitual de partida; pauses suposades |
| `generic` | 115200 8N1 | Valors típics, sense fabricant |

`--baud`, `--parity` i `--stopbits` manen sobre el perfil.

**Límits de la simulació:**

- Es copia la *forma* del trànsit (velocitat, mides, pauses), **no el protocol**
  del fabricant. No s'hi pot connectar cap equip real.
- L'X-BUS d'SPC en llaç o branca és una **cadena de trams aïllats**, on cada
  expansor regenera el senyal. Aquest mode posa tots els mòduls en paral·lel,
  que és la configuració *multi-drop* del manual (màxim 8 mòduls per port i
  200 m).
- **Ajax** no hi és: Fibra és una tecnologia propietària i no hi ha publicat ni el
  nivell elèctric ni la velocitat. Un perfil "ajax" seria inventat, i no està
  confirmat que el seu bus pugui passar per un convertidor RS-485.

## Què fa

| Fase | Què prova |
|---|---|
| 1. Hi són tots? | interroga cada adreça; si en falta cap, s'atura i diu quina |
| 2. Instal·lació | trànsit normal amb tots els mòduls. Aquí no s'admet cap error |
| 3. Pausa | interroga cada cop més seguit, fins a 0 ms |
| 4. Mida | trames de 16 a 1000 B |
| 5. Bus al 100 % | la central parla sense parar; es compta què perd cada mòdul |
| 6. Xocs | tots els mòduls contesten alhora; es mira si el bus es recupera |
| 7. Velocitat | puja de baud fins que peta i afina el punt exacte |
| 8. Sostingut | tot al límit alhora (`--soak`). Si falla, baixa un esglaó i repeteix |
| 9. Final | comprova que tots els mòduls encara contesten |

Si el bus queda mut a una velocitat, els mòduls tornen sols a la de partida al
cap de 2 s: no cal tocar res.

## Sense final, amb informes per Telegram

```bash
rs485-labtest bus --port ... --slave-ports ... --install spc --loop --label BUS_fibra
```

En acabar la fase 9 torna a començar, volta rere volta, fins que l'aturis amb
Ctrl-C (`--laps N` en fa N i para). Cada volta torna a buscar els límits, així
es veu si es mouen amb les hores (temperatura, alimentació).

- **Avís immediat** quan una volta falla (un mòdul no contesta, no es recupera o
  hi ha errors a la instal·lació normal) i quan el bus es recupera.
- **Informe cada hora** (`--report-min 60`): voltes fetes, interrogacions
  perdudes per mòdul i entre quines velocitats ha quedat el límit. S'envia en
  acabar la volta en curs, mai a mitja mesura.
- **Fitxers:** `*_voltes.jsonl` (una línia per volta), l'informe complet de la
  primera volta i de les que fallen, i `*_resum.md` en aturar.

Cal tenir el Telegram configurat (`rs485-labtest notify-setup`); si no, els
informes només queden al terminal. Per a corrides de dies, llança-ho dins de
`tmux` i desactiva la suspensió automàtica del PC.

## La pantalla

En un terminal es veu una animació del bus: un sol cable amb tots els mòduls
penjant. La pregunta de la central passa per davant de tots i només contesta el que
en té l'adreça. Es veu quina fase corre, què fa i per què, i l'escala de valors provats amb el resultat de
cadascun. El dibuix va alentit (un bus a 307 kbps fa centenars de preguntes per
segon), però **els números són els reals**.

Es dibuixa en un procés a part: la central només li envia missatges i no s'espera
mai, així que no altera les mesures. En acabar, el registre complet queda escrit
al terminal. Amb `--live plain` surt línia a línia, com abans.

Per veure-la sense maquinari: `python scripts/demo_bus_view.py`.

## Com llegir el resultat

- **net / errors / peta**: cap error; se'n perd alguna; algun mòdul en perd més
  del 5 % (`--break-fer`) o el bus queda mut.
- **Peticions que no arriben** = falla el camí central → mòdul.
  **Respostes que no tornen** = falla el camí mòdul → central, o el
  convertidor triga massa a deixar anar el bus.
- **Bus ocupat**: si és baix i tot i així va "a tota pastilla", el coll
  d'ampolla és el PC o l'USB, no el bus.
- **Sostingut** és la xifra que val. Una pujada de 8 s pot sortir neta per sort.
- **sostre**: l'adaptador no accepta aquell baud. No és una fallada del bus.

Codi de sortida 0 si la instal·lació nominal va neta i tots els mòduls es
recuperen; trobar el límit no es considera error.

## És la fibra o són els adaptadors?

El límit que surt és el de **tota la cadena**. Per separar-ho, la mateixa prova
amb els mateixos ports en coure (els adaptadors units directament en un bus) i
després en fibra:

```bash
rs485-labtest bus ... --label BUS_coure
rs485-labtest bus ... --label BUS_fibra
rs485-labtest compare results/rs485bus_BUS_coure_*.json results/rs485bus_BUS_fibra_*.json
```
