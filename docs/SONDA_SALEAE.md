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

## Què NO fa

- No mesura nivells ni flancs d'A i B: això demana l'oscil·loscopi o els canals
  analògics del Saleae.
- L'alta impedància es dedueix del **DE**. Si el convertidor no té un pin DE
  accessible (control automàtic dins del xip), aquest temps no surt.
- Si cal més resolució, `--sample-rate` (per defecte 25 MS/s, 40 ns). Un DE
  actiu a nivell baix es diu amb `--de-active-low`.
