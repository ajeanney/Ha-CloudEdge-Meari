# EyesEdge — cahier de tests de fonctionnement (caméra réelle)

Le relais a été construit avec la caméra éteinte, puis essayé sur la vraie
LC323 le 27 novembre 2026. Les résultats de cette première passe sont en fin
de document ; ce cahier sert à rejouer les essais et à faire ceux qui restent.

## Déjà vérifié sans caméra

| Point | Résultat |
|---|---|
| Connexion au compte du fabricant | réussie |
| Caméra reconnue | série `128565198`, micrologiciel `6.1.4` |
| Capacités lues | orientation, sirène, lumière, qualités AUTO / SD / QHD, trois types de détection |
| Réglages lus | détection activée, « tout mouvement », sirène automatique coupée |
| Caméra éteinte | état « Déconnectée », commandes refusées avec `camera_offline` |
| 156 tests automatiques (fonctionnel, sécurité, intrusion) | tous réussis |

## Préparation

1. Brancher la caméra, attendre le voyant fixe.
2. Fermer l'application CloudEdge sur le téléphone (une seule session à la fois).
3. Dans un premier terminal, à la racine du projet :

```bash
../.venv/bin/python -m relay serve
```

4. Dans un second terminal, lancer le déroulé automatique :

```bash
../.venv/bin/python -m relay.fieldtest
```

L'outil s'appaire seul, exécute les étapes dans l'ordre, pose une question
quand il faut un œil ou une oreille (« La lumière est-elle allumée ? »), se
désappaire, puis écrit `relay_data/fieldtest-report.json`.

| Option | Effet |
|---|---|
| *(aucune)* | toutes les étapes sauf les bruyantes et le redémarrage |
| `--siren` | ajoute T06, T07 et T12 (**bruit fort**) |
| `--restart` | ajoute T15 (caméra hors ligne 2 minutes) |
| `--only T05,T08` | rejoue seulement ces étapes |

## Étapes automatisées

« Écrit » = code en place, jamais essayé sur la vraie caméra.
La colonne « Si échec » pointe l'endroit à adapter dans `relay/meari_backend.py`.

| N° | Fonction | Ce qui doit se passer | Si échec |
|---|---|---|---|
| T01 | Caméra connectée | état `connected` | `_refresh_status` : la valeur d'état renvoyée par le fabricant n'est ni `online` ni `dormancy` → compléter `ONLINE_STATES` |
| T02 | Capacités | liste cohérente avec la caméra | `capabilities()` |
| T03 | Direct | playlist HLS, `init.mp4`, flux MPEG-TS, image correcte | image absente : mot de passe vidéo (`CAMERA_PASSWORD`) ; HLS illisible sur iPhone : étiquette HEVC dans `live.py` `_hls_args` |
| T04 | Qualité | AUTO, SD et QHD acceptées | `set_quality()` |
| T05 | Lumière | s'allume puis s'éteint | code `167` dans la bibliothèque (`set_lamp`) |
| T06 | Sirène | sonne puis s'arrête | `CODE_SIREN` (`823`) ; essayer l'envoi en réglage (`_set`) plutôt qu'en action (`_action`) |
| T07 | Avertissement et flash | bref signal + lumière, puis arrêt seul | fonction simulée par le relais : `warning()` |
| T08 | Orientation | gauche, droite, haut, bas | `ptz()` ; la bibliothèque propose un second jeu de codes (`use_ptz2`) |
| T09 | Positions | **retirée** : la LC323 ne répond pas au code `848` ; piste : le service d'orientation ONVIF | `_preset()` |
| T10 | Détection oui / non | réglage relu identique sur la caméra | `CODE_MOTION_ENABLE` (`106`) |
| T11 | Type de détection | personne, animal, tout mouvement relus | `CODE_HUMAN_DET` (`108`) et `CODE_AI_TYPES` (`234`) ; « animal » peut exiger un service payant du fabricant |
| T12 | Sirène automatique | réglage gardé | `CODE_AUTO_ALARM` (`182`) et `CODE_AUTO_ALARM_TYPE` (`183`) |
| T13 | Détection → séquence | événement reçu, MP4 déchiffré, effacé après accusé | aucun événement : écoute des alertes (`_hook_motion`) ; séquence vide : délai `FIRST_BYTE_TIMEOUT_S` dans `recorder.py` ; MP4 illisible sur iPhone : options `-movflags` de `_capture` |
| T14 | Recherche Wi-Fi | au moins un réseau | `CODE_WIFI_SCAN` (`804`) et `parse_wifi_list` (forme de la réponse) |
| T15 | Redémarrage | `disconnected` puis `connected` | `CODE_RESTART` (`800`) |

