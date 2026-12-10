# EyesEdge — ce que l'application peut faire avec la caméra, par le relais

Pour le product owner, puis pour le designer. Ce document dit **ce que
l'utilisateur peut faire**, **comment ça se passe**, et **ce que l'écran doit
prévoir**. Le détail technique est dans [`INTEGRATION-iOS.md`](INTEGRATION-iOS.md)
et [`openapi.yaml`](openapi.yaml).

## En bref

- Le **relais** est un petit serveur à la maison. Lui seul parle à la caméra.
  L'application ne parle qu'au relais.
- Première version : l'application marche **à la maison seulement**.
- Caméra essayée : Codnida LC323 (ampoule-caméra orientable, image QHD, son).
- **Règle pour le design :** chaque caméra annonce ce qu'elle sait faire. Une
  fonction annoncée absente est masquée ou grisée. Voir § 13.
- Tout ce qui n'est pas écrit ici n'existe pas dans le relais. Voir § 12.

Chaque fonction porte un état de vérification :

| État | Sens |
|---|---|
| **Vérifié** | essayé sur la vraie caméra |
| **Simulé** | essayé sur la caméra simulée seulement |
| **Écrit** | codé, jamais essayé |
| **Absent** | le relais ne le fait pas |

## Vue d'ensemble

| Domaine | Ce que l'utilisateur peut faire | État |
|---|---|---|
| Connexion | appairer son appareil par QR code, puis se connecter sans mot de passe | Vérifié côté relais |
| Appareils | voir les appareils appairés, en retirer un, activer ou couper les notifications | Vérifié côté relais |
| Caméras | voir ses caméras et leur état, en ajouter une, en retirer une | Vérifié |
| Wi-Fi | changer le Wi-Fi d'une caméra en ligne | Recherche vérifiée ; changement écrit |
| Direct | regarder en direct avec le son, choisir la qualité | Vérifié |
| Commandes | sirène, avertissement, lumière, orientation, positions, redémarrage | Selon la commande, voir § 7 |
| Réglages | détection, type de détection, durée des séquences, sirène automatique | Vérifié, sauf sirène automatique |
| Séquences | historique des détections, lecture, enregistrement dans iCloud, suppression | Vérifié pour 30 secondes |
| Événements | écrans mis à jour seuls quand l'application est ouverte | Vérifié |
| Notifications | être prévenu d'une détection ou d'une coupure, application fermée | Écrit |

## 1. Connexion (services « Public »)

Relier un iPhone ou un iPad au relais une fois, puis s'y connecter sans mot de
passe.

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Savoir si le relais répond | Une simple question, sans connexion. | `GET /v1/health` |
| Appairer son appareil | Il lance une commande sur le relais. Le relais affiche un QR code, valable 10 minutes et utilisable une fois. L'application le lit et donne un nom à l'appareil (1 à 64 caractères). | `POST /v1/pair` |
| Se connecter | Automatique et invisible : à chaque lancement, puis toutes les 15 minutes. L'appareil prouve son identité avec une clé gardée dans sa puce sécurisée. | `POST /v1/auth/challenge`, `POST /v1/auth/token` |

À prévoir à l'écran :

- **QR code.** Il porte l'adresse du relais, son empreinte de sécurité et le
  code. La lecture du QR code est le chemin normal ; la saisie à la main
  obligerait à taper les trois.
- **Échecs de l'appairage.** Code faux, expiré ou déjà utilisé → demander un
  nouveau code. Cinq appareils déjà appairés → en retirer un. Appareil déjà
  appairé → se connecter. Plus de 5 essais par minute → attendre.
- **Relais injoignable.** C'est l'application qui le constate, quand le relais
  ne répond pas.
- **Appareil retiré.** La connexion est refusée : retour à l'appairage.
- **Téléphone verrouillé.** Les clés ne se lisent que téléphone déverrouillé :
  l'application ne récupère rien tant qu'il est verrouillé.

État : vérifié côté relais. Côté iPhone, rien n'est encore construit.

