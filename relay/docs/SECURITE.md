# EyesEdge — dossier de sécurité du relais

État au 27 novembre 2026. Tout ce qui est écrit « vérifié » correspond à un
test automatique de `tests_relay/` (186 tests, tous réussis).

## 1. Contre qui le relais est protégé

| Attaquant | Ce qu'il peut tenter | Protection |
|---|---|---|
| Quelqu'un sur le même réseau ou le même VPN, sans identifiant | appeler l'API, deviner un code, saturer le serveur | tout est fermé sans jeton ; code d'appairage de 100 bits ; limites de débit et de connexions |
| Un site web ouvert dans un navigateur de la maison | faire appeler le relais par le navigateur | toute requête portant `Origin` est refusée ; nom d'hôte contrôlé |
| Un appareil appairé volé | regarder, commander, évincer le propriétaire | clés liées à la Secure Enclave ; retrait immédiat ; un appareil récent ne peut pas retirer un plus ancien |
| Un voleur qui emporte le relais ou son disque | lire les vidéos, se faire passer pour un appareil | séquences chiffrées pour les seuls iPhone/iPad ; aucun jeton sur disque |
| Un autre utilisateur ou programme de la machine | lire les secrets, écouter le flux | fichiers en accès privé ; aucun port local de flux ; aucun secret en argument de commande |
| Le cloud du fabricant, ou quelqu'un qui l'imite | envoyer des alertes ou des flux piégés | analyseurs éprouvés par bombardement ; aucune image téléchargée chez le fabricant ; liste fermée de commandes |

## 2. Les protections, couche par couche

| Couche | Règle | Vérifié |
|---|---|---|
| Transport | TLS 1.2 ou 1.3 seulement ; certificat épinglé par l'app | oui |
| Écoute | une seule adresse précise ; refus de `0.0.0.0` et du mode sans TLS hors boucle locale | oui |
| Appairage | code à usage unique, 100 bits, 10 minutes, créé sur le relais | oui |
| Connexion | défi signé (ECDSA P-256), utilisable une fois ; aucun mot de passe | oui |
| Jetons | aléatoires, 15 minutes, gardés en mémoire sous forme d'empreinte | oui |
| Autorisation | 39 routes privées, chacune refuse l'anonyme ; une session de direct n'appartient qu'à son appareil | oui |
| Entrées | corps ≤ 16 Ko, en-têtes ≤ 8 Ko, adresse ≤ 2 Ko ; champs inconnus refusés ; types stricts | oui |
| Erreurs | un code, jamais de trace ni de reprise de l'entrée | oui |
| Commandes caméra | liste fermée ; aucun accès générique aux réglages ; mots de passe de la caméra jamais relus | oui |
| Direct | ticket propre à la session, mort en 60 s sans renouvellement authentifié ; trois noms de fichier servis | oui |
| Séquences | jamais en clair sur disque ; clé enveloppée par appareil ; effacées à l'accusé, à 30 jours ou au-delà de 2 Go | oui |
| Journal | qui a fait quoi, sans secret ; 10 Mo au plus | oui |
| Saturation | 16 connexions par adresse ; 10 s pour envoyer une requête ; 10 s pour finir la poignée de main TLS | oui |
| Documentation | aucune page `/docs` ni `/openapi.json` servie par le relais | oui |

## 3. Ce que les tests d'intrusion ont donné

Un vrai serveur TLS, attaqué avec des connexions brutes.