## Étapes manuelles

Elles changent l'état de la caméra de façon durable : à faire en dernier, une par une.

| N° | Fonction | Marche à suivre | Attendu | Risque |
|---|---|---|---|---|
| M01 | Changement de Wi-Fi | `POST /v1/cameras/{id}/wifi` avec le **même** réseau et son mot de passe, puis `GET …/wifi` toutes les 2 s | `connected` en moins de 90 s | mot de passe faux : la caméra peut rester hors ligne → la relier avec CloudEdge |
| M02 | Remise à zéro usine | `POST …/factory-reset` avec le numéro de série | état `needs_setup` | **la caméra quitte le réseau** : il faut la relier avec CloudEdge. À ne faire que si nécessaire |
| M03 | Notifications | fournir la clé APNs (`RELAY_APNS_*`), enregistrer le jeton depuis l'app, passer devant la caméra | notification « Personne » sans image | aucun |
| M04 | Lecture sur iPhone | ouvrir le direct dans l'app | image en moins de 10 s (HLS) | aucun |
| M05 | Deux appareils | iPhone et iPad appairés, une détection | les deux déchiffrent ; après l'accusé de l'un, l'autre lit depuis iCloud | aucun |
| M06 | Coupure de courant du relais | débrancher pendant un enregistrement, rebrancher | aucun fichier vidéo en clair dans `relay_data/` (la séquence en cours est perdue, c'est voulu) | aucun |

## Deux vérifications réseau (hors API)

Elles répondent à la question « que reçoit encore le fabricant ? ».

| N° | Question | Marche à suivre | Lecture du résultat |
|---|---|---|---|
| R01 | Le flux local s'ouvre-t-il ? | l'option ONVIF est déjà activée ; caméra allumée : `nc -z -G 2 <adresse de la caméra> 8000` | port ouvert → un flux local sans le fabricant est possible, la caméra peut être coupée d'Internet sur le routeur |
| R02 | La vidéo passe-t-elle en direct ? | pendant un direct, sur le relais : `sudo tcpdump -n host <adresse de la caméra> and udp` | paquets entre la caméra et le relais seulement → la vidéo ne sort pas de la maison |

## Résultats du 27 novembre 2026 (vraie caméra)

| N° | Résultat | Observation |
|---|---|---|
| T01 | OK après correction | la bibliothèque demandait l'état sans le jeton de l'appareil : réponse refusée, lue comme « inconnu » |
| T02 | OK | orientation, sirène, lumière, AUTO / SD / QHD, trois types de détection |
| T03 | OK après correction | QHD 2304×1296 H.264, son AAC 16 kHz ; le son exigeait un filtre de conversion pour le MP4 ; segments HLS de 5 s |
| T04 | OK | les trois qualités acceptées |
| T05 | à confirmer à l'œil | commande acceptée, état relu allumé puis éteint ; l'image, en plein jour, ne permet pas de trancher |
| T06 | non fait | bruit : attend votre accord |
| T07 | non fait | bruit : attend votre accord |
| T08 | OK | l'image se déplace nettement dans les quatre directions (mesuré) |
| T09 | ÉCHEC, fonction retirée | la caméra ne répond pas au code des positions ; la capacité `positions` est annoncée `false` |
| T10 | OK | réglage relu sur la caméra dans les deux sens |
| T11 | OK pour le réglage | personne, animal, tout mouvement relus ; le tri réel par la caméra reste à observer |
| T12 | non fait | peut déclencher la sirène : attend votre accord |
| T13 | OK | détection réelle → séquence de 30 s (2,5 Mo) chiffrée, déchiffrée, effacée après accusé |
| T14 | OK après correction | la liste arrive sous la forme `{"ls":[…]}` ; 3 réseaux 2,4 GHz trouvés |
| T15 | OK après correction | la caméra quitte le réseau 2 s après l'ordre et revient en 25 s ; le relais l'annonce lui-même |
| R01 | OK | ONVIF activé : ports 8000 et 8554 ouverts ; flux RTSP QHD et 640×360 ; services d'orientation et d'événements ; le réglage survit au redémarrage |
| R02, M01 à M06 | non faits | |

## Résultats du 27 novembre 2026 — pilotage local (ONVIF et RTSP)

Le relais a trois modes (`RELAY_BACKEND`) : `meari` (tout par le cloud du
fabricant), `hybrid` (local d'abord, cloud pour le reste) et `onvif` (local
seul, aucun contact avec le fabricant). Les deux derniers ont été essayés sur
la caméra.

| Fonction | `hybrid` | `onvif` | Observation |
|---|---|---|---|
| Caméra connectée | OK | OK | présence lue sur le réseau local |
| Direct HLS et MPEG-TS | OK | OK | QHD H.264 + son ; playlist en 1 s avec le flux tenu ouvert (`RELAY_PREROLL_SECONDS=6`), 6 à 15 s sans |
| Qualité QHD / SD | OK | OK | |
| Orientation, 4 directions | OK | OK | mesuré sur l'image |
| Positions mémorisées | OK | OK | enregistrer, rappeler (écart résiduel faible), oublier |
| Détection → séquence | OK | OK (par les mêmes événements) | 30 s, chiffrée, effacée après accusé ; commence 5 s avant le mouvement |
| Réglage de détection | OK | OK | en `onvif` c'est le relais qui cesse d'enregistrer |
| Recherche Wi-Fi | OK (par le cloud) | non proposé | |
| Redémarrage | OK | OK | retour en 30 s environ |
| Connexions du relais | cloud + caméra | **caméra seule** | vérifié : une seule connexion, vers la caméra |

Quatre particularités de la caméra, découvertes en la faisant tomber :

| Particularité | Conséquence dans le relais |
|---|---|
| Demander plus de 10 événements à la fois la fait redémarrer | limite fixée à 10 (`PULL_LIMIT`), à ne pas augmenter |
| Elle ne traite qu'une requête ONVIF à la fois | appels envoyés un par un ; attentes d'événements d'une seconde, avec une pause |
| Une image complète toutes les 5 s seulement ; la demande d'image clé et le réglage de cet intervalle sont sans effet | flux tenu ouvert avec quelques secondes en mémoire |
| Elle ne répond pas au code des positions par le cloud | positions faites par ONVIF |

Reste à faire : couper l'accès Internet de la caméra sur le routeur et rejouer
la colonne `onvif` ; puis sirène, avertissement et lumière (par le cloud, donc
en `hybrid`).

La durée de séquence de 2 minutes (`clip_length_seconds: 120`), ajoutée après
ces essais, n'est vérifiée que sur la caméra simulée : à rejouer comme T13.

## Consigner les résultats suivants

Reporter ici, ou joindre `fieldtest-report.json`.

| N° | Résultat (OK / ÉCHEC) | Observation |
|---|---|---|
| T01 | | |
| T02 | | |
| T03 | | |
| T04 | | |
| T05 | | |
| T06 | | |
| T07 | | |
| T08 | | |
| T09 | | |
| T10 | | |
| T11 | | |
| T12 | | |
| T13 | | |
| T14 | | |
| T15 | | |
| M01 | | |
| M02 | | |
| M03 | | |
| M04 | | |
| M05 | | |
| M06 | | |
| R01 | | |
| R02 | | |
