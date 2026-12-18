# Manière 3 : enregistrer une vraie partie (`raspberrypi_control_ongame/`)

On joue normalement, avec une vraie manette USB branchée sur le Raspberry
Pi. `record_game.py` enregistre **l'écran** en vidéo (`.mp4`) et **tous les
gestes de la manette** dans un `.json` du même nom, au format de
[`FORMAT_JSON.md`](../../FORMAT_JSON.md). Le `.json` contient le nom de sa
vidéo : on rejoue la paire telle quelle dans `record.py` (ou `show.py`).

```bash
pip install pygame-ce       # (ou pygame) + ffmpeg : sudo apt install ffmpeg
cd software/raspberrypi_control_ongame

python3 record_game.py --list                # manettes et sources vidéo trouvées
python3 record_game.py --test                # affiche ce que la manette envoie
python3 record_game.py partie1               # départ après 20 s, Ctrl+C pour arrêter
python3 record_game.py partie1 --countdown 0  # départ immédiat
python3 record_game.py partie1 --stop-button back   # arrêter avec le bouton Back

# rejouer sur la manette robot, synchronisé avec la vidéo
python3 ../raspberrypi_control_ui/record.py /dev/ttyACM0    # puis load partie1.mp4
python3 ../raspberrypi_control_ui/show.py partie1.mp4 partie1.json
```

## Sous Windows : double-clic

1. Brancher la manette USB.
2. Double-cliquer sur **`Enregistrer_une_partie.bat`**.
   - La première fois, il installe tout seul ce qu'il faut (Python si
     besoin via `winget`, puis pygame-ce et ffmpeg dans un dossier `.venv`
     à côté) : environ une minute, une connexion internet est nécessaire.
     Si Python vient d'être installé, il demande de double-cliquer une
     deuxième fois.
   - Les fois suivantes, la fenêtre s'ouvre directement.
3. Dans la fenêtre : choisir l'image (écran ou carte d'acquisition) et
   le son, puis **● Enregistrer**. Un compte à rebours de **20 secondes**
   (réglable, case *Départ*) laisse le temps de lancer le jeu : trois bips
   courts à 3‑2‑1, un bip long au départ de l'enregistrement. Back ou
   **■ Arrêter** pendant le compte à rebours annule sans rien enregistrer.
4. **■ Arrêter**, ou le bouton **Back** de la manette. La vidéo et le
   `.json` sont dans le dossier `enregistrements/` (bouton *Ouvrir le
   dossier*).

Si une installation a échoué, il suffit de relancer le `.bat` : il
détecte un `.venv` incomplet et le refait. On utilise `pygame-ce` (la
version communautaire de pygame, compatible) parce que `pygame` n'a pas
de paquet tout prêt pour Python 3.14 et plus : pip essaie alors de le
compiler et échoue (`No module named 'setuptools._distutils.msvccompiler'`).

La manette de jeu n'a **pas** de port COM : dans le Gestionnaire de
périphériques, une manette Xbox 360 apparaît avec le pilote `xusb22.sys`,
c'est normal. Elle est lue directement par XInput (l'interface Windows
des manettes Xbox), sans réglage. Seul l'ESP32 de la manette robot a un
port COM, pour `record.py` / `show.py`.

**▶ Prévisualiser** ouvre le dernier enregistrement (ou en fait choisir
un) dans une fenêtre, en boucle, avec la manette enregistrée dessinée
par-dessus l'image (sticks, gâchettes, croix, A/B/X/Y) : on vérifie que
les gestes tombent au bon moment. Pas besoin de la manette robot.