| Attaque | Résultat |
|---|---|
| TLS 1.0 et 1.1 ; HTTP en clair sur le port TLS | refusés |
| Certificat d'un attaquant | rejeté par un client qui n'épingle que celui du relais |
| Verbes inattendus (`TRACE`, `OPTIONS`, `CONNECT`…) | 405 |
| Contrebande de requêtes (deux longueurs, longueur + morceaux) | 400 / 411, une seule réponse |
| Hôte absent, hôte étranger, ré-association DNS | 400 / 421 |
| 13 ruses de chemin (`//`, `..`, `%2f`, `;`, octet nul, majuscules…) | jamais de route privée, jamais de redirection |
| Jeton dans l'adresse, dans un cookie, dans un autre en-tête | 401 |
| 9 corps hostiles (imbrication profonde, `NaN`, XML à entité externe, mauvais type…) | 400, le relais continue |
| Corps compressé piégé | non décompressé, 400 |
| 12 évasions du dossier de direct avec un vrai ticket | 404, aucun octet de la base |
| Ticket deviné | 404 |
| Injection SQL dans les filtres | 400, base intacte |
| 80 connexions muettes | toutes fermées par le relais, service maintenu |
| Requête ou corps envoyé octet par octet | coupé en 10 s |
| Connexion sans poignée de main TLS | fermée en 10 s |
| Devinette de codes d'appairage | 5 essais par minute, puis 429 |
| 700 requêtes en rafale, avec adresse falsifiée (`X-Forwarded-For`) | 429, le relais reste en marche |
| Ports ouverts par le processus et ses enfants | un seul : celui de l'API |
| Arguments des processus (`ps`) | ni ticket, ni jeton, ni mot de passe |
| 45 000 entrées aléatoires ou corrompues sur 9 analyseurs de la bibliothèque | aucun blocage, aucune erreur non prévue |

## 4. Failles trouvées et corrigées pendant ce travail

| Origine | Faille | Correction |
|---|---|---|
| Audit de la bibliothèque | flux vidéo servi sans jeton à tout programme local ; écoute sur toutes les interfaces | le relais remplace ce serveur par un passage en mémoire : plus aucun port |
| Audit de la bibliothèque | téléchargement d'une adresse arbitraire fournie par le cloud | seules les adresses HTTPS du stockage du fabricant, sans redirection, taille bornée ; et le relais ne télécharge plus rien |
| Test d'intrusion | 90 connexions muettes rendaient le relais indisponible | délai d'envoi et plafond par adresse |
| Test d'intrusion | un en-tête de 70 Ko passait selon le découpage réseau | limite explicite à 8 Ko |
| Relecture indépendante | la séquence en cours était écrite en clair sur le disque | enregistrement en mémoire, seul le chiffré est écrit |
| Relecture indépendante | un appareil pouvait effacer une séquence qu'il ne peut pas lire | accusé et suppression réservés aux appareils qui en ont la clé |
| Relecture indépendante | un appareil pouvait retirer tous les autres | règle d'ancienneté |
| Relecture indépendante | cinq mauvais codes bloquaient l'appairage de tous | blocage supprimé (le code est impossible à deviner) |
| Relecture indépendante | un cloud lent figeait toutes les requêtes | le verrou n'est plus tenu pendant l'appel à la caméra |
| Relecture indépendante | code d'appairage visible dans les arguments de `qrencode` | QR code dessiné par le relais lui-même : le code n'est remis à aucun autre programme |
| Relecture indépendante | dossier temporaire au nom prévisible | nom aléatoire, création exclusive |
| Relecture indépendante | corps de requête envoyé au compte-gouttes ; poignée de main TLS jamais finie | délais de 10 s |
| Relecture indépendante | adresse falsifiable depuis la machine ; journal et stockage sans limite ; lecteur de flux figé gardant la caméra active ; clé remise à un appareil retiré pendant l'enregistrement | corrigés, chacun avec son test |

## 5. Ce qui reste vrai malgré tout

| Risque | Pourquoi il reste | Ce qui le réduit |
|---|---|---|
| **Le fabricant peut accéder à la caméra** | son logiciel interne est fermé et la connexion s'établit par ses serveurs | mot de passe de compte unique ; pas d'abonnement cloud ; caméra tournée vers une entrée ; alimentation coupée en présence ; à terme, caméra privée d'Internet : le flux local ONVIF/RTSP fonctionne (vérifié le 27 novembre 2026), reste à bâtir le pilote local |
| La vidéo n'est pas chiffrée entre la caméra et le relais | le protocole du fabricant ne fait que la brouiller | relais sur le même réseau que la caméra : la vidéo ne sort pas de la maison (test R02) |
| Les identifiants du compte du fabricant sont sur le relais | il doit s'y connecter | fichier `.env` en accès privé ; machine dédiée ; disque chiffré conseillé |
| Le mot de passe Wi-Fi transite par le cloud du fabricant | c'est ainsi que la caméra le reçoit (HTTPS) | n'utiliser la reconfiguration que si nécessaire |
| `ffmpeg` lit des flux venant de la caméra | une faille de `ffmpeg` serait exploitable par un flux piégé | bac à sable `systemd` ci-dessous ; mises à jour |
| Sur un Mac de développement, les segments du direct sont sur disque quelques secondes | pas de stockage en mémoire sur macOS | sans objet sur le Raspberry Pi (Linux) |
| Saturation par un très grand nombre de machines | un plafond par adresse ne suffit pas contre une foule | relais joignable seulement par le VPN |
| Un appareil déverrouillé et volé garde l'accès | il est un appareil légitime | le retirer depuis un appareil plus ancien ou depuis le relais |

