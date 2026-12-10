# EyesEdge — guide d'intégration du relais pour l'application iOS

Ce guide dit **quoi appeler, quand, et pourquoi**. Le détail exact de chaque
champ est dans [`openapi.yaml`](openapi.yaml) (Swagger) : en cas de doute, le
Swagger fait foi.

- Version de l'API : `v1` (préfixe de tous les chemins).
- Format : JSON en UTF-8, sauf les médias.
- Le relais ne parle qu'à l'application : jamais de navigateur, jamais de tiers.
- Pour le product owner et le designer : [`CAPACITES.md`](CAPACITES.md) dit la
  même chose fonction par fonction, sans le code.

## 1. Ce qu'est le relais

Un petit serveur chez l'utilisateur (un Mac pendant le développement, un
Raspberry Pi ensuite). Il est le **seul** à parler à la caméra. L'application
ne contacte jamais Meari ni la caméra.

```
iPhone / iPad  ──TLS──►  relais (maison)  ──►  caméra
      │                       │
      └── iCloud ◄── séquences téléchargées puis effacées du relais
```

Trois règles à garder en tête en écrivant le code Swift :

1. **Le relais n'a pas de mot de passe.** L'appareil prouve son identité avec
   une clé privée qui ne quitte jamais sa Secure Enclave.
2. **Le relais ne garde pas les vidéos.** Une séquence est chiffrée pour les
   appareils appairés, téléchargée, enregistrée dans iCloud, puis effacée du
   relais à la demande de l'application.
3. **Une erreur est un code, rien d'autre.** `{"error": "camera_offline"}`.
   L'application traduit le code ; elle n'affiche jamais le corps brut.

## 2. Joindre le relais

| Élément | Valeur |
|---|---|
| Adresse | lue dans le QR code d'appairage (`hosts`, `port`) |
| Transport | HTTPS obligatoire (TLS 1.2 ou 1.3) |
| Certificat | auto-signé par le relais, **épinglé** par l'application |
| En-tête `Host` | doit être un des `hosts` du QR code, sinon `421 unknown_host` |
| En-tête `Origin` | **ne jamais l'envoyer** : toute requête qui en porte un reçoit `403` |

### Épinglage du certificat

Le QR code donne `pin` : le SHA-256, en base64, de la clé publique du
certificat (format SubjectPublicKeyInfo DER). Dans le
`URLSessionDelegate`, pour chaque défi `serverTrust` :

1. prendre le certificat feuille, en extraire la clé publique au format SPKI DER ;
2. calculer son SHA-256, l'encoder en base64 ;
3. accepter la connexion **uniquement** si la valeur est égale à `pin`.

Ne pas désactiver la validation, ne pas ajouter d'exception ATS globale. Le pin
est gardé dans le Keychain avec l'identifiant de l'appareil.

> **Lecteur vidéo.** `AVPlayer` ne passe pas par ce délégué. Deux solutions :
> lire le flux HLS à travers un `AVAssetResourceLoaderDelegate` (schéma maison,
> les requêtes partent par la `URLSession` épinglée), ou installer sur le
> relais un certificat reconnu (voir `SECURITE.md`, « Certificat Tailscale »),
> auquel cas l'épinglage devient facultatif.

## 3. Appairage (une seule fois par appareil)

L'utilisateur lance `python -m relay pair` sur le relais. Le terminal affiche
un code à usage unique (valable 10 minutes), puis dessine le QR code à lire
avec l'application. Le QR code contient :

```json
{"v":1,"hosts":["100.64.0.5"],"port":8443,"tls":true,"pin":"<base64>","code":"ABCD-EFGH-JKLM-NPQR-STUV"}
```

Côté application :

1. Créer **deux** clés P-256 dans la Secure Enclave :
   - une clé de signature (`SecureEnclave.P256.Signing.PrivateKey`) ;
   - une clé d'échange (`SecureEnclave.P256.KeyAgreement.PrivateKey`).
   Elles doivent être différentes (`keys_must_differ` sinon).
2. Envoyer les deux clés **publiques** au format X9.63 non compressé
   (`publicKey.x963Representation`, 65 octets), en base64.

