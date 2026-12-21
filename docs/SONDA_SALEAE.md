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
- **El senyal es mira al Logic 2**, que s'obre sol a la meitat dreta de la pantalla
  (vegeu més avall). El terminal només ensenya el test i les xifres.
- L'informe porta la taula **«el que diu el test i el que hi ha al cable»**.
  Només es desen les captures que no coincideixen.

### Una estona a cada velocitat (mode `genera`)

Per mirar el senyal amb calma. Parla amb un mòdul i amb l'altre, per torns, el
temps que diguis a cada velocitat. **No s'atura si falla**: precisament és el que
es vol veure.

```bash
rs485-labtest genera --port /dev/ttyUSB0 --slave-ports /dev/ttyACM1 /dev/ttyACM0 \
    --bauds 57600 115200 230400 307200 --seconds 60 \
    --ch 1=C.DE 2=C.DI 3=C.RO 5=M1.DE 6=M1.DI 7=M1.RO --loop
```

**Canviar a mà:** amb `--manual` s'està a cada velocitat fins que premis Enter. `a`
torna a l'anterior, un número (p. ex. `307200`) hi va directe i `q` acaba.

A cada velocitat respon dues preguntes per separat:

- **El PC genera el que toca?** Ho diu el Saleae al primer punt on veu les preguntes:
  la velocitat real és a menys d'un 1 % de la demanada, tots els missatges que el test
  diu que ha enviat hi són idèntics byte a byte, i els bits no surten deformats.
- **Els mòduls contesten?** Si aquí diu NO i a dalt diu SÍ, el problema no és del PC.

Per comprovar-ho amb el màxim de missatges, `--headless`: no obre el Logic 2 i mesura
tota l'estona, no només els primers 3 s de cada velocitat.

En acabar (o amb Ctrl-C) surt una taula amb el que ha contestat cada mòdul i a
quina velocitat parla de debò. Els mòduls s'arrenquen de nou a cada velocitat (un
parell de segons sense senyal entre l'una i l'altra).

### El mediaconverter passa bé el senyal? (mode `injecta`)

Prova només l'anada i **no necessita els mòduls**: la central envia missatges coneguts
i es fan dues comprovacions separades.

```bash
rs485-labtest injecta --port /dev/ttyUSB0 --manual \
    --ch 1=C.DE 2=C.DI 3=C.RO 4=M1.DI 5=M1.RO 7=M1.DE
```

1. **PC → driver del màster** (`C.RO`): hi arriba idèntic el que s'ha generat?
2. **Driver del màster → driver del mòdul** (`M1.DI`): n'ha sortit el mateix que hi ha
   entrat? Això és el mediaconverter sol.

- El senyal del PC entra al convertidor del màster pel seu **RO** (el receptor), i surt
  pel **DI** del convertidor del mòdul. El del màster s'ha de dir `C`.
- Els patrons es diuen per separat: un convertidor pot passar dades aleatòries i fallar
  amb tot zeros o tot uns.
- Si al driver del màster ja no hi entra cap missatge bo, es compara el senyal canvi per
  canvi; si tampoc no es pot, ho diu en lloc de culpar el convertidor.
- Amb `--manual`: Enter, `a`, un número, `v` i `q`, com al mode `genera`.
- Es pot deixar sol a una velocitat. Ho torna a comprovar cada 5 minuts (3 segons cada
  cop) i, si Telegram està configurat, envia un report cada hora amb dues imatges. Es
  canvia amb `--report-every MINUTS`; 0 = cap.
- El Logic 2 grava en directe 10 minuts i després descansa, per no omplir la RAM; el test
  no s'atura. `v` el torna a posar en directe.

### El Logic 2 al costat, en directe i amb analitzadors

`genera --ch ...` i `bus --ch ...` obren sols el Logic 2 a la meitat dreta de la
pantalla de l'equip que té el Saleae. A cada velocitat o esglaó:

1. Fan una captura de 3 s, que és la que es mesura per a l'informe.
2. Hi posen el nom dels canals i **dos analitzadors per senyal**: els bytes (*Async
   Serial*, a la velocitat del moment) i les **nostres trames**.
3. El Logic 2 grava **en directe** la resta de l'estona, descodificant.

Sobre el senyal hi surt, per exemple, `→ mòdul 2 · #548 · 57614 bps (+0.0%) · 82 B · CRC
bo` i després `← mòdul 2 · #548 · 57950 bps (+0.6%) · 76 B · CRC bo`. La velocitat és la
mesurada en aquella trama. La taula de la dreta porta el mateix en columnes, i la
fletxa de cada fila salta a la trama. Amb `v` (mode manual) es congela per mirar-ho amb
calma. La gravació torna a començar cada minut, per no omplir la memòria. El `#` és el número de la interrogació, el mateix
que diu el test (`va per la #548`). Una pregunta sense cap `←` amb el seu número és
una que no ha tornat. En vermell, `✖ CRC DOLENT`, `✖ trama a mitges` o `✖ byte trencat`.

Noms de punta curts (`C.DI`, `M1.RO`): a la columna del Logic 2 hi caben uns cinc
caràcters. Pots fer zoom, moure't enrere i posar cursors mentre grava; no premis el
botó de gravar ni tanquis la pestanya. Amb `--headless` no s'obre i només mesura.

Instal·lació (un cop), amb l'AppImage de saleae.com/downloads a `~/Logic2`:

```bash
cd ~/Logic2 && chmod +x Logic-*.AppImage && ./Logic-*.AppImage --appimage-extract
pip install -e ".[saleae]"     # dins del repo, amb el venv actiu
```

Si el tens en un altre lloc, digues on és amb `RS485_LOGIC2`. Per engegar la gravació
fa servir el port de depuració del Logic 2 (9223, només accessible des del mateix
equip). Les captures que **no coincideixen** es desen amb `captura.sal`, que també
obre el Logic 2.

## Què NO fa

- No mesura nivells ni flancs d'A i B: això demana l'oscil·loscopi o els canals
  analògics del Saleae.
- L'alta impedància es dedueix del **DE**. Si el convertidor no té un pin DE
  accessible (control automàtic dins del xip), aquest temps no surt.
- Si cal més resolució, `--sample-rate` (per defecte 25 MS/s, 40 ns). Un DE
  actiu a nivell baix es diu amb `--de-active-low`.
