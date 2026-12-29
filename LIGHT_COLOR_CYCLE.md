# Contrôle direct des couleurs de lumière — Bullfrog A7 (2024) / Gecko `in.yt`

Documentation de la mécanique de sélection directe de couleur implémentée dans cette intégration (`v0.1.34-beta4`, basée sur `v0.1.34` officielle, branche `feature/light-color-cycle`) et des caractéristiques matérielles mesurées sur un spa **Bullfrog A7 2024** muni d'un pack **Gecko `in.yt`** + **`in.touch 2`**.

---

## 1. Contexte matériel

- **Pack spa :** Gecko `inYT 119 v65.0` (`SpaPack:v40.00 Config:82 Log:81`, `in.touch 2` `EN:70 v14.0 / CO:69 v11.0`).
- **Sortie lumière (`LI`) :** relais 12 V tout-ou-rien (`UdLi = "HI" / "OFF"`), sans module `in.mix 300` ni bus de données vers le contrôleur LED.
- **Protocole `geckolib` (`1.0.17`) :**
  - Les commandes `async_turn_on()` / `async_turn_off()` sur `LI` écrivent `UdLi` de façon **idempotente** (ce n'est pas un bouton bascule) et attendent l'ACK `PACKS` du spa avant de mettre à jour l'état local.
  - Latence aller-retour RF `in.touch 2` mesurée : **`~0,37 s`** par commande.
- **Note firmware (important) :**
  - Aucune mise à jour firmware utilisateur n'existe pour ajouter le contrôle RGB natif sur `in.yt` (limitation matérielle de câblage 2 fils).
  - Ne pas faire flasher le pack spa sans raison : `geckolib` (`SpaPackStruct.xml` v40.00) impose un plafond strict sans fallback à **`Config: 87 / Log: 83`** pour `in.yt` (ce spa est déjà à `Config: 82 / Log: 81`).
  - L'app cloud `in.touch 2` prend fin le **1er janvier 2028**, mais le contrôle **100 % local** via cette intégration (UDP port 10022) continuera de fonctionner indéfiniment (contrairement à `in.touch 3`, qui est cloud-only).

---

## 2. Séquence exacte des 12 modes (Bullfrog A7 2024)

Séquence validée en boucle complète sur le spa (mode #11 `Flash` inclut aussi les lumières extérieures) :

| Index | Nom par défaut dans HA | Comportement physique |
|---:|---|---|
| 0 | `Rouge` | Couleur fixe rouge |
| 1 | `Vert` | Couleur fixe vert |
| 2 | `Bleu` | Couleur fixe bleu |
| 3 | `Vert lime` | Couleur fixe jaune/vert (style cornichon) |
| 4 | `Cyan` | Couleur fixe cyan |
| 5 | `Jaune` | Couleur fixe jaune |
| 6 | `Mauve` | Couleur fixe mauve |
| 7 | `Blanc froid` | Couleur fixe blanc très froid / bleu très pâle |
| 8 | **`Carrousel`** *(point de reset matériel)* | Changement de couleurs sans dégradé |
| 9 | `Dégradé lent` | Transition dégradée lente |
| 10 | `Flash` | Clignotement (intérieur + extérieur) |
| 11 | `Dégradé rapide` | Transition dégradée rapide |

---

## 3. Comportement temporel mesuré du contrôleur LED (modèle à 3 zones)

Tests chronométrés directement dans Home Assistant Core sur le spa (durée `OFF` réelle entre `off` et `on` confirmés) :

| Durée `OFF` mesurée | Résultat observé sur le spa | Zone matérielle |
|---|---|---|
| `1,37 s`, `2,07 s`, `3,01 s` | Avance de **`+1` mode** (`Rouge → Vert`, `Flash → Dégradé rapide`) | **Zone 1 : Clic suivant (`+1`)** |
| `3,37 s`, `5,37 s` | Saute toujours sur **`Carrousel` (index 8)** *(vérifié depuis `Bleu` et depuis `Rouge`)* | **Zone 2 : Reset / Sync matériel** |
| `7,47 s`, `9,97 s`, `17,8 s` | Rallume sur la **même couleur** | **Zone 3 : Mémoire** |

### Seuils retenus dans l'intégration (avec marges de sécurité)

| Plage de durée `OFF` | Action de l'intégration |
|---|---|
| `< 0,2 s` | Ignoré (micro-rebond) |
| `0,2 s – 3,0 s` (`light_cycle_window`) | Avance l'index de **`+1`** |
| `3,0 s – 3,3 s` *(zone grise 1)* | Marque **`color out of sync`** par prudence |
| `3,3 s – 5,8 s` *(bande de reset)* | Positionne l'index sur **`Carrousel`** et efface `color out of sync` |
| `5,8 s – 7,4 s` *(zone grise 2)* | Marque **`color out of sync`** par prudence |
| `≥ 7,4 s` | Conserve la couleur mémorisée |

---

## 4. Fonctionnement dans Home Assistant

### Entités exposées

| Entité | Rôle |
|---|---|
| `light.spa_grave_light` | Lumière principale avec **Effets** (`effect_list` des 12 modes) pour choisir directement une couleur, état maintenu `on` sans clignotement UI durant une rotation, et attributs `tracked_color`, `color_index`, `color_sync_status`, `target_color`, `cycle_progress` (`→ Bleu…`) et `color_sync_warning`. |
| `select.spa_spa_grave_light_sync_color` *(Config)* | **Calibration manuelle** : indique à HA quelle couleur est réellement affichée **sans cliquer sur le spa** (efface `color out of sync`). |
| `button.spa_spa_grave_light_auto_resync_color` *(Config)* | **Auto-resync matériel** : exécute une coupure de `4,0 s` (~`4,37 s` réel) pour ramener physiquement le spa sur **`Carrousel`** et resynchroniser HA automatiquement. |
| `button.spa_spa_grave_light_next_color` | Avance d'exactement **+1 cran** (n'utilise jamais le raccourci reset). |
| `binary_sensor.spa_spa_grave_light_color_out_of_sync` *(Diagnostic)* | Passe à `on` (`problem`) si la position suivie est incertaine (commande non confirmée, coupure dans une zone grise, clic externe en cours de rotation, déconnexion ou redémarrage pendant une rotation). |

### Mécanismes clés

1. **Confirmation de chaque étape & réessais :**
   - Chaque `OFF` et `ON` attend la confirmation réelle du spa (timeout `1,3 s`, jusqu'à `2` réessais espacés de `0,2 s`).
   - La durée `OFF` **pire cas** (`confirmation ON − premier envoi OFF`) est vérifiée : si une latence réseau fait dépasser `light_cycle_window` (`2,5 s`), la rotation s'arrête immédiatement et lève `color out of sync`.
2. **Raccourci automatique via Reset `Carrousel` :**
   - Lorsque passer par un Reset matériel (`4,0 s` → `Carrousel`) économise plus de 2 clics par rapport à une rotation directe (ex. `Rouge → Carrousel` : 1 coupure au lieu de 8 clics ; `Rouge → Dégradé rapide` : 1 reset + 3 clics au lieu de 11), l'intégration choisit automatiquement le raccourci (plus rapide **et** resynchronise physiquement le contrôleur au passage).
3. **Auto-récupération en cas de décalage :**
   - Si `color out of sync` est actif et que tu demandes une couleur sur `light.spa_grave_light`, l'intégration exécute d'abord un Reset matériel (`4,0 s → Carrousel`), puis avance exactement jusqu'à la couleur demandée — plus besoin de recalibrer manuellement après une panne de courant ou un décalage.
4. **Suivi des clics manuels & persistance :**
   - Tout `OFF → ON` fait manuellement (dans HA ou sur le clavier du spa) met à jour la position suivie selon les 3 zones ci-dessus.
   - L'état (`current_color`, `current_index`, `sync_uncertain`, `sync_reason`) est persisté dans le stockage interne HA (`Store`, clé `gecko.light_colors.<entry_id>`) et survit aux redémarrages HA et reconnexions `in.touch 2`.
5. **Retargeting & annulation propres :**
   - Changer de couleur cible en cours de rotation redirige directement la boucle sans repartir de zéro.
   - Appeler `light.turn_off` en cours de rotation arrête immédiatement le cycle et laisse la lumière éteinte en conservant la dernière position confirmée.

---

## 5. Options configurables (Paramètres → Intégrations → Gecko → Configurer)

| Option | Clé | Défaut | Plage | Description |
|---|---|---:|---|---|
| Activer la sélection directe | `light_color_cycle_enabled` | `true` | bool | Active/désactive les effets de couleur et les entités associées |
| Séquence des couleurs | `light_color_sequence` | Les 12 modes Bullfrog A7 | ≥ 2 noms uniques | Liste ordonnée séparée par des virgules |
| Délai éteint par étape | `light_step_off_delay` | `0,6 s` | `0,2 – 5,0 s` | Temps confirmé `OFF` avant de rallumer (~`0,97 s` réel avec latence RF) |
| Délai allumé entre étapes | `light_step_on_delay` | `1,0 s` | `0,2 – 5,0 s` | Pause confirmée `ON` entre deux clics consécutifs (~`1,22 s` réel) |
| Timeout de confirmation | `light_command_timeout` | `1,3 s` | `1,0 – 15,0 s` | Attente max d'une confirmation du spa avant réessai |
| Fenêtre max clic `+1` | `light_cycle_window` | `3,0 s` | `0,5 – 15,0 s` | Au-delà, une coupure n'est plus considérée comme un `+1` fiable |
| Réessais max par commande | `light_max_retries` | `2` | `0 – 5` | Nombre de tentatives supplémentaires si une commande n'est pas confirmée |
| Activer le reset matériel | `light_reset_enabled` | `true` | bool | Active l'auto-resync, le raccourci `Carrousel` et le suivi 3 zones |
| Couleur de reset matériel | `light_reset_color` | `Carrousel` | Nom dans la séquence | Mode atteint après une coupure moyenne |
| Délai éteint de reset | `light_reset_off_delay` | `4,0 s` | `1,0 – 12,0 s` | Temps confirmé `OFF` pour déclencher le reset (~`4,37 s` réel) |

---

## 6. Utilisation & dépannage rapide

- **Choisir une couleur directement :**
  - Dans HA : appui long sur la carte **Lumière** (`light.spa_grave_light`) → menu **Effet** → choisir la couleur (ou appeler l'action `light.turn_on` avec `effect: "Jaune"`).
- **Si un décalage survient (`Light color out of sync = on`, ex. après coupure de courant) :**
  - **Automatique :** il suffit de choisir n'importe quelle couleur sur `light.spa_grave_light` (ou d'appuyer sur **`Light auto resync color`**) → le spa se recalera matériellement via `Carrousel`.
  - **Manuel sans cliquer :** sélectionner la couleur réellement affichée dans **`Light sync color`**.
- **Si des clics sautent occasionnellement (signal RF faible) :**
  - Augmenter légèrement `light_step_on_delay` (ex. `1,2 s`) dans **Configurer** (et vérifier `sensor.spa_grave_rf_signal`).
- **Référence code & tests :**
  - Logique : `custom_components/gecko/light_color.py`
  - Entités HA : `light.py`, `select.py`, `button.py`, `binary_sensor.py`, `spa_manager.py`, `config_flow.py`
  - Tests automatisés : `tests/test_light_color.py`, `tests/test_ha_platforms.py`, `tests/test_entities.py`