```
POST /v1/pair
{"pairing_code":"ABCD-EFGH-JKLM-NPQR-STUV","device_name":"iPhone du salon",
 "signing_key":"<base64 65 octets>","encryption_key":"<base64 65 octets>"}
→ 201 {"device_id":"<32 hexa>","server_time":1795000000}
```

3. Garder `device_id` et `pin` dans le Keychain.

| Code d'erreur | Sens | Écran |
|---|---|---|
| `invalid_pairing_code` (403) | code faux, expiré ou déjà utilisé | demander un nouveau code |
| `too_many_devices` (409) | 5 appareils déjà appairés | en retirer un |
| `device_already_paired` (409) | cette clé est déjà connue | se connecter directement |
| `too_many_requests` (429) | 5 essais par minute | attendre `Retry-After` secondes |

Créer les deux clés avec la protection `kSecAttrAccessibleWhenUnlockedThisDeviceOnly` :
un appareil volé et verrouillé ne peut alors plus se connecter au relais.

## 4. Connexion (à chaque lancement, puis toutes les 15 minutes)

```
POST /v1/auth/challenge   {"device_id":"…"}
→ 200 {"challenge":"…","expires_in":60}

POST /v1/auth/token       {"device_id":"…","challenge":"…","signature":"<base64 DER>"}
→ 200 {"access_token":"…","token_type":"Bearer","expires_in":900}
```

Le message à signer est exactement ces octets UTF-8 (deux retours à la ligne `\n`) :

```
EyesEdge-auth-v1
<device_id>
<challenge>
```

```swift
let message = Data("EyesEdge-auth-v1\n\(deviceID)\n\(challenge)".utf8)
let signature = try signingKey.signature(for: message).derRepresentation.base64EncodedString()
```

- Un défi ne sert qu'une fois, même en cas d'échec.
- Ensuite, toutes les requêtes portent `Authorization: Bearer <access_token>`.
- Sur `401 authentication_required` : refaire défi + jeton, puis rejouer la requête **une** fois.
- Sur `401 authentication_failed` au jeton : l'appareil a été retiré → repartir de l'appairage.
- Le jeton vit en mémoire seulement ; ne pas l'écrire sur disque.

## 5. Les services, écran par écran

Les identifiants (`camera_id`, `clip_id`, `device_id`) sont 32 caractères hexadécimaux opaques.

### E-01 Caméras

| Besoin | Appel |
|---|---|
| Liste des caméras | `GET /v1/cameras` |
| Point d'état et libellé | champ `status` de chaque caméra |
| Image d'aperçu de la carte | `GET /v1/cameras/{id}/snapshot` (JPEG) |
| Suivre les changements | `GET /v1/events` (§ 6) |