## 2. Appareils (services « Devices »)

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Voir les appareils appairés | Pour chacun : nom, date d'appairage, dernière activité, « cet appareil », notifications actives ou non. | `GET /v1/devices` |
| Retirer un appareil | Cet appareil, ou un appareil appairé après lui. Un appareil plus ancien se retire sur le relais, par une commande. | `DELETE /v1/devices/{id}` |
| Activer les notifications sur cet appareil | L'application donne au relais l'adresse de notification de l'appareil. | `PUT /v1/devices/me/push` |
| Couper les notifications sur cet appareil | Le relais oublie cette adresse. | `DELETE /v1/devices/me/push` |

À prévoir à l'écran :

- 5 appareils au plus.
- Le bouton « Retirer » n'apparaît que sur les lignes où le relais l'autorise.
  La règle protège le propriétaire : un appareil récent volé ne peut pas
  l'évincer.
- Retirer cet appareil renvoie à l'appairage.
- Les notifications se règlent **par appareil, en tout ou rien** : pas par
  caméra, pas par type de détection.

## 3. Caméras (services « Cameras »)

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Voir ses caméras | Pour chacune : numéro de série, nom, modèle, version, état, ce qu'elle sait faire, et son état courant (lumière, sirène, détection, qualité, enregistrement en cours). | `GET /v1/cameras` |
| Voir une caméra | Les mêmes informations, pour une seule. | `GET /v1/cameras/{id}` |
| Voir les caméras à ajouter | Celles du compte du fabricant qui ne sont pas encore dans l'application. | `GET /v1/cameras/available` |
| Ajouter une caméra | Il en choisit une dans cette liste. | `POST /v1/cameras` |
| Retirer une caméra | Elle quitte l'application et ses séquences sont effacées du relais. Elle reste liée au compte du fabricant : on peut la rajouter. | `DELETE /v1/cameras/{id}` |
| Voir une image d'aperçu | La dernière image fixe que le relais détient. | `GET /v1/cameras/{id}/snapshot` |

Les états d'une caméra :

| État | Sens |
|---|---|
| Connectée | le relais la joint |
| Déconnectée | le relais ne la joint plus |
| À reconfigurer | elle a été remise à zéro |
| Vérification… | le relais vient de démarrer et ne l'a pas encore jointe |
| Injoignable | c'est le relais qui ne répond pas (état décidé par l'application) |

À prévoir à l'écran :

- **« Ajouter » ne met pas en service une caméra neuve.** Une caméra neuve, ou
  remise à zéro, doit d'abord être reliée une fois avec l'application du
  fabricant. Ensuite elle apparaît dans la liste à ajouter.
- **Pas de renommage.** Le nom vient du compte du fabricant ; aucun service ne
  le change.
- **Aperçu absent ou ancien.** L'image vient du cloud du fabricant, sa
  fraîcheur n'est pas garantie, et elle peut ne pas exister. Prévoir un
  remplaçant : la vignette de la dernière séquence, ou un fond neutre.
- **Passage à « Déconnectée ».** En moins d'une minute (10 à 35 secondes,
  calculé, pas mesuré).
- **Relais pas encore prêt.** Juste après son démarrage, la liste peut être
  indisponible : réessayer 10 secondes plus tard.

État : liste, états et ajout vérifiés. Image d'aperçu : écrite.

## 4. Wi-Fi (services « Wi-Fi »)

Changer le réseau Wi-Fi d'une caméra **déjà ajoutée et en ligne**.

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Voir les réseaux que la caméra capte | La caméra cherche pendant 12 secondes. La liste arrive triée du plus fort au plus faible, noms seuls. | `POST /v1/cameras/{id}/wifi/scan` |
| Envoyer le réseau choisi et son mot de passe | Le relais transmet à la caméra et ne garde pas le mot de passe. | `POST /v1/cameras/{id}/wifi` |
| Suivre la connexion | L'application redemande l'état toutes les 2 secondes : en cours, reliée, ou échec. | `GET /v1/cameras/{id}/wifi` |

À prévoir à l'écran :

- Réseaux **2,4 GHz seulement**.
- Liste vide après 12 secondes : ce n'est pas une erreur. Proposer de relancer.
- Nom du réseau : 32 caractères au plus. Mot de passe : 63 au plus, vide
  accepté (réseau ouvert).
- Sans « reliée » après 90 secondes : traiter comme un échec.
- **Risque.** Avec un mauvais mot de passe, la caméra peut rester hors ligne.
  Il faut alors la relier avec l'application du fabricant.
