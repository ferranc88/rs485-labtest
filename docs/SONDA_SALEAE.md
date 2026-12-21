# Mode `sonda`: què passa de veritat al driver

El mode `bus` sap si una trama ha arribat o no. La `sonda` mira els pins del
driver amb un Saleae mentre corre el mateix trànsit, i compara **trama a trama**
el que ha generat el PC amb el que es veu a cada punt. Diu:

- **En quin tram es perd** cada interrogació fallada.
- **Quant triga el driver a deixar anar el bus** (alta impedància), en µs.
- **La velocitat real** i quant es deformen els bits a cada punt.
- **El retard** de cada tram.

Les trames es casen pel número de seqüència, així que no cal sincronitzar res.

## Abans de connectar res

- **El Saleae no està aïllat.** La seva massa és la del PC. No el connectis
  mentre s'injecta tensió de mode comú, ni a dos convertidors amb masses
  diferents: comprova abans amb el multímetre que entre les dues masses hi ha
  0 V.
- Punxa als pins lògics del transceptor (**DI, DE, RO**), no als borns A i B. A
  i B són diferencials i en digital cada fil per separat enganya.
- La massa de cada punta, al GND del mateix convertidor i a prop del xip.
- Models: **Logic 8, Logic Pro 8 i Logic Pro 16**.

## Preparar el PC (un cop)

```bash
cd ~/rs485-labtest && git pull && source .venv/bin/activate
pip install logic2-automation
```

Permís per a l'USB a Linux (instruccions de Saleae; la regla ve dins del paquet):

```bash
sudo cp "$(find .venv -name 99-SaleaeLogic.rules | head -1)" /etc/udev/rules.d/
```

Després **desendolla i torna a endollar** el Saleae. El programa Logic 2 ha
d'estar **tancat**: si és obert, es queda el dispositiu.

## On va cada punta

Cada punta es diu `convertidor.PIN`. Amb el convertidor de la central (`conv1`) i
el d'un mòdul (`conv2`):

```
 PC central ── adaptador ──[ conv1 ]══ fibra ══[ conv2 ]── adaptador ── mòdul
                             RO  DI              DI DE RO
 pregunta:                   RO ───────────────→ DI
 resposta:                       DI ←────────────────── RO
```

| Canal | Punt | Què hi passa |
|---|---|---|
| 0 | `conv1.RO` | la pregunta, tal com surt del coure cap a la fibra |
| 1 | `conv2.DI` | la pregunta, després de la fibra, entrant al driver |
| 2 | `conv2.DE` | quan el driver ocupa el bus i quan el deixa anar |
| 3 | `conv2.RO` | la resposta del mòdul |
| 4 | `conv1.DI` | la resposta, després de la fibra |

No calen tots. Amb **conv2.DI i conv2.DE** ja surt el temps d'alta impedància;
afegint **conv1.RO** ja se sap si la fibra perd preguntes. Els noms els tries tu,
però `DI`, `DE` i `RO` d'un mateix convertidor han de portar el mateix davant.

## Passos

**1. Comprovar les puntes** (no toca el bus; engega un test en un altre
terminal perquè hi hagi trànsit):

```bash
rs485-labtest sonda --check --seconds 2 \
    --ch 0=conv1.RO 1=conv2.DI 2=conv2.DE 3=conv2.RO 4=conv1.DI
```

Cada canal ha de dir quants canvis veu i a quina velocitat. «Sense activitat» =
punta mal posada.

**2. Capturar i comparar.** Atura abans qualsevol altre test. La primera
velocitat ha de ser una que vagi bé, perquè d'allà s'aprèn el camí:

```bash
rs485-labtest sonda --port /dev/ttyUSB0 --slave-ports /dev/ttyACM1 /dev/ttyACM0 \
    --bauds 115200 230400 235200 250000 \
    --ch 0=conv1.RO 1=conv2.DI 2=conv2.DE 3=conv2.RO 4=conv1.DI --label conv_A
```

O `rs485-labtest wizard`, mode `sonda`.

**3. Llegir `analisi.md`** a `results/sonda_<etiqueta>_<data>/`. La captura queda
desada i es pot tornar a analitzar sense maquinari:

```bash
rs485-labtest sonda --replay results/sonda_conv_A_...
```

## Com llegir el resultat

| Què surt | Què vol dir |
|---|---|
| `pregunta: entre conv1.RO i conv2.DI` | s'ha perdut a la fibra o als dos convertidors |
| `pregunta: entre el PC central i conv1.RO` | adaptador de la central, cable o receptor de conv1 |
| `resposta: entre … / mòdul N i conv2.RO` | el mòdul no ha contestat, o el seu tram de coure |
| `velocitat real` lluny de la demanada | l'**adaptador** no genera aquella velocitat: no és culpa del convertidor |
| `zeros +X%` que creix d'un punt al següent | aquell tram deforma els bits |
| `deixa anar el bus` més llarg que el que triga el mòdul a contestar | xocarà amb la resposta |
| `trames tallades` | el driver es deshabilita abans de l'últim bit |

## Verificar el test mentre corre (mode `bus --ch`)

La `sonda` fa una captura curta per velocitat. Si el que vols és que **el test
de sempre** (instal·lació, pujades, sostingut, sense final) es comprovi tot sol
al cable, posa-hi les puntes amb `--ch`:

