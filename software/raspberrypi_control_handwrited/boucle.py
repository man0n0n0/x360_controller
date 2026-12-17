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