- Ce n'est pas la mise en service d'une caméra neuve (voir § 3).

État : recherche vérifiée (3 réseaux trouvés). Changement de réseau : écrit.

## 5. Direct (services « Live »)

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Regarder en direct, avec le son | L'application ouvre une séance. Le relais lui donne deux adresses de flux (voir § 6). | `POST /v1/cameras/{id}/live` |
| Rester en direct | L'application redit au relais « je regarde encore » toutes les 20 secondes. Invisible pour l'utilisateur. | `POST /v1/cameras/{id}/live/{séance}/keepalive` |
| Changer la qualité | Parmi les qualités que la caméra annonce. | `PUT /v1/cameras/{id}/live/quality` |
| Arrêter | En quittant l'écran. | `DELETE /v1/cameras/{id}/live/{séance}` |

À prévoir à l'écran :

- **Qualités.** Aujourd'hui : QHD et SD. « AUTO » n'existe que si le relais
  passe par le seul cloud du fabricant. Toujours afficher la liste annoncée.
- **Démarrage.** Le flux est prêt côté relais en 1 seconde environ. Le temps
  d'affichage sur iPhone n'est pas encore mesuré.
- **Durée.** Une séance dure 30 minutes au plus ; l'application en rouvre une.
- **Séance perdue.** Sans nouvelles de l'application pendant 60 secondes
  (application en arrière-plan, réseau coupé), la séance est fermée : il faut
  la rouvrir au retour.
- **Places limitées.** 3 séances en même temps sur le relais, tous appareils
  confondus. Au-delà : refus, à dire à l'utilisateur.
- **Une caméra à la fois par appareil.** Ouvrir un direct ferme le précédent
  du même appareil.
- **Son.** Il est dans le flux ; « Son coupé » est un réglage du lecteur.
- **Capturer une image, enregistrer le direct.** Faits par l'application, sans
  le relais.

État : vérifié (QHD 2304×1296, son, les deux flux).

## 6. Média (services « Media »)

Ce ne sont pas des fonctions : ce sont les deux tuyaux par où passe l'image du
direct. Mais leur **retard** change le design.

| Flux | Retard sur le réel | Lecteur | Service |
|---|---|---|---|
| Standard | 15 à 20 secondes | celui d'Apple, premier lot | `GET /v1/media/{ticket}/{fichier}` |
| Rapide | 1 à 2 secondes | lecteur maison, lot suivant | `GET /v1/media/{ticket}/stream.ts` |

À prévoir à l'écran :