```bash
rs485-labtest bus --port /dev/ttyUSB0 --slave-ports /dev/ttyACM1 /dev/ttyACM0 \
    --install generic --ch 0=conv.DI 1=conv.DE 2=conv.RO --label verificat
```

(o al `wizard`, mode `bus`: «Verificar cada esglaó amb el Saleae?»)

- El Saleae captura a trossos de 2 s mentre corre cada esglaó.
- Cada esglaó surt a la consola amb una línia `✔ al cable: …` o `✖`, amb el que
  no quadra: «la central diu 307200 bps i al cable van a 230400», «la pausa havia
  de ser d'almenys 1 ms i al cable n'hi ha de 0,4 ms», «12 respostes que el test
  dona per perdudes sí que arriben senceres al cable»…
- **Panell en directe**, amb la velocitat real a cada moment. Si llances el test
  dins de `tmux` (`tmux new -A -s feina`), el terminal es parteix: el test a
  l'esquerra i el Saleae a la dreta. Si no, s'obre en una finestra, i si no hi ha
  escriptori (per SSH), el pots obrir en un altre terminal:
  ```bash
  rs485-labtest saleae-panell
  ```
  ![Panell en directe del Saleae](img/saleae_panell.svg)
  A dalt hi ha la **senyal** de cada punta: l'últim intercanvi sencer (si n'hi ha
  cap de fallat, aquell), el primer byte bit a bit i el DE deixant anar el bus. És
  una foto de l'última captura, es renova cada 2-3 s. Un tram ple (█) vol dir
  «aquí hi ha dades», però massa juntes per distingir els bits a aquella escala.
- L'informe porta la taula **«el que diu el test i el que hi ha al cable»**.
  Només es desen les captures que no coincideixen.

### Una estona a cada velocitat (mode `genera`)

Per mirar el senyal amb calma. Parla amb un mòdul i amb l'altre, per torns, el
temps que diguis a cada velocitat. **No s'atura si falla**: precisament és el que
es vol veure.

```bash
rs485-labtest genera --port /dev/ttyUSB0 --slave-ports /dev/ttyACM1 /dev/ttyACM0 \
    --bauds 57600 115200 230400 307200 --seconds 60 \
    --ch 0=conv.DI 1=conv.DE 2=conv.RO --loop
```

El panell diu a quina velocitat és, quant li queda i quina és la real. En acabar
(o amb Ctrl-C) surt una taula amb el que ha contestat cada mòdul i a quina
velocitat parla de debò. Els mòduls s'arrenquen de nou a cada velocitat (un parell
de segons sense senyal entre l'una i l'altra).

### Senyal en directe de veritat: `genera --logic2`

El panell ensenya fotos cada 2-3 s. Per veure passar el senyal, el Logic 2:

```bash
rs485-labtest genera ... --logic2 \
    --ch 1=C.DE 2=C.DI 3=C.RO 5=M1.DE 6=M1.DI 7=M1.RO
```

L'obre sol a la meitat dreta de la pantalla de l'equip que té el Saleae, posa el nom
als canals i grava seguit mentre dura cada velocitat. Noms curts: a la columna del
Logic 2 hi caben uns cinc caràcters.

Instal·lació (un cop), amb l'AppImage de saleae.com/downloads:

```bash
mkdir -p ~/Logic2 && cd ~/Logic2 && chmod +x Logic-*.AppImage && ./Logic-*.AppImage --appimage-extract
pip install python-xlib        # dins del venv: per col·locar la finestra
```

### Veure-ho també al Logic 2 en els altres modes

El Saleae només el pot tenir **un programa alhora**. Per això, o bé el Logic 2 està
tancat i el fem servir nosaltres directament, o bé està obert i hi passem per dins:

1. Obre el Logic 2 amb l'automatització activada (o activa-la al final de les
   preferències del programa):
   ```bash
   ./Logic-2.x.x-linux-x64.AppImage --automation
   ```
2. Afegeix `--logic2` a la comanda de sempre (`bus --ch ...` o `sonda`).

Cada captura de 2 s surt al Logic 2 com una pestanya, amb els canals ja amb nom;
la nova substitueix l'anterior i, en acabar, l'última hi queda oberta per mirar-la
amb calma. No toquis el botó de capturar mentre corre el test. El Logic 2 gasta
CPU: si el PC va just, els temps del test se'n poden ressentir.

Sense tenir-lo obert, les captures que **no coincideixen** també es poden mirar
després: a la seva carpeta hi ha `captura.sal`, que obre el Logic 2.

Com a mínim cal una punta que vegi les **preguntes** (el `RO` del convertidor de
la central o el `DI` del d'un mòdul). Amb DI, DE/RE i RO d'un mateix convertidor
ja es veu tot: preguntes, respostes i quant triga a deixar anar el bus.

**Entre dues captures hi ha un forat** de poques desenes de ms. El panell diu
quina part del temps s'ha mirat de veritat (`temps mirat`). Per vigilar és prou;
per comptar errors, mana el test.

## Què NO fa

- No mesura nivells ni flancs d'A i B: això demana l'oscil·loscopi o els canals
  analògics del Saleae.
- L'alta impedància es dedueix del **DE**. Si el convertidor no té un pin DE
  accessible (control automàtic dins del xip), aquest temps no surt.
- Si cal més resolució, `--sample-rate` (per defecte 25 MS/s, 40 ns). Un DE
  actiu a nivell baix es diu amb `--de-active-low`.
