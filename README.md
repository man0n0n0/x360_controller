# x360_controller

Manette Xbox 360 « jouée » par des servomoteurs : sticks, croix, boutons
colorés et gâchettes sont actionnés mécaniquement
depuis un ESP32-C3, qui reçoit ses ordres d'un ordinateur hôte. Le but est
de rejouer une séquence de mouvements enregistrée, en synchronisation avec
une vidéo, pour une installation qui tourne sans opérateur.

## Contenu du dépôt

| Dossier / fichier | Contenu |
|---|---|
| `hardware/` | sources FreeCAD (`.FCStd`) et STL prêts à imprimer : coques, plaques, supports servo, mécanisme joystick PTFE, outil de perçage |
| `software/esp/` | firmware MicroPython de l'ESP32-C3 (`main_offline.py`, `main_wifi.py`, `boot.py`, `lib/servo.py`, `tools/servo_helper.py`) |
| `software/raspberrypi_control_ui/` | **manière 1, avec interface** : `record.py` (interface Tk : pilotage, enregistrement, édition face à une vidéo), `show.py` (lecture plein écran synchronisée pour l'installation), exemple `gameplay1.webm` + `gameplay1.json`, séquence de test `button_test.json` |
| `software/raspberrypi_control_ongame/` | **manière 3, en jouant** : `record_game.py` enregistre l'écran (vidéo) et une vraie manette USB (`.json`) pendant une partie ; la paire se rejoue dans `record.py` / `show.py` — voir son `README.md` |
| `software/raspberrypi_control_handwrited/` | **manière 2, à la main** : `boucle.py`, séquence écrite directement dans le code et jouée en boucle |
| `img/` | photos de montage et schéma de câblage (`img/GPIO_servo`) |
| `FORMAT_JSON.md` | format des séquences |
| `notice.pdf` | notice d'assemblage illustrée |

## Architecture

```
hôte Linux  ──USB CDC (JSON par ligne)──▶  ESP32-C3  ──PWM/RMT──▶  servos
record.py / show.py / boucle.py            main_offline.py
```

Deux firmwares au choix, couche de contrôle identique :

- **`main_offline.py`** (recommandé) — pilotage par USB série natif. Une
  ligne = un objet JSON. Pas de radio, latence limitée par le rafraîchissement
  servo à 50 Hz.
- **`main_wifi.py`** — point d'accès Wi-Fi + WebSocket et interface web
  embarquée. Pratique sans ordinateur, plus lent.

`boot.py` importe `main` : renommer ou adapter l'import selon le firmware
retenu. Appuyer sur **BOOT** au démarrage annule le lancement automatique et
donne accès au REPL (Thonny).

## Câblage (ESP32-C3 SuperMini)

| GPIO | Fonction |
|---|---|
| 0 / 1 | stick gauche X / Y |
| 2 / 3 | stick droit X / Y |
| 20 | croix directionnelle (4 directions) |
| 21 | boutons colorés (A/B/X/Y) |
| 4 / 10 | gâchettes LT / RT — pilotées par **RMT**, les 6 canaux LEDC étant déjà pris |
| 5 / 6 / 7 | libres (anciennement L298N des vibreurs, *legacy*) |
| 8 | LED intégrée |
| 9 | bouton BOOT — bascule le mode calibration |

Les moteurs de vibration (L298N, canaux `motorA` / `motorB`) sont **legacy** :
le firmware actuel accepte encore ces clés mais les ignore.

## Mise en route

```bash
# hôte
pip install pyserial              # + ffmpeg pour la vidéo, pygame pour show.py
python3 software/raspberrypi_control_ui/record.py /dev/ttyACM0
```

- **Interface** — `record.py` dessine la manette avec la disposition
  réelle des touches d'une manette Xbox 360. Seuls la croix,
  les boutons A/B/X/Y, les deux sticks et les gâchettes LT/RT pilotent quelque
  chose. Sticks et gâchettes se tirent à la souris et reviennent à zéro au
  relâchement. LB/RB, Back, Guide et Start sont dessinés mais inactifs.
- **Mode calibration** — appui sur BOOT, LED bleue allumée : tous les servos
  se placent en position de montage. C'est dans cet état qu'on installe les
  pièces mécaniques (voir la notice).
- **Failsafe** — sans message pendant 1,5 s, l'ESP32 remet toutes les sorties
  à zéro. L'hôte envoie `{"hb": 1}` quelques fois par seconde pendant les
  silences.

## Séquences : deux manières de les produire et de les jouer

Une séquence, c'est une liste de `[temps, changements]` (voir
[Format JSON](#format-json)). Il y a deux manières de la fabriquer et de
l'envoyer à la manette, au choix :

| | **1. Avec l'interface** | **2. À la main** |
|---|---|---|
| Dossier | `software/raspberrypi_control_ui/` | `software/raspberrypi_control_handwrited/` |
| Produire | on **joue** la manette à la souris dans `record.py` (`● rec`, puis overdub), éventuellement face à une vidéo ; `save` écrit le `.json` | on **écrit** les entrées soi-même : dans un `.json`, ou directement dans la liste `sequence` de `boucle.py` |
| Jouer | `play` dans `record.py` (en boucle), ou `show.py` pour l'installation (vidéo + séquence en plein écran, en boucle jusqu'à Ctrl+C) | `python3 boucle.py` : envoie la liste en boucle, Ctrl+C pour arrêter |
| Dépendances | `pyserial`, `ffmpeg`, `pygame` (pour `show.py`) | `pyserial` uniquement |
| Pour qui | réglage au geste, synchro avec une vidéo | écrire son propre programme, générer des mouvements par calcul |

Les deux manières parlent exactement le même format : un `.json` enregistré
avec `record.py` peut être retouché à la main, et une séquence écrite à la
main peut être collée dans un `.json` pour `record.py` / `show.py`.

### Manière 1 : avec l'interface (`raspberrypi_control_ui/`)

`record.py` enregistre, rejoue et édite les séquences, seul ou face
à une vidéo ; `show.py` diffuse ensuite vidéo +
séquence en plein écran, pour l'installation.

```bash
cd software/raspberrypi_control_ui
python3 record.py /dev/ttyACM0                         # produire
python3 show.py gameplay1.webm gameplay1.json          # jouer en boucle (installation), Ctrl+C pour arrêter
```

**Transport de `record.py`.**

| Bouton | Effet |
|---|---|
| `▶ play` / `❚❚ pause` | lecture **toujours en boucle** ; pause garde la position, play reprend au même endroit (la manette est remise dans l'état de la séquence à ce moment-là) |
| décompte 3‑2‑1 | avant chaque lecture depuis le début, pour avoir le temps de se placer |
| `● rec` | crée une séquence à partir de rien ; grisé dès qu'une séquence est chargée |
| `load` → `save` | `load` (séquence `.json` **ou vidéo**) tant qu'aucune séquence n'est en mémoire ; devient `save` dès qu'une séquence est chargée ou enregistrée. `save` réécrit le fichier chargé (demande un nom pour une séquence neuve) |
| `✕` | ferme la séquence et fait revenir `load` (demande confirmation s'il reste des changements non sauvegardés) |
| `STOP` | tout au neutre, arrête la lecture et revient au début |

**Overdub automatique.** Pendant la lecture, tout ce qu'on joue en direct
s'ajoute à la séquence, à l'endroit du tour où on l'a joué, et revient dès
le tour suivant : on densifie le mouvement couche par couche, puis `save`.
Un `*` après le nom du fichier signale des changements non sauvegardés.
Rien n'est effacé : les nouvelles entrées s'insèrent entre les anciennes ;
sur un même canal, la dernière valeur envoyée l'emporte. La longueur de la
boucle est fixée à l'arrêt du premier enregistrement (pas au dernier geste)
et ne change pas pendant l'overdub.

**Vidéo.** `load` accepte aussi une vidéo (`.mp4`, `.webm`, `.mkv`, `.mov`,
`.avi`, `.m4v`). Sa séquence est le fichier `.json` du même nom posé à
côté : ouvert s'il existe, créé tout de suite sinon. La boucle dure alors
exactement le temps de la vidéo. Au `play`, la vidéo s'affiche à droite de
la manette et défile (avec le son) en même temps que la séquence ; un
compteur indique le temps. On place les commandes en les jouant face à
l'image, grâce à l'overdub, et on retrouve en pause l'image exacte de
l'instant. Le `.json` retient le nom de sa vidéo : le rouvrir seul
recharge aussi la vidéo. Nécessite ffmpeg (`ffmpeg`, `ffprobe`, `ffplay` ;
sans `ffplay`, la vidéo reste muette).

### Format JSON

Un fichier de séquence est du JSON ordinaire, versionné et modifiable à la
main :

```json
{
  "version": 1,
  "channels": ["joyL", "joyR", "trigL", "trigR",
               "button", "arrow"],
  "duration": 29.2813,
  "frames": [
    [2.0284, {"arrow": "up"}],
    [2.4451, {"arrow": null}],
    [3.1761, {"arrow": "right", "trigL": 0.5}]
  ]
}
```

Chaque entrée de `frames` est une paire `[temps, changements]` : le temps en
secondes depuis le début, et **uniquement les canaux qui changent** à cet
instant. On enregistre des différences, pas l'état complet — un canal absent
garde sa valeur précédente. Les entrées doivent être triées par temps
croissant.

| Canal | Valeur | Signification |
|---|---|---|
| `joyL`, `joyR` | `[x, y]`, de `-1.0` à `1.0` | sticks gauche et droit (`x` négatif vers la gauche, `y` négatif vers le haut) |
| `trigL`, `trigR` | `0.0` à `1.0` | gâchettes LT et RT (`0.0` = relâchée) |
| `button` | `"A"`, `"B"`, `"X"`, `"Y"` ou `null` | bouton maintenu ; `null` = relâché |
| `arrow` | `"left"`, `"up"`, `"down"`, `"right"` ou `null` | croix directionnelle |

`button` et `arrow` ne sont pas des impulsions : ils restent actifs jusqu'à ce
qu'on les remette à `null`. Un appui s'écrit donc toujours en deux entrées, et
il est prudent de terminer une séquence en remettant tous les canaux au
neutre.

### Envoi par USB

L'ESP32 attend **un objet JSON par ligne**, terminé par `\n`, avec exactement
les clés des `frames` : rejouer une séquence revient à réémettre chaque entrée
au bon moment. Quelques commandes s'y ajoutent :

| Envoyé | Effet |
|---|---|
| `{"stop": 1}` | remet immédiatement toutes les sorties à zéro |
| `{"ping": 1}` | l'ESP32 répond `{"ev": "pong"}` |
| `{"get": 1}` | l'ESP32 renvoie son état complet |
| `{"hb": 1}` | battement de cœur, sans autre effet |

Détail complet, exemple de lecteur en Python et messages émis par la carte
dans [`FORMAT_JSON.md`](FORMAT_JSON.md).

### Manière 2 : à la main (`raspberrypi_control_handwrited/`)

`boucle.py` est un exemple volontairement réduit au minimum (pas de
classe, pas d'interface) : la séquence est **écrite directement dans le
code**, dans la liste `sequence`, puis jouée en boucle sur la manette au
bon tempo. Ctrl+C arrête et remet tout au neutre. Seule dépendance :
`pip install pyserial`.

```bash
cd software/raspberrypi_control_handwrited
python3 boucle.py
```

```python
# Écrit une séquence à la main et la joue en boucle. Ctrl+C pour arrêter.
import serial, json, time

ser = serial.Serial("/dev/ttyACM0", 115200)

def envoyer(objet):
    ser.write((json.dumps(objet) + "\n").encode())

# [temps en secondes depuis le début de la boucle, ce qui change à cet instant]
# Canaux : joyL / joyR [x, y] de -1 à 1 (y négatif = haut), trigL / trigR de 0 à 1,
#          button "A" "B" "X" "Y" ou None, arrow "left" "up" "down" "right" ou None.
sequence = [
    [0.0, {"joyL": [0, -1]}],       # stick gauche vers le haut
    [1.0, {"joyL": [0, 0]}],        # stick gauche au centre
    [1.5, {"button": "A"}],         # appuie sur A...
    [1.8, {"button": None}],        # ...et relâche (sinon A reste appuyé)
    [2.5, {"trigR": 1.0}],          # gâchette droite à fond
    [3.5, {"trigR": 0.0}],          # gâchette droite relâchée
    [4.0, {}],                      # fin de la boucle : rien ne change, on recommence
]

try:
    while True:
        t0 = time.time()
        for t, changement in sequence:
            while time.time() - t0 < t:          # on attend l'heure de l'entrée...
                time.sleep(max(0, min(0.5, t - (time.time() - t0))))
                envoyer({"hb": 1})               # ...en signalant qu'on est là (sinon arrêt au bout de 1,5 s)
            envoyer(changement)
            print(f"{t:5.2f} s  {json.dumps(changement)}")
except KeyboardInterrupt:
    pass
finally:
    envoyer({"stop": 1})                         # remet tout au neutre
    ser.close()
```

Pour jouer un `.json` (écrit à la main ou enregistré avec `record.py`) au
lieu de la liste, remplacer la liste `sequence = [...]` par :

```python
sequence = json.load(open("gameplay1.json"))["frames"]
```

Le principe tient en trois lignes :

```python
import serial
ser = serial.Serial("/dev/ttyACM0", 115200)   # COM3 etc. sous Windows
ser.write(b'{"button": "A"}\n')               # un objet JSON par ligne, terminé par \n
```

À retenir :

- **Un objet JSON par ligne**, terminé par `\n`. Plusieurs clés peuvent
  partir ensemble : `{"joyL": [1, 0], "trigR": 1.0}`.
- `button` et `arrow` restent enfoncés jusqu'à l'envoi de `null`.
- **Silence de 1,5 s = tout revient au neutre.** Pour tenir une position,
  envoyer `{"hb": 1}` (ou n'importe quelle commande) au moins deux fois par
  seconde. Corollaire : un script qui se termine relâche tout 1,5 s plus
  tard, même sans `{"stop": 1}`.
- Pour des valeurs calculées : `ser.write((json.dumps(msg) + "\n").encode())`.
- Inutile d'envoyer plus vite que 50 Hz, les servos ne suivent pas au-delà.

### Manière 3 : en jouant (`raspberrypi_control_ongame/`)

On joue une vraie partie avec une manette USB branchée sur le Pi :
`record_game.py` filme l'écran (bureau X11/Wayland ou carte d'acquisition
HDMI ; sous Windows, double-cliquer sur `Enregistrer_une_partie.bat`) et enregistre les gestes dans un `.json` du même nom, calé sur la
première image de la vidéo. On ouvre ensuite la vidéo dans `record.py`
pour la rejouer sur la manette robot. Dépendances : `pygame`, `ffmpeg`.
Détails dans [`software/raspberrypi_control_ongame/README.md`](software/raspberrypi_control_ongame/README.md).

```bash
cd software/raspberrypi_control_ongame
python3 record_game.py partie1        # partie1.mp4 + partie1.json, Ctrl+C pour arrêter
```

## Assemblage

Voir `notice.pdf` : inserts à chaud et aimants, pose des servos, câblage
GPIO, montage des guignols, tube PTFE des joysticks, gâchettes récupérées sur
la manette d'origine, puis réglage des hauteurs pour éviter les frottements.