| `status` | Libellé de la maquette |
|---|---|
| `connected` | Connectée |
| `disconnected` | Déconnectée |
| `needs_setup` | À reconfigurer |
| `checking` | Vérification… (le relais n'a pas encore joint la caméra) |
| *(le relais ne répond pas)* | Injoignable — état décidé par l'application |

`capabilities` dit ce que la caméra sait faire : masquer ou griser les
commandes dont la capacité est `false`. `state` donne l'état courant
(`light_on`, `siren_on`, `detection_enabled`, `quality`).

**Image d'aperçu.** `snapshot` rend la dernière image fixe que le relais
détient. Elle vient du cloud du fabricant : sa fraîcheur n'est pas garantie,
et elle n'existe pas quand le relais tourne sans le cloud. `404 no_snapshot`
est donc un cas normal : montrer alors la vignette de la dernière séquence
(`GET /v1/clips/{id}/thumbnail`), ou un fond neutre. La demander une fois à
l'affichage de la liste, pas en boucle.

**Passage à « Déconnectée ».** En pilotage local, la caméra passe
`disconnected` après trois échanges ratés de suite : de 10 à 35 secondes
(calculé, pas mesuré sur la caméra). En pilotage par le seul cloud, l'état est
relu toutes les 30 secondes. Dans les deux cas, un seul événement
`camera.status` et une seule notification par changement d'état.

### E-02 Ajouter / reconfigurer une caméra

| Étape | Appel |
|---|---|
| Caméras du compte pas encore dans l'app | `GET /v1/cameras/available` |
| Montrer la caméra dans l'app | `POST /v1/cameras {"camera_id":"…"}` |
| La caméra cherche les réseaux | `POST /v1/cameras/{id}/wifi/scan` (15 s environ) |
| Envoyer réseau + mot de passe | `POST /v1/cameras/{id}/wifi` → `202 {"state":"connecting"}` |
| Suivre la connexion | `GET /v1/cameras/{id}/wifi` toutes les 2 s |

- **Ajouter d'abord.** Les trois routes `wifi` ne connaissent qu'une caméra
  déjà ajoutée par `POST /v1/cameras` : sur une caméra de `available`, elles
  répondent `404 camera_not_found`.
- Ces routes changent le Wi-Fi d'une caméra **en ligne**. Ce n'est pas une
  première mise en service (voir la limite connue plus bas).
- La recherche rend ce que la caméra a trouvé en 12 secondes ; passé ce délai
  elle rend une liste vide, pas une erreur. Proposer alors de relancer.
- `networks` est déjà trié du plus fort au plus faible ; afficher le nom seul.
- Liste vide → état « Aucun réseau Wi-Fi 2,4 GHz ».
- `camera_timeout` (504) ou `camera_offline` (503) → « La caméra ne répond pas ».
- `state` : `connecting` → `connected` (succès) ou `failed` (« ne s'est pas reliée »).
  Sans `connected` après 90 s, traiter comme un échec.
- Le mot de passe Wi-Fi n'est ni gardé ni journalisé par le relais. « Mot de
  passe gardé sur cet appareil » = Keychain de l'application.

> **Limite connue.** Le relais ne peut enrôler qu'une caméra **déjà liée au
> compte et en ligne**. Une caméra neuve, ou remise à zéro (donc hors réseau),
> doit d'abord être reliée une fois avec l'application du fabricant. Voir § 9.

### E-03 Direct

```
POST /v1/cameras/{id}/live        {"quality":"qhd"}   (corps facultatif)
→ 201 {"session_id":"…","expires_in":60,"renew_every":20,
       "hls_url":"/v1/media/<ticket>/index.m3u8",
       "ts_url":"/v1/media/<ticket>/stream.ts","ready":false,"quality":"qhd"}
```

| Besoin | Appel |
|---|---|
| Garder la session ouverte | `POST /v1/cameras/{id}/live/{session_id}/keepalive` toutes les `renew_every` secondes |
| Changer la qualité (AUTO / SD / QHD) | `PUT /v1/cameras/{id}/live/quality {"quality":"sd"}` |
| Quitter l'écran | `DELETE /v1/cameras/{id}/live/{session_id}` |
| Sirène | `POST /v1/cameras/{id}/siren {"on":true}` puis `{"on":false}` |
| Avertissement et flash | `POST /v1/cameras/{id}/warning` |
| Lumière | `POST /v1/cameras/{id}/light {"on":true}` |
| Orientation (4 flèches) | `POST /v1/cameras/{id}/ptz {"direction":"left","duration_ms":500}` |
| Arrêt immédiat | `POST /v1/cameras/{id}/ptz/stop` |
| Positions mémorisées | `GET /v1/cameras/{id}/positions` |
| Mémoriser la position | `PUT /v1/cameras/{id}/positions/{1..6} {"name":"Position 1"}` |
| Aller à une position | `POST /v1/cameras/{id}/positions/{n}/goto` |
| Oublier une position | `DELETE /v1/cameras/{id}/positions/{n}` |
| Détection activée / désactivée | `PATCH /v1/cameras/{id}/settings {"detection_enabled":false}` |
| Parler | `POST /v1/cameras/{id}/talk` → toujours `501 talk_not_supported` |

**Les deux flux.** Les chemins de média portent un ticket propre à la session
et ne demandent pas le jeton.

| Flux | Pour qui | Délai |
|---|---|---|
| `hls_url` (HLS, MP4 fragmenté, H.264 ou HEVC + AAC) | `AVPlayer` | 15 à 20 s sur la LC323 (une image clé toutes les 5 s) |
| `ts_url` (MPEG-TS continu) | lecteur maison à faible délai | 1 à 2 s |

- La playlist HLS existe en 1 seconde environ quand le relais tient le flux
  local ouvert (c'est le réglage du relais réel, `RELAY_PREROLL_SECONDS=6`),
  en 6 à 15 secondes sinon : attendre `ready: true` (réponse du
  keepalive) ou simplement la demander, le relais patiente jusqu'à 20 s.
- **Sans keepalive, la session meurt en 60 s** et le ticket ne vaut plus rien
  (`404`). Durée maximale : 30 minutes, puis en rouvrir une.
- Ouvrir une session sur une caméra ferme la précédente du même appareil.
- `too_many_live_sessions` (429) : 3 sessions au plus sur le relais.

**Son.** Le flux contient l'audio ; « Son coupé » est un réglage du lecteur.
**Capturer / Enregistrer.** Faits par l'application à partir de son lecteur ;
l'Album (E-07, E-08) n'utilise aucun service du relais.
**Positions.** Disponibles quand le relais pilote la caméra par le réseau
local (`capabilities.positions` = `true`) ; sinon les trois routes répondent
`501 positions_not_supported` et le menu « Positions » est à masquer. Le retour
à une position est exact à quelques degrés près (mécanique de la caméra).
**Qualités.** Toujours lire `capabilities.qualities` : en pilotage local la
caméra offre `qhd` et `sd`, sans `auto`.
**Redémarrage.** Après `restart`, la caméra passe aussitôt `disconnected` puis
`connected` (30 secondes environ sur la LC323, 2 minutes au plus) ; rouvrir le
direct à ce moment.
**Échec d'une commande.** Tout code autre que 2xx → « La commande n'a pas abouti ».

### E-04 / E-09 Historique, E-05 Lecture d'une séquence

| Besoin | Appel |
|---|---|
| Séquences d'un jour | `GET /v1/clips?day=2026-11-26` |
| Filtre par caméra / par type | `&camera_id=…` `&type=person\|animal\|any_motion` |
| Page suivante | `&before=<next_before>` |
| Jours ayant des séquences (calendrier) | `GET /v1/clips/days?month=2026-11` |
| Détail + clés de déchiffrement | `GET /v1/clips/{id}` |
| Vidéo chiffrée | `GET /v1/clips/{id}/content` |
| Aperçu chiffré | `GET /v1/clips/{id}/thumbnail` |
| Confirmer l'enregistrement dans iCloud | `POST /v1/clips/{id}/ack` |
| Supprimer | `DELETE /v1/clips/{id}` |

| `type` | Libellé |
|---|---|
| `person` | Personne |
| `animal` | Animal |
| `any_motion` | Tout mouvement |

**Cycle de vie d'une séquence — à respecter à la lettre :**

1. arrivée de l'événement `clip.created` (ou d'une notification) — en pilotage
   local la séquence commence environ 5 secondes **avant** la détection ;
2. `GET /v1/clips/{id}` puis `GET …/content` ; déchiffrer (§ 7) ;
3. écrire la vidéo dans iCloud **et vérifier qu'elle y est** ;
4. **seulement alors** `POST /v1/clips/{id}/ack` : le relais efface sa copie,
   définitivement ;
5. la ligne reste visible 30 jours avec `media_available: false` : l'application
   lit alors la vidéo depuis iCloud.

- Si iCloud est indisponible : garder la vidéo en local, **ne pas** envoyer `ack`.
- `clip_media_gone` (410) : déjà effacée du relais → la chercher dans iCloud.
- `clip_not_sealed_for_device` (403) / `sealed: null` : séquence enregistrée
  avant l'appairage de cet appareil → elle n'est lisible que depuis iCloud.
  Cet appareil ne peut alors ni l'accuser ni la supprimer du relais tant que
  la vidéo y est encore.
- Une séquence a l'image et le son du flux de la caméra, copiés sans
  réencodage : QHD 2304×1296 sur la LC323. Quand le relais tient le flux
  ouvert, elle commence quelques secondes avant la détection.
- Le relais garde 2 Go de séquences au plus : au-delà, les plus anciennes non
  récupérées sont effacées (`media_available` passe à `false`).
- Sans `ack`, le relais efface de lui-même au bout de 30 jours.
- « Supprimer » dans l'app = `DELETE` sur le relais **et** suppression dans iCloud.
- « Nouvelle » : séquence dont l'événement `clip.created` n'a pas encore été vu.

### E-06 Réglages de la caméra

`GET /v1/cameras/{id}/settings` puis `PATCH` avec les seuls champs modifiés.

| Réglage de la maquette | Champ | Valeurs |
|---|---|---|
| Détection | `detection_enabled` | `true` / `false` |
| Type de détection | `detection_type` | `person`, `animal`, `any_motion` (limité à `capabilities.detection_types`) |
| Durée des séquences | `clip_length_seconds` | `30`, `60` ou `120` |
| Sirène automatique | `auto_siren` | `true` / `false` |

| Action | Appel |
|---|---|
| Redémarrer | `POST /v1/cameras/{id}/restart` → `202` |
| Remettre à zéro usine | `POST /v1/cameras/{id}/factory-reset {"confirm_serial":"128565198"}` → `202`, la caméra passe `needs_setup` |
| Retirer la caméra | `DELETE /v1/cameras/{id}` → `204` ; ses séquences sont effacées du relais |

Pendant l'envoi, afficher « Envoi… » ; sur erreur, remettre l'ancienne valeur
(« La durée n'a pas été modifiée. Réessayez. »). `PATCH` applique les champs
dans l'ordre et s'arrête au premier échec : relire les réglages après une erreur.

### Appareils et notifications

| Besoin | Appel |
|---|---|
| Enregistrer le jeton APNs | `PUT /v1/devices/me/push {"apns_token":"<hexa>","sandbox":true}` |
| Couper les notifications | `DELETE /v1/devices/me/push` |
| Appareils appairés | `GET /v1/devices` |
| Retirer cet appareil | `DELETE /v1/devices/me` |
| Retirer un autre appareil (perdu, volé) | `DELETE /v1/devices/{device_id}` |

Un appareil ne peut retirer que lui-même et les appareils appairés **après**
lui (`403 not_allowed` sinon) : un appareil récent volé ne peut pas évincer le
propriétaire. Pour retirer un appareil plus ancien : `python -m relay revoke <id>`
sur le relais. Dans l'écran des appareils, n'offrir « Retirer » que sur les
lignes dont `can_unpair` est `true`.

Une notification ne contient ni image ni nom : seulement une clé de texte et
des identifiants.

La notification de détection part **dès la détection** (événement
`camera.detection`), sans attendre la fin de l'enregistrement : la séquence
n'existe pas encore, la notification ne porte donc pas de `clip_id`. Une seule
notification par détection : `clip.created` n'en envoie pas.

```json
{"aps":{"alert":{"loc-key":"PUSH_DETECTION_PERSON","loc-args":["128565198"]},
        "sound":"default","thread-id":"<camera_id>"},
 "eyesedge":{"kind":"camera.detection","camera_id":"…"}}
```

Clés à définir dans le catalogue de chaînes (FR et EN), avec `%@` = numéro de série :
`PUSH_DETECTION_PERSON`, `PUSH_DETECTION_ANIMAL`, `PUSH_DETECTION_MOTION`,
`PUSH_CAMERA_DISCONNECTED`, `PUSH_CAMERA_RECONNECTED`.

## 6. Événements (application ouverte)

```
GET /v1/events                    → {"events":[],"next":42}        premier appel : point de départ
GET /v1/events?after=42&wait=25   → attend jusqu'à 25 s, répond dès qu'il y a du neuf
```

Boucler en repassant `next` dans `after`. Régler le délai d'attente de la
requête à 35 s.

| `kind` | `payload` | À faire |
|---|---|---|
| `camera.detection` | `camera_id`, `serial`, `type`, `detected_at` | rien à l'écran : une détection vient d'avoir lieu, sa séquence suit par `clip.created`, sauf si l'enregistrement échoue ; une détection pendant un enregistrement en cours n'est pas annoncée ; c'est l'événement qui déclenche la notification |
| `clip.created` | `clip_id`, `camera_id`, `serial`, `type`, `started_at` | ajouter la ligne « Nouvelle », lancer le téléchargement |
| `clip.delivered` | `clip_id`, `camera_id` | un autre appareil l'a mise dans iCloud |
| `clip.deleted` | `clip_id`, `camera_id` | retirer la ligne |
| `camera.status` | `camera_id`, `serial`, `status` | mettre à jour le point d'état |
| `camera.settings` | `camera_id` | relire les réglages |
| `camera.siren` / `camera.light` | `camera_id`, `on` | mettre à jour le bouton |
| `camera.restarting` | `camera_id` | afficher « La caméra redémarre » |
| `camera.added` / `camera.removed` | `camera_id` | relire la liste |

Ignorer tout `kind` inconnu.

## 7. Déchiffrer une séquence

`GET /v1/clips/{id}` renvoie, pour l'appareil appelant :

```json
"sealed": {"algorithm":"ECDH-P256+HKDF-SHA256+AES-256-GCM",
           "ephemeral_key":"…","key_nonce":"…","wrapped_key":"…",
           "content_nonce":"…","thumbnail_nonce":"…"}
```

Tout est en base64. Les corps de `/content` et `/thumbnail` sont
`texte chiffré ‖ étiquette de 16 octets`.

```swift
import CryptoKit

// 1. Clé d'enveloppe
let ephemeral = try P256.KeyAgreement.PublicKey(x963Representation: ephemeralKey)
let shared = try agreementKey.sharedSecretFromKeyAgreement(with: ephemeral)
let kek = shared.hkdfDerivedSymmetricKey(
    using: SHA256.self,
    salt: ephemeralKey + agreementKey.publicKey.x963Representation,
    sharedInfo: Data("EyesEdge clip key v1".utf8),
    outputByteCount: 32)

// 2. Clé de contenu  (wrappedKey = 32 octets chiffrés + 16 octets d'étiquette)
let keyBox = try AES.GCM.SealedBox(
    nonce: AES.GCM.Nonce(data: keyNonce),
    ciphertext: wrappedKey.prefix(32), tag: wrappedKey.suffix(16))
let contentKey = SymmetricKey(data: try AES.GCM.open(
    keyBox, using: kek, authenticating: Data("\(clipID)|key|\(deviceID)".utf8)))

// 3. Vidéo  (même clé pour l'aperçu, avec thumbnailNonce et "\(clipID)|thumbnail")
let box = try AES.GCM.SealedBox(
    nonce: AES.GCM.Nonce(data: contentNonce),
    ciphertext: body.dropLast(16), tag: body.suffix(16))
let mp4 = try AES.GCM.open(box, using: contentKey,
                           authenticating: Data("\(clipID)|content".utf8))
```

- Résultat : un MP4 **fragmenté** (H.264 ou HEVC + AAC), un JPEG pour l'aperçu.
  `AVPlayer` le lit tel quel et il peut aller tel quel dans iCloud Drive.
- Avant « Copier dans Photos » ou un partage, le convertir en MP4 ordinaire
  avec `AVAssetExportSession` (préréglage `AVAssetExportPresetPassthrough`,
  sans réencodage) : certaines apps refusent le MP4 fragmenté.
- Toute erreur d'ouverture = fichier altéré ou mauvaise clé : ne rien afficher, réessayer le téléchargement.
- [`vecteurs-de-test.json`](vecteurs-de-test.json) contient des clés de test et
  le résultat attendu : écrire un test unitaire qui les déchiffre **avant** de
  brancher le réseau.

## 8. Erreurs et limites

Toujours `{"error":"<code>"}`.

| HTTP | Code | Conduite |
|---|---|---|
| 400 | `invalid_request` | bogue de l'app : champ manquant, en trop ou mal typé |
| 400 | `confirmation_mismatch`, `invalid_position`, `keys_must_differ` | corriger la saisie |
| 401 | `authentication_required` | refaire la connexion, rejouer une fois |
| 401 | `authentication_failed` | appareil retiré → appairage |
| 403 | `browser_requests_refused` | retirer l'en-tête `Origin` |
| 403 | `not_allowed` | retrait d'un appareil plus ancien : passer par le relais |
| 403 | `clip_not_sealed_for_device` | séquence antérieure à l'appairage : lire depuis iCloud |
| 404 | `camera_not_found`, `clip_not_found`, `live_session_not_found`, `position_not_found`, `no_snapshot`, `no_thumbnail`, `not_found` | rafraîchir la liste |
| 410 | `clip_media_gone` | lire depuis iCloud |
| 413 / 431 / 414 | `request_too_large`, `headers_too_large`, `url_too_long` | corps > 16 Ko, en-têtes > 8 Ko, adresse > 2 Ko |
| 421 | `unknown_host` | utiliser un `host` du QR code |
| 429 | `too_many_requests`, `too_many_live_sessions`, `too_many_stream_clients` | attendre `Retry-After` |
| 501 | `talk_not_supported`, `*_not_supported` | fonction absente de cette caméra |
| 502 | `command_failed` | « La commande n'a pas abouti » |
| 503 | `camera_offline` | « La caméra est déconnectée » |
| 503 | `cameras_unavailable` | le relais n'a pas encore joint le compte ; réessayer dans 10 s |
| 504 | `camera_timeout` | « La caméra ne répond pas » |
| 500 | `internal_error` | réessayer plus tard |

| Limite | Valeur |
|---|---|
| Requêtes par adresse | 600 / minute |
| Requêtes par appareil | 300 / minute |
| Commandes caméra par appareil | 60 / minute |
| Essais d'appairage | 5 / minute |
| Demandes de connexion | 30 / minute |
| Connexions simultanées par adresse | 16 |
| Délai pour envoyer une requête complète | 10 s |
| Stockage des séquences sur le relais | 2 Go, 30 jours |

Règles d'écriture des requêtes : champs inconnus refusés, `true`/`false` JSON
uniquement (pas `"true"`, pas `1`), `Content-Length` toujours présent (pas d'envoi
par morceaux), une seule `URLSession` réutilisée.

## 9. Ce que le relais ne fait pas (encore)

| Sujet | État | Conséquence pour l'app |
|---|---|---|
| Parler à travers la caméra | non réalisé | tuile « Parler » en « Indisponible » |
| Enrôler une caméra neuve ou remise à zéro | impossible par le relais | passer une fois par l'app du fabricant, puis `GET /v1/cameras/available` |
| Album (captures, enregistrements du direct) | hors relais | entièrement dans l'app + iCloud |
| Historique après `ack` | hors relais | lu depuis iCloud |
| Notifications | écrit, non essayé | demande la clé APNs du compte développeur |
| Positions mémorisées | réalisées par le pilotage local ; absentes en pilotage par le seul cloud | suivre `capabilities.positions` |
| Sirène, lumière, type de détection, Wi-Fi | n'existent que par le cloud du fabricant | `501 …_not_supported` si le relais tourne sans le cloud ; suivre `capabilities` |
| Sirène, avertissement, sirène automatique | écrits, pas encore essayés (bruit) | voir `CAHIER-DE-TESTS.md` |

## 10. Développer sans caméra

Le relais sait simuler deux caméras (`128565198` et `128565207`, comme la
maquette) : mire animée avec un son, réglages qui tiennent, Wi-Fi « Maison »,
détections à intervalle régulier.

```bash
RELAY_BACKEND=fake RELAY_ENV_FILE=none RELAY_FAKE_MOTION_INTERVAL=60 python -m relay serve
```

```bash
RELAY_BACKEND=fake RELAY_ENV_FILE=none python -m relay pair
```

Le mot de passe Wi-Fi `mauvais-mot-de-passe` fait échouer la connexion, tout
autre réussit. Ce mode sert à construire et tester tous les écrans.