- **Avec le flux standard, toute commande se voit 15 à 20 secondes plus
  tard** : une flèche d'orientation, la lumière, une personne qui passe. Le
  design du premier lot doit en tenir compte (retour immédiat sur le bouton,
  pas sur l'image).
- Ce retard vient de la caméra : elle n'envoie une image complète que toutes
  les 5 secondes.
- L'adresse d'un flux ne vaut que pour sa séance. Séance fermée, flux coupé.

État : vérifié, les deux flux.

## 7. Commandes (services « Commands »)

| L'utilisateur peut | Comment ça se passe | Service | État |
|---|---|---|---|
| Faire sonner la sirène, l'arrêter | Deux ordres : marche, arrêt. | `POST /v1/cameras/{id}/siren` | Écrit |
| Lancer un avertissement | Un bref signal sonore avec la lumière, 3 secondes, qui s'arrête seul. | `POST /v1/cameras/{id}/warning` | Écrit |
| Allumer ou éteindre la lumière | Deux ordres : marche, arrêt. | `POST /v1/cameras/{id}/light` | Ordre accepté, pas confirmé à l'œil |
| Orienter la caméra | Quatre directions. Chaque appui la fait tourner un court instant : 0,5 seconde par défaut, de 0,1 à 3 secondes. | `POST /v1/cameras/{id}/ptz` | Vérifié |
| Arrêter le mouvement | Tout de suite. | `POST /v1/cameras/{id}/ptz/stop` | Vérifié |
| Voir les positions mémorisées | 6 au plus, chacune avec un nom. | `GET /v1/cameras/{id}/positions` | Vérifié |
| Mémoriser la position courante | Dans une case de 1 à 6, avec un nom de 1 à 32 caractères. | `PUT /v1/cameras/{id}/positions/{case}` | Vérifié |
| Aller à une position | La caméra tourne jusqu'à elle, exacte à quelques degrés près. | `POST /v1/cameras/{id}/positions/{case}/goto` | Vérifié |
| Oublier une position | La case se libère. | `DELETE /v1/cameras/{id}/positions/{case}` | Vérifié |
| Parler à travers la caméra | Le service répond toujours « non disponible ». | `POST /v1/cameras/{id}/talk` | Absent |
| Redémarrer la caméra | Elle passe « Déconnectée » puis « Connectée » en 30 secondes environ, 2 minutes au plus. Le direct est à rouvrir. | `POST /v1/cameras/{id}/restart` | Vérifié |
| Remettre à zéro usine | Il faut retaper le numéro de série pour confirmer. La caméra quitte le réseau et doit être reliée avec l'application du fabricant. | `POST /v1/cameras/{id}/factory-reset` | Écrit |

À prévoir à l'écran :

- **Remise à zéro usine : retirée de la première version.** Le service existe,
  l'application ne l'appelle pas.
- **Parler : tuile « Indisponible »**, sans demande d'accès au micro.
- **Sirène.** Elle sonne jusqu'à l'ordre d'arrêt. Ce que fait la caméra si
  l'arrêt ne vient pas n'a pas été essayé.
- **Bouton à jour partout.** Quand un appareil allume la lumière ou la sirène,
  les autres appareils ouverts sont prévenus (voir § 10).
- **Échecs à dire.** « La commande n'a pas abouti », « La caméra est
  déconnectée », « La caméra ne répond pas ».
- **Caméra déconnectée :** toutes les commandes sont refusées.
- 60 commandes par minute et par appareil au plus.

## 8. Réglages (services « Settings »)

Par caméra. Lecture : `GET /v1/cameras/{id}/settings`. Changement :
`PATCH /v1/cameras/{id}/settings`.

| Réglage | Valeurs | Effet | État |
|---|---|---|---|
| Détection | oui / non | Sur « non », plus aucune séquence ni notification de détection. | Vérifié |
| Type de détection | personne, animal, tout mouvement | La caméra ne signale que ce type. Limité aux types qu'elle annonce. | Réglage vérifié ; tri réel à observer |
| Durée des séquences | 30 secondes, 1 minute, 2 minutes | Longueur de chaque séquence enregistrée. | 30 s vérifié ; 1 et 2 minutes simulés |
| Sirène automatique | oui / non | La caméra sonne seule à chaque détection. | Écrit |

À prévoir à l'écran :

- Pendant l'envoi : « Envoi… ». En cas d'échec : l'ancienne valeur revient,
  avec un message.
- Un réglage changé sur un appareil est signalé aux autres (voir § 10).
- « Animal » peut dépendre d'un service payant du fabricant : non vérifié.

## 9. Séquences (services « Clips »)

Une séquence = la vidéo enregistrée par le relais à chaque détection.

| L'utilisateur peut | Comment ça se passe | Service |
|---|---|---|
| Voir les séquences, les plus récentes d'abord | Par jour, par caméra, par type. 50 par page, 100 au plus. Chaque ligne : caméra, heure, durée, type, taille, vidéo encore sur le relais ou non. | `GET /v1/clips` |
| Voir les jours qui ont des séquences | Pour un mois : les jours et le nombre de séquences. Sert au calendrier. | `GET /v1/clips/days` |
| Ouvrir une séquence | Ses informations, et de quoi la déchiffrer sur cet appareil. | `GET /v1/clips/{id}` |
| Lire la vidéo | Téléchargée chiffrée, déchiffrée sur l'appareil. | `GET /v1/clips/{id}/content` |
| Voir la vignette | Une image d'aperçu, chiffrée elle aussi. | `GET /v1/clips/{id}/thumbnail` |
| La garder dans iCloud | L'application la range dans iCloud, vérifie, puis le dit au relais, qui efface sa copie. | `POST /v1/clips/{id}/ack` |
| La supprimer | Du relais, et de iCloud par l'application. | `DELETE /v1/clips/{id}` |

La vie d'une séquence :

1. La caméra détecte. Le relais enregistre 30 secondes, 1 minute ou 2 minutes.
2. À la fin de l'enregistrement, le relais chiffre la séquence pour les
   appareils appairés à ce moment, puis prévient l'application.
3. L'application la télécharge, la déchiffre et la range dans iCloud.
4. Elle confirme. Le relais efface sa copie, pour de bon.
5. La ligne reste 30 jours dans l'historique. La vidéo se lit depuis iCloud.

À prévoir à l'écran :

- **La séquence arrive après coup** : 30 secondes à 2 minutes après la
  détection, selon la durée réglée.
- **Une séquence à la fois par caméra.** Une détection pendant un
  enregistrement n'en crée pas une seconde.
- **Elle commence environ 5 secondes avant la détection.**
- **Image et son de la caméra, sans perte :** QHD 2304×1296.
- **Poids.** 30 secondes : 2,5 Mo environ (mesuré). 2 minutes : 10 Mo environ
  (estimé).
- **« Nouvelle » :** séquence que l'application n'a pas encore vue.
- **« Enregistrement en cours » :** le relais le dit dans l'état de la caméra.
- **Vidéo absente du relais :** déjà rangée dans iCloud, ou effacée faute de
  place. L'application la lit depuis iCloud.
- **Appareil appairé après la séquence :** il ne peut pas la lire sur le
  relais, seulement depuis iCloud.
- **iCloud indisponible :** l'application garde la vidéo sur l'appareil et ne
  confirme pas ; le relais garde sa copie.
- **Limites du relais :** 30 jours **et** 2 Go. Au-delà de 2 Go, les plus
  anciennes non récupérées sont effacées.
- **Aucune séquence** si la détection est coupée, ou si aucun appareil n'est
  appairé.

État : chaîne complète vérifiée pour 30 secondes. 1 et 2 minutes : simulées.

## 10. Événements (services « Events »)

Quand l'application est ouverte, elle demande en continu au relais « quoi de
neuf ? ». Service : `GET /v1/events`. L'utilisateur ne voit rien de ce
mécanisme ; il voit ses écrans se mettre à jour seuls.

| Ce qui arrive | Ce que l'écran fait |
|---|---|
| Nouvelle séquence | une ligne « Nouvelle » apparaît, le téléchargement démarre |
| Séquence rangée dans iCloud par un autre appareil | la ligne se met à jour |
| Séquence supprimée | la ligne disparaît |
| Caméra connectée, déconnectée, à reconfigurer | le point d'état change |
| Réglages changés ailleurs | l'écran des réglages se relit |
| Sirène ou lumière changée ailleurs | le bouton se met à jour |
| La caméra redémarre | message « La caméra redémarre » |
| Caméra ajoutée ou retirée ailleurs | la liste se relit |

À prévoir à l'écran : aucun « tirer pour rafraîchir » n'est nécessaire sur ces
points, application ouverte. Application fermée : voir § 11.

État : vérifié.

## 11. Notifications

Application fermée ou en arrière-plan. Pas de service propre : il suffit
d'activer les notifications de l'appareil (§ 2).

| Notification | Contenu |
|---|---|
| Personne détectée | un texte et le numéro de série de la caméra |
| Animal détecté | idem |
| Mouvement détecté | idem |
| Caméra déconnectée | idem |
| Caméra reconnectée | idem |

À prévoir à l'écran :

- **Pas d'image dans la notification.** Texte seul.
- Les notifications d'une même caméra sont regroupées.
- La notification de détection part dès la détection, sans attendre la fin
  de l'enregistrement de la séquence.
- Elle désigne la caméra, pas la séquence, qui n'existe pas encore à cet
  instant : un appui mène à la caméra ou à son historique.
- Une seule notification par changement d'état de la caméra.

État : écrit, jamais essayé. Il manque la clé Apple du compte développeur.

## 12. Ce que le relais ne fait pas

| Sujet | Conséquence |
|---|---|
| Parler à travers la caméra | tuile « Indisponible » |
| Mettre en service une caméra neuve ou remise à zéro | passer une fois par l'application du fabricant |
| Marcher hors de la maison | reporté, avec un VPN, à une version suivante |
| Image dans la notification | texte seul |
| Enregistrement continu | seulement des séquences sur détection |
| Zones, sensibilité ou horaires de détection | aucun réglage de ce genre |
| Vision nocturne, retournement de l'image, voyant | aucun réglage de ce genre |
| Renommer une caméra | le nom vient du compte du fabricant |
| Inviter une autre personne, comptes, mots de passe | un appareil appairé = un accès complet |
| Album (captures et enregistrements du direct) | fait par l'application et iCloud, sans le relais |
| Vidéo d'une séquence déjà rangée | lue depuis iCloud, plus sur le relais |
| Mise à jour du logiciel de la caméra | aucun service |

## 13. Ce qui dépend du réglage du relais

Le relais a trois façons de piloter la caméra. Le réglage actuel est le
premier. L'application ne suppose rien : elle lit ce que chaque caméra annonce.

| Fonction | Local + cloud (actuel) | Local seul | Cloud seul |
|---|---|---|---|
| Direct, son, orientation, redémarrage | oui | oui | oui |
| Qualités | QHD, SD | QHD, SD | AUTO, SD, QHD |
| Positions mémorisées | oui | oui | non |
| Sirène, avertissement, lumière, sirène automatique | oui | non | oui |
| Type de détection | les trois | « tout mouvement » seulement | les trois |
| Détection oui / non | oui | oui | oui |
| Changement de Wi-Fi | oui | non | oui |
| Image d'aperçu | oui, fraîcheur non garantie | non | oui |
| Séquence qui commence avant la détection | oui | oui | non |
| Parler | non | non | non |

Conséquence pour le design : **chaque commande doit avoir un état « absente »**
(masquée ou grisée). Sont concernés : positions, sirène, avertissement,
lumière, sirène automatique, types de détection, changement de Wi-Fi, image
d'aperçu, qualité AUTO.

« Local seul » est le but : la caméra coupée d'Internet, plus rien ne sort de
la maison. Il n'est pas encore le réglage retenu, faute de l'essai « caméra
coupée d'Internet ».

## 14. Chiffres utiles au design

| Sujet | Valeur |
|---|---|
| Appareils appairés | 5 au plus |
| Nom d'un appareil | 1 à 64 caractères |
| Code d'appairage | valable 10 minutes, une seule fois |
| Positions mémorisées | 6 au plus, nom de 1 à 32 caractères |
| Impulsion d'orientation | 0,1 à 3 secondes, 0,5 par défaut |
| Avertissement | 3 secondes |
| Durées de séquence | 30 secondes, 1 minute, 2 minutes |
| Directs en même temps | 3 sur le relais |
| Durée d'un direct | 30 minutes, puis à rouvrir |
| Retard du direct | 15 à 20 secondes (standard), 1 à 2 secondes (rapide) |
| Recherche Wi-Fi | 12 secondes |
| Connexion au Wi-Fi | échec après 90 secondes |
| Redémarrage | 30 secondes environ, 2 minutes au plus |
| Passage à « Déconnectée » | moins d'une minute |
| Séquences sur le relais | 30 jours et 2 Go |
| Historique | 50 séquences par page |

## 15. Messages à prévoir

| Situation | Message type |
|---|---|
| Le relais ne répond pas | « Relais injoignable » |
| La caméra est hors ligne | « La caméra est déconnectée » |
| La caméra ne répond pas à temps | « La caméra ne répond pas » |
| Un ordre échoue | « La commande n'a pas abouti » |
| Fonction absente de cette caméra | commande masquée ou grisée, pas de message |
| Trop de directs ouverts | dire que 3 directs sont déjà en cours |
| Trop de demandes | attendre le délai donné par le relais |
| Appareil retiré | retour à l'appairage |
| Code d'appairage refusé | demander un nouveau code |
| Aucun réseau Wi-Fi trouvé | « Aucun réseau Wi-Fi 2,4 GHz », avec « Relancer » |
| La caméra n'a pas rejoint le Wi-Fi | « La caméra ne s'est pas reliée » |
| Vidéo plus sur le relais | la lire depuis iCloud, sans message d'erreur |
| Relais en cours de démarrage | réessayer 10 secondes plus tard |