### Pilotage local (ONVIF et RTSP)

En mode `onvif`, le relais ne contacte plus le fabricant : sa seule connexion
sortante va à la caméra, sur le réseau de la maison (vérifié). Protections
propres à ce mode, chacune testée :

| Risque | Protection |
|---|---|
| Mot de passe de la caméra visible dans les arguments de `ffmpeg` | le relais lit lui-même le flux RTSP ; `ffmpeg` ne reçoit que des données |
| Caméra compromise qui renvoie une autre adresse (flux, abonnement) | seule la partie « chemin » est reprise ; l'hôte reste celui configuré |
| Adresse de caméra hors de la maison | seules les plages privées 10/8, 172.16/12 et 192.168/16 sont acceptées |
| Réponse XML piégée | taille bornée, toute déclaration DTD refusée |
| Paquets vidéo malformés | tailles bornées ; 20 000 entrées aléatoires sans incident |

Points d'attention : le mot de passe ONVIF de la caméra ne fait que
5 caractères (à allonger depuis l'app du fabricant) ; l'ONVIF et le RTSP sont
en clair sur le réseau local, d'où l'intérêt d'isoler caméra et relais sur un
réseau à part ; donner à la caméra une adresse fixe sur le routeur.

## 6. Installer le relais sur le Raspberry Pi

1. Système à jour, mises à jour de sécurité automatiques (`unattended-upgrades`).
2. Un utilisateur dédié sans mot de passe ni shell :

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin eyesedge
```

3. Le projet dans `/opt/eyesedge`, propriété de `eyesedge` ; `.env` en mode 600.
4. Le relais n'écoute que sur l'adresse du VPN : `RELAY_HOST=<adresse Tailscale ou WireGuard>`.
5. Pare-feu : tout refuser en entrée sauf le VPN et SSH par clé.
6. Aucun port redirigé sur la box.
7. Le service, enfermé :

```ini
# /etc/systemd/system/eyesedge-relay.service
[Unit]
Description=EyesEdge relay
After=network-online.target
Wants=network-online.target

[Service]
User=eyesedge
WorkingDirectory=/opt/eyesedge
ExecStart=/opt/eyesedge/.venv/bin/python -m relay serve
Restart=on-failure
RuntimeDirectory=eyesedge
Environment=XDG_RUNTIME_DIR=/run/eyesedge
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
ReadWritePaths=/opt/eyesedge/relay_data
MemoryMax=1G
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
```

`RuntimeDirectory` crée `/run/eyesedge` en mémoire : c'est là que vont les
segments du direct. Sans stockage en mémoire, le relais refuse de démarrer sous
Linux.

8. Appairer chaque appareil sur place : `sudo -u eyesedge /opt/eyesedge/.venv/bin/python -m relay pair`.

### Certificat Tailscale (facultatif)

Avec Tailscale, `tailscale cert <nom>.ts.net` délivre un certificat reconnu par
iOS. Le déclarer avec `RELAY_TLS_CERT_FILE`, `RELAY_TLS_KEY_FILE` et
`RELAY_PUBLIC_HOSTS=<nom>.ts.net` : `AVPlayer` lit alors le direct sans
montage particulier. À renouveler tous les 90 jours ; l'épinglage ne s'applique
plus à ce certificat.

## 7. Rejouer les vérifications

```bash
python -m pytest tests_relay -q
```

| Fichier | Contenu |
|---|---|
| `tests_relay/test_api.py` | fonctionnement sur caméra simulée |
| `tests_relay/test_security.py` | ce que le relais doit refuser, cacher ou effacer |
| `tests_relay/test_pentest.py` | attaques réseau sur un vrai serveur TLS et bombardement des analyseurs |
