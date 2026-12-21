# Changelog

Format basat en [Keep a Changelog](https://keepachangelog.com/ca/1.1.0/);
versions segons [SemVer](https://semver.org/lang/ca/).

La numeracio arrenca a 0.3.0: les "versions" 1.x/2.x eren l'script monolitic
`rs485_labtest.py` previ al paquet (conservat a `legacy/`).

## [Unreleased]

## [0.15.1] - 2026-12-21

### Changed
- `injecta`, per a proves de dies: el Logic 2 grava en directe els primers 10 minuts de
  cada velocitat i després descansa, perquè gravant sempre omplia la RAM. El test i les
  comprovacions continuen; `v` el torna a posar en directe.

## [0.15.0] - 2026-12-21

### Added
- `injecta --manual` pot quedar-se sol a una velocitat: torna a comprovar-ho cada 5
  minuts i envia un **report per Telegram cada hora** (`--report-every`), amb el resum i
  dues imatges: el Logic 2 i el començament d'un missatge als dos drivers. El primer
  arriba al cap d'un minut.

### Fixed
- El Logic 2 es torna a obrir sol, sense aturar el test, quan omple la memòria.

## [0.14.1] - 2026-12-21

### Added
- `injecta` mesura quant queda del **primer bit** de cada missatge al driver del màster,
  al del mòdul i al bus. És el que ve després d'un silenci i el que cada etapa escurça.

### Fixed
- Un driver que s'engega una mica tard es donava per apagat a mitja trama.

## [0.14.0] - 2026-12-21

### Added
- **Mode `injecta`**: comprova el mediaconverter sol, sense mòduls. La central envia
  missatges coneguts (aleatoris, tot zeros, tot uns, alterns, curts i llargs) i el
  Saleae respon dues preguntes per separat: el que genera el PC arriba bé al driver del
  màster? i, al driver del mòdul, hi surt el mateix? Amb `--manual`, les velocitats es
  passen amb Enter i el Logic 2 queda en directe.

## [0.13.1] - 2026-12-21

### Fixed
- L'analitzador de trames no arrencava: el Logic 2 no reconeixia el paràmetre de la
  velocitat. Ara un test el prova contra el servidor de debò.

## [0.13.0] - 2026-12-21

### Added
- Al Logic 2, cada trama porta la **velocitat mesurada** i quant es desvia de la
  demanada, tant sobre el senyal com a la taula, amb el silenci que la precedeix.
- La taula s'obre sola i només hi ha trames, no els bytes solts.
- `v` (mode manual) **congela** el Logic 2 per mirar una trama amb calma; el test
  continua.
- El zoom s'ajusta a cada velocitat: hi cap una pregunta amb la seva resposta.

### Fixed
- El Logic 2 podia arribar a 4 GB i deixar l'equip sense memòria. La gravació torna a
  començar cada minut, les pestanyes velles es tanquen encara que no es vegin, un
  Logic 2 massa gros es torna a obrir, i amb poca memòria lliure no es grava.

## [0.12.1] - 2026-12-21

### Fixed
- Falsa alarma: els missatges enviats mentre la captura s'engega o s'atura ja no
  compten com a perduts («1 de 114 missatges no hi arriben idèntics»).

## [0.12.0] - 2026-12-21

### Added
- **`genera --manual`**: s'està a cada velocitat fins que premis Enter. `a` torna a
  l'anterior, un número hi va directe (encara que no fos a la llista) i `q` acaba amb
  la taula. També al wizard.

## [0.11.1] - 2026-12-21

### Fixed
- Si el senyal no és bo a la sortida d'un receptor, la conclusió ja no en culpa el PC:
  també pot ser l'adaptador, el cable o aquell receptor.

## [0.11.0] - 2026-12-21

### Added
- `genera` respon per separat, amb SÍ o NO, **si el PC genera el que toca** (ho mesura
  el Saleae: velocitat, missatges idèntics byte a byte i forma dels bits) i **si els
  mòduls contesten**. Al final ho conclou en una frase.

## [0.10.2] - 2026-12-21

### Fixed
- Amb estones molt curtes, el Logic 2 es podia quedar gravant i bloquejar les
  velocitats següents. Ara s'insisteix fins que s'atura i es comprova abans de cada una.

## [0.10.1] - 2026-12-21

### Fixed
- Al Logic 2 es queden obertes les 5 últimes gravacions i les velles es tanquen: en
  una corrida sense final haurien omplert la memòria.

## [0.10.0] - 2026-12-21

### Added
- **Analitzadors al Logic 2, en directe**: `genera` i `bus` amb `--ch` obren sols el
  Logic 2 a la dreta, amb els canals amb nom i dos analitzadors per senyal: els bytes
  a la velocitat del moment i les nostres trames (mòdul, número i CRC). El número és
  el mateix que diu el test, per quadrar-ho a ull. `--headless` per no obrir-lo.

### Removed
- El panell i el dibuix del senyal al terminal (`saleae-panell`): el senyal es mira al
  Logic 2. També `--logic2` a `genera` i `bus`, que ara és el comportament normal.

## [0.9.0] - 2026-12-21

### Added
- **`genera --logic2`** obre sol el Logic 2 a la meitat dreta de la pantalla, amb
  els canals amb nom, i grava **seguit** tota l'estona de cada velocitat, de manera
  que es veu passar el senyal en directe. En acabar cada velocitat s'analitza la
  gravació sencera. El busca a `~/Logic2`, o on digui `RS485_LOGIC2`.

## [0.8.0] - 2026-12-21

### Added
- **Mode `genera`**: comunicació amb un mòdul i l'altre, per torns, `--seconds`
  segons a cada velocitat (`--bauds`), sense aturar-se si falla, i en bucle amb
  `--loop`. Amb `--ch`, el panell del Saleae ho ensenya en directe: velocitat
  actual, temps que queda, velocitat real i senyal. Al final, taula de qui
  contesta a cada velocitat i a quina velocitat parla de debò. També al wizard.
- **Pantalla partida**: dins de `tmux`, el test queda a l'esquerra i el panell del
  Saleae a la dreta, sense obrir cap finestra. Cada senyal surt amb el nom, el
  color, què és i què s'hi ha mesurat, i el dibuix s'adapta a l'amplada.

## [0.7.3] - 2026-12-21

### Fixed
- A la pujada de pausa, el Saleae marca com a no coincident una pausa real molt
  més llarga que la demanada (amb un FTDI i `latency_timer` 16, «0 ms» són uns
  11 ms al cable).
- L'informe deia malament la carpeta de les captures.

## [0.7.2] - 2026-12-21

Primeres correccions amb un Saleae real (Logic 8 al convertidor de la central).

### Added
- El DE diu si cau sempre el mateix temps després de l'últim canvi del DI, és a
  dir, si la direcció la porta un temporitzador fix.

### Fixed
- S'espera fins a 12 s que aparegui el Saleae: acabat d'endollar, carrega el
  firmware i desapareix uns segons de l'USB.
- Els polsos de menys de 0,2 µs al DE són paràsits de la punta i ja no compten
  com a activacions; se'n diu quants n'hi ha.

## [0.7.1] - 2026-12-21

### Added
- El panell del Saleae dibuixa la **senyal** de cada punta (DI, DE, RO): l'últim
  intercanvi sencer (o l'última interrogació fallada), el primer byte bit a bit i
  el moment en què el driver deixa anar el bus.
- **`--logic2`**: captura a través del programa Logic 2 obert (amb
  `--automation`), per veure-hi el senyal en directe alhora que el test.
- Les captures que es desen porten també `captura.sal`, que obre el Logic 2.

## [0.7.0] - 2026-12-21

### Added
- **Mode `bus` verificat amb el Saleae** (`bus --ch 0=conv.DI 1=conv.DE 2=conv.RO`):
  mentre corre la campanya, el Saleae captura a trossos de 2 s
  (`--saleae-chunk`) i cada esglaó es contrasta amb el que diu el test:
  velocitat real de la central i de cada mòdul, pausa real, si totes les
  interrogacions que el test dona per bones surten al cable, respostes que hi
  arriben però el test dona per perdudes, i el temps que el driver triga a
  deixar anar el bus. L'informe porta la taula «el que diu el test i el que hi
  ha al cable». Només es desen les captures que no coincideixen
  (`--keep-captures` per desar-les totes). També al wizard.
- **Panell en directe** (`rs485-labtest saleae-panell`): pantalla a part amb la
  velocitat dita i la real, l'historial de captures, cada punta, pauses, temps
  de resposta i del DE. S'obre sol en una finestra nova si l'equip té
  escriptori. L'anàlisi corre en un procés a part, amb prioritat baixa, per no
  destorbar els temps del test.

### Changed
- Les captures de Saleae s'exporten en binari (10-20 vegades més ràpid de
  llegir que el CSV). `--replay` llegeix tots dos formats.
- La traça de la central fa servir el rellotge d'alta resolució i apunta quan
  comença cada interrogació (a Windows, `time.monotonic()` només avança cada
  15,6 ms).

## [0.6.0] - 2026-12-20

### Added
- **Mode `sonda`** (guia a `docs/SONDA_SALEAE.md`): captura els pins del driver
  (DI, DE, RO) amb un Saleae mentre corre el trànsit del bus i compara trama a
  trama el que s'ha generat amb el que es veu a cada punt. Diu en quin tram es
  perd cada interrogació, quant triga el driver a deixar anar el bus, la
  velocitat real i la deformació dels bits. `--check` comprova les puntes i
  `--replay` torna a analitzar una captura. Requereix `logic2-automation`
  (extra `saleae`). També al wizard.

### Fixed
- El wizard i `--slave-ports auto` ja no ofereixen els 32 `ttyS` que Linux llista
  encara que no existeixin.

## [0.5.0] - 2026-12-18

### Added
- **Mode `bus` a voltes** (`--loop` sense final, o `--laps N`): repeteix la
  campanya sencera i torna a buscar els límits a cada volta. Avisa per Telegram
  quan una volta falla i quan es recupera, i envia un informe cada
  `--report-min` minuts (60 per defecte): voltes, interrogacions perdudes per
  mòdul i com es mou la velocitat màxima. Desa una línia per volta
  (`*_voltes.jsonl`) i l'informe complet de la primera i de les que fallen.
  També al wizard.
- **`notify-setup`**: configura Telegram en un pas. Demana el token sense
  mostrar-lo, troba el chat_id, envia un missatge de prova i ho desa a
  `~/.config/rs485-labtest/telegram.env`, només llegible per l'usuari. Funciona
  igual des d'un terminal, per SSH o dins de `tmux` (el `~/.bashrc` no es
  llegeix en shells no interactius). Les variables d'entorn encara manen.
- **Vista animada del mode `bus`** (`--live auto|rich|plain`): dibuixa qui parla
  i cap on, quina fase corre, què fa i per què. Corre en un procés a part per no
  alterar les mesures. Demo sense maquinari: `scripts/demo_bus_view.py`.

## [0.4.0] - 2026-12-15

### Added
- **Mode `bus`** (multipunt; guia a `docs/BUS_MULTIPUNT.md`): una central i N
  mòduls, un port per mòdul i adreces assignades per l'eina. Imita el trànsit
  d'una instal·lació (`--install spc|galaxy|osdp|generic`) i després puja
  ritme, mida i velocitat fins que el bus falla; hi afegeix difusió al 100 %,
  xocs i una càrrega sostinguda al límit (`--soak`). Diu quin mòdul falla
  primer i en quin sentit (petició o resposta). També al wizard, amb resum per
  Telegram, i `compare` accepta els seus informes.
- `slave --addr N`: fa de mòdul N del bus. Torna sol al baud de partida si es
  queda sense sentir trames.
- **Validació de mediaconverters** (metodologia a
  `docs/METODOLOGIA_MEDIACONVERTERS.md`: cobre → fibra → comparar):
  - **Control d'eco local** (`local_echo_check`), just després del `sanity`:
    envia trames ACK que el slave ignora i exigeix que no torni res. Tapa un
    forat real: si el camí retorna el que el master transmet, el master es
    veia a si mateix i tota la bateria podia donar PASS en fals.
  - **`compare`**: compara dues corrides (bateria o `margin`) test a test;
    marca regressions (passa a la referència i falla al DUT), calcula el
    retard afegit (mediana de Δp50) i el marge de baud consumit; avisa si les
    corrides no són comparables. Surt amb 1 si hi ha regressions.
  - **`margin` desa JSON** (`--label`, `--outdir`) per poder comparar-lo.
  - **Mode `cobre-fibra`**: campanya d'una tirada. Bateria (i `margin`) en
    coure, demana el canvi als mediaconverters, la mateixa bateria amb la
    mateixa seed en fibra, i comparació automàtica desada en `.md` (codi 1 si
    hi ha regressions; resum per Telegram si està configurat). S'atura si el
    control d'eco local falla en coure. També al wizard.
  - `execute_battery()`: la bateria sense `sys.exit`, per poder-la encadenar.
- **Subcomanda `margin`**: troba EXACTAMENT fins on aguanta el link el desajust
  de baud. Escombra l'offset en passos fins (per defecte 0,25 %) fins que el FER
  supera el llindar i afina el punt de trencament per bisecció, en les dues
  direccions (+ i −), centrat al baud que li passes. Dona el marge exacte i el
  rang de baud real del master (p.ex. "de −2,00% a +2,00%, 301056–313344 bps").
  Complementa el test `baud_offset` (que només prova ±1/2/3%). Distingeix el
  sostre de l'adaptador del límit real del link. `TestEngine.find_baud_margin`.
  L'assistent (`wizard`) ofereix el mode `margin` amb les seves preguntes
  pròpies (baud central, pas, màxim, FER, durada) i pot arrencar el slave.
- **Perfil `endurance` (~24 h) i `--stress-first`** per a burn-in intensiu.
  L'`endurance` dedica el gruix del temps als tests de càrrega sostinguda
  (BER i `failsafe_paused` ~7,5 h cadascun). `--stress-first` reordena la
  bateria perquè comenci pels tests de càrrega (full-duplex, saturació, BER)
  just després del `sanity` (que sempre va primer per validar el banc).
  L'assistent l'ofereix i el proposa per defecte en endurance o full-duplex.
- **Notificacions per Telegram** (`--notify {auto,telegram,off}`, per defecte
  auto): alerta a cada FAIL i resum en acabar (o si s'interromp), enviat al
  mòbil. Pensat per a soak sense vigilància. Només stdlib (`urllib`), i
  resilient: si no hi ha xarxa, no envia i **mai atura ni bloqueja la
  bateria**. Config per `RS485_TELEGRAM_TOKEN` / `RS485_TELEGRAM_CHAT_ID` (el
  token no va mai per flag). Nou subcomandament `notify-test` que valida la
  config i, si falta el chat_id, el descobreix via getUpdates. Capa
  `MultiMonitor` que reparteix a la UI i a Telegram alhora; l'assistent ho
  pregunta.
- **Selecció d'interfície** (`--interface {rs485-half,rs485-full,rs422,rs232}`,
  per defecte `rs485-half`; és també la **primera pregunta de l'assistent**).
  Determina el pla de tests (via el duplex) i, sobretot, la **guia
  d'interpretació de l'informe**: en RS-232 (single-ended) no es parla de bias
  de failsafe ni de diferencial A-B perquè no existeixen, i en RS-422 s'avisa
  que l'emissor va sempre habilitat. La interfície consta a l'informe per a
  traçabilitat. `--wires` es manté com a àlies (2 → rs485-half, 4 →
  rs485-full) i els presets desats amb `wires` es migren sols.
- **Mode full-duplex**. Amb una interfície full-duplex (485 de 4 fils, RS-422
  o RS-232) cada sentit té el seu camí, així que la bateria s'hi adapta:
  - treu `collision_blind` i `post_collision` (no hi ha bus compartit on
    col·lisionar en punt a punt);
  - afegeix `fullduplex_load` (64 B) i `fullduplex_sat250` (250 B), que
    carreguen **les dues direccions alhora** mitjançant una finestra de
    trames en vol (el master no espera cada eco) — impossible en 2 fils, on
    seria una col·lisió. Detecta convertidors que ofeguen un sentit quan
    l'altre va carregat (fibra multiplexada, buffers compartits);
  - manté el failsafe (`idle_monitor`, `failsafe_paused`), que aplica a cada
    parell.
  Sense canvis al protocol ni al slave: només canvia que el master no
  serialitza els intercanvis. El cablejat consta a l'informe i la CLI rebutja
  demanar tests d'un cablejat que no toca.

### Changed
- **El CRC es calcula en C** (`binascii.crc_hqx`; el valor és idèntic). En
  Python pur costava uns 200 µs per trama de 250 B i a bauds alts limitava el
  PC, no el link. **Les latències absolutes baixen**: no compareu latències
  d'informes 0.3.0 amb 0.4.0. `compare` ho avisa.

### Fixed
- **Corrides molt llargues (`duo`, `endurance`)**: el slave escrivia un log
  cada 2000 ecos a un pipe que ningú llegia. En omplir-se (64 KB) el slave es
  bloquejava i la bateria donava timeouts que no eren del link. Ara el
  subprocés corre amb `--quiet`.
- **Informes sempre en UTF-8**: `write_reports` no fixava la codificació, així
  que els fitxers sortien en la codificació per defecte de cada plataforma
  (cp1252 a Windows, UTF-8 a Linux) i no eren portables entre el PC del banc i
  l'escriptori.
- **Fals timeout amb trames grans a baud baix**: el timeout per intercanvi
  era fix (0,5 s) i una trama de 250 B a 9600 bps triga ~0,54 s d'anada i
  tornada, cosa que donava FER 100% fals a `failsafe_paused@9600`. Ara el
  timeout **escala amb el baud i la mida de trama** (`min_exchange_timeout`),
  de manera que mai és més curt que el temps físic de la trama. No afecta els
  casos ràpids (a 307200 es manté el 0,5 s).

### Added
- **Test nou `baud_offset` (marge de tolerància de baud)**: el master es
  desplaça ±1/2/3% respecte del slave i es mesura el FER a cada desajust.
  ±1% ha de passar (`--baud-margin`, per defecte 1.0); ±2/3% són
  caracterització (INFO) del marge restant. Motivat per la regla del sector
  de ~2% de desajust acumulat tolerable en UART async: cada re-clock (com la
  conversió a fibra del NDR6) consumeix part d'aquest pressupost i cap dels
  12 tests existents ho podia detectar. La bateria passa de 12 a 13 tests
  (18 corrides al baud base).
- **Assistent interactiu** (`rs485-labtest wizard`): pregunta mode, ports
  (amb detecció automàtica via `serial.tools.list_ports`), bauds, quins
  tests, etiqueta i criteris, ensenya un resum i llança. Lògica de
  construcció i parseig separades i testejades.
- **Descripció de cada test en directe** (què fa i per què), tant a la TUI
  com en mode pla, a partir d'un catàleg únic (`catalog.py`).
- **Selecció de tests** amb `--tests` a `battery`/`duo` (per defecte, tots);
  validació de noms amb missatge clar.
- **TUI més polida**: capçalera amb barra de progrés i %, panell del test en
  curs amb descripció, spinner, icones per test i veredicte, i llegenda.
- **Suport explícit a baud rates alts i no estàndard** (p.ex. 307200): ja
  s'acceptaven, però ara si l'adaptador no pot amb un baud es llença
  `BaudNotSupported` amb el valor i pistes, en lloc d'un traceback; dins d'un
  barrido, aquell baud es marca FAIL i la resta continua. Documentats els
  sostres per xip i la tolerància de desajust a `docs/SETUP.md`.
- **Feedback en directe (TUI)** amb `rich`: vista que s'actualitza in-place
  amb barra de progres global, panell del test en curs (tx/ok, FER, p50/p99,
  progres i sparkline de latencies) i taula de tests completats amb veredicte
  de color. Nou flag `--live {auto,rich,plain}` a `battery` i `duo`.
- Capa de `Monitor` (`NullMonitor` / `PlainMonitor` / `RichMonitor`) que
  desacobla la logica de la bateria de la seva presentacio; la sortida
  `plain` es identica a la de sempre (pipes, CI, logs).
- Callback de progres opcional al `TestEngine`, invocat *despres* de cada RTT
  (no en contamina la latencia) i escanyat en el temps.

## [0.3.0] - 2026-07-13

### Added
- Empaquetat com a paquet Python instal.lable (`pip install -e .`) amb entry
  point de consola `rs485-labtest`.
- Abstraccio de transport (`rs485_labtest.transport.Transport`) perque el
  motor no depengui de `serial.Serial`: permet tests sense hardware i DUTs
  simulats injectables.
- Suite de tests: unitat (protocol, veredictes, informes) + DUTs simulats
  (`PerfectDUT`, `NoisyIdleDUT`, `SlowTurnaroundDUT`, `BitFlipDUT`,
  `LatchUpDUT`) + bateria completa d'integracio sobre ptys (Linux).
- CI a GitHub Actions: ruff + mypy + pytest sobre Python 3.9 / 3.11 / 3.13.
- Flags globals `--verbose` / `--quiet` i `--version`.
- Documentacio: `docs/SETUP.md`, `docs/TESTPLAN.md`, `docs/NDR6_MATRIX.md`.

### Changed
- Refactor del script monolitic v2.0 en moduls (`protocol`, `patterns`,
  `transport`, `engine`, `battery`, `slave`, `report`, `cli`). **Cap canvi**
  de format de trama, criteris PASS/FAIL per defecte ni format d'informes:
  els informes antics segueixen sent comparables amb els nous.
- El mode `duo` arrenca el slave amb `python -m rs485_labtest` en lloc de
  referenciar el fitxer de l'script.

### Notes
- L'script original es conserva a `legacy/rs485_labtest_v2.py` fins que la
  paritat quedi demostrada amb els tests d'integracio en CI; despres
  s'eliminara.