**La manette robot bouge en même temps** si on choisit son port dans la
liste **Robot** (port série de l'ESP32 par USB, `COM3`, `COM5`… ; il est
sélectionné tout seul quand la fenêtre le reconnaît, bouton ↻ pour
relister après l'avoir branché). Le bas de l'aperçu indique
« manette robot : COM5 » en vert, ou en rouge si le port ne répond pas
(l'aperçu continue sans elle). La manette est remise au neutre à chaque
tour de boucle et quand on ferme. En ligne de commande :
`py show.py partie.mp4 --preview --port COM5`.

Touches de l'aperçu :

| Touche | Effet |
|---|---|
| `F` | plein écran / fenêtre (la vidéo continue au même instant) |
| `D` | cache / montre la manette dessinée à l'écran |
| `Échap` | quitte le plein écran ; en fenêtre, ferme |
| `Q` | ferme |

La case *Aperçu en plein écran* de la fenêtre ouvre directement en plein
écran. En ligne de commande : `py show.py --preview` (ajouter
`--fullscreen` pour démarrer en plein écran).

**Tester la manette** affiche ce que la manette envoie, sans rien
enregistrer. La même fenêtre marche sous Linux :
`python3 record_game_gui.pyw`.

Pour rejouer sur la manette robot depuis Windows, `record.py` / `show.py`
demandent en plus `pip install pyserial` et ffmpeg complet (`winget install
ffmpeg`, pour `ffprobe` et `ffplay`) ; le port est `COM3`, `COM4`… (voir le
Gestionnaire de périphériques).

Sur un écran avec mise à l'échelle (125 %, 150 %), la capture d'écran
Windows peut ne filmer qu'une partie de l'écran : passer la mise à
l'échelle à 100 % pendant l'enregistrement.

En ligne de commande, le script s'utilise comme sous Linux
(`py record_game.py --list`, `--source "dshow:USB Video"`,
`--audio "dshow:Line In (USB Audio)"`).

## Sources vidéo

| `--source` | Ce qui est filmé |
|---|---|
| `x11` (défaut sous X11) | le bureau du Pi, via `ffmpeg -f x11grab` (le jeu tourne sur le Pi) |
| `wayland` (défaut sous Wayland) | le bureau du Pi via `wf-recorder` (`sudo apt install wf-recorder`) |
| `/dev/video0` | une carte d'acquisition HDMI (jeu sur console) ; ajouter `--input-format mjpeg` si l'image est saccadée |
| `desktop` (défaut sous Windows) | l'écran Windows, via `ffmpeg -f gdigrab` |
| `dshow:<nom>` | une carte d'acquisition sous Windows (nom donné par `--list`) |
| `none` | pas de vidéo, seulement le `.json` |

Qualité : par défaut la vidéo garde la pleine résolution de l'écran, en
H.264 `--crf 18` (visuellement sans perte ; plus bas = meilleur et plus
lourd) avec le preset `--preset superfast`. Si le Pi n'arrive pas à suivre
(vidéo saccadée), passer à `--preset ultrafast`, réduire avec
`--width 1280`, ou utiliser `--encoder h264_v4l2m2m` (Pi 4).

Options utiles : `--size 1920x1080` (taille de capture), `--fps 30` (ou 60),
`--audio pulse:default` ou `--audio alsa:hw:1,0` (son), `--duration 60`,
`--encoder h264_v4l2m2m` (encodeur matériel du Pi 4).

## Ce qui est enregistré

La manette est lue par la couche *GameController* de SDL (pygame) : A/B/X/Y
et les axes sont les mêmes quelle que soit la manette (Xbox 360, Xbox One,
8BitDo…). Seul ce que le robot sait jouer est gardé :

| Manette | Canal |
|---|---|
| sticks gauche / droit | `joyL`, `joyR` (zone morte réglable, `--deadzone 0.12`) |
| gâchettes LT / RT | `trigL`, `trigR` |
| A, B, X, Y | `button` — un seul servo : le dernier bouton appuyé l'emporte |
| croix | `arrow` — idem, une diagonale devient la dernière direction appuyée |
| LB/RB, clics de sticks, Back/Start/Guide | ignorés (pas de servo) |

Comme dans `record.py`, sticks et gâchettes sont échantillonnés toutes les
30 ms (seulement s'ils changent) et les boutons sont notés à l'instant
exact.

## Synchronisation

Le temps `0` du `.json` est la **première image de la vidéo** : ffmpeg
donne l'horodatage de sa première image, et les gestes sont recalés
dessus. Ce que la manette faisait déjà à ce moment devient la première
entrée à `0`, et une dernière entrée à la fin de la vidéo remet tout au
neutre, pour que la boucle reparte manette au repos.

Avec `wf-recorder` (Wayland), cet horodatage n'existe pas : le décalage
restant (de l'ordre de 0,1 à 0,3 s) se corrige avec `--offset 0.2`
(positif = gestes plus tard).

## Permissions (Linux)

Si `--list` ne trouve aucune manette, ajouter l'utilisateur au groupe
`input` (`sudo usermod -aG input $USER`, puis se reconnecter).
