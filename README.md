# Fila

Application de bureau native **Python 3 / GTK4 / PyGObject** (sans libadwaita) pour **Kali Linux (Xfce / X11)** réunissant :

1. **Finder** : quatre vues (**icônes**, **liste**, **colonnes**, **galerie**) avec vignettes, **onglets**, **tags de couleur**, recherche récursive, tri et groupement, corbeille (remettre, vider), fenêtre d'informations, compression et extraction, duplication, alias, renommage par lot, annulation (`Ctrl+Z`), glisser-déposer, analyse de l'**espace disque et des doublons**, serveurs, Google Drive et branches Git.
2. **Quick Look** (coup d'œil) : aperçu asynchrone des **images**, **texte/code** (50 Ko max), **PDF** (`pdftoppm`), **audio/vidéo** (`Gtk.Video`), et fiche métadonnées pour les autres types. Suit la sélection du Finder en direct.
3. **Spotlight** : lanceur rapide flottant avec **index de tous les fichiers du PC**, anti-rebond, classement flou pondéré par la fréquence d'usage, sections par catégorie, **calculatrice AST sécurisée**, **conversions d'unités**, **applications récentes**, **ouverture par chemin** (`~/Documents/…`, `/etc/…`), **recherche Google avec suggestions** (le texte tapé est envoyé à Google ; à couper dans Réglages › Recherche), **extensions listées avec `>`** (presse-papiers, convertisseur par catégorie, calculatrice, dictionnaire, Google, terminal, actions système), **devises** (`100 $ en fcfa`), **définitions** (`def maison`), **aperçu** des fichiers (`Tab` ou `Ctrl+Y`), **actions système avec confirmation**, et **commandes `> …` confirmées explicitement**.

---

## Architecture

```text
kali-macos-suite/
├── main.py                  # Instance unique (HANDLES_COMMAND_LINE), cycle de vie & thème
├── finder_window.py         # Contrôleur du Finder : navigation, onglets, sélection, opérations
├── finder_views.py          # Vues icônes, liste, colonnes, galerie et panneau d'aperçu
├── finder_menus.py          # Barre des menus, bouton « … » et menu contextuel
├── finder_dialogs.py        # Infos, renommage par lot, réglages, confirmations
├── finder_integrations.py   # Git, serveurs et Google Drive dans le Finder
├── file_model.py            # FileItem (GObject), Gio async, tri/groupes, Favorites, Undo
├── file_extras.py           # Archives, alias, renommage par lot, permissions, recherche
├── file_tags.py             # Tags de couleur (attribut étendu user.xdg.tags)
├── trash_store.py           # Corbeille freedesktop : remettre, supprimer, vider
├── app_settings.py          # Réglages persistés (settings.json)
├── theme.py                 # Palette clair/sombre, verre (Liquid Glass), couleur d'accent, icônes
├── thumbnails.py            # Vignettes asynchrones (images, PDF, vidéos)
├── icons/                   # Dossiers et icônes de barre d'outils de l'application
├── file_ops.py              # Opérations fichiers sécurisées (anti-récursion, lexists, lots)
├── gio_location.py          # Abstractions Gio.File / URI (local + sftp:// + smb://)
├── git_integration.py       # Détection dépôt/branche et bascule via `git switch`, `git pull --ff-only`
├── git_history_window.py    # Fenêtre « Commits récents » (liste et détail d'un commit)
├── network_gvfs.py          # Connexion sftp:// / smb:// GVfs + trousseau + clé d'hôte
├── spotlight_extensions.py  # Extensions de Spotlight (touche >)
├── units.py                 # Conversions d'unités par catégorie
├── web_answers.py           # Taux de change et définitions de Spotlight
├── clipboard_history.py     # Historique du presse-papiers, en mémoire seulement
├── disk_usage.py            # Tailles des dossiers et recherche de doublons
├── disk_usage_window.py     # Fenêtre « Espace disque »
├── web_suggest.py           # Suggestions Google de Spotlight
├── app_icons.py             # Icônes d'applications converties en images hors de l'interface
├── gdrive_rclone.py         # Intégration Google Drive via rclone (OAuth personnel)
├── x11_window.py            # Placement de Spotlight en haut de l'écran sous X11 (python3-xlib)
├── quicklook.py             # Aperçu rapide asynchrone (image, texte, PDF, média)
├── spotlight_window.py      # Interface Spotlight (catégories, confirmations, erreurs)
├── file_index.py            # Index sur disque des noms de fichiers (SQLite, trigrammes)
├── file_indexer.py          # Service d'indexation en arrière-plan
├── fila-indexer.service     # Unité systemd utilisateur du service
├── spotlight_index.py       # Classement, fuzzy_score, UsageStore, convert_units
├── calculator.py            # Calculatrice AST sécurisée (virgule FR, round int, bornes)
├── style.css                # Feuille de style (couleurs nommées, définies par theme.py)
├── packaging/build-deb.sh   # Constructeur de paquet Debian (.deb)
├── .github/workflows/release.yml # Release automatique GitHub Actions
├── fila.desktop             # Lanceur (installé sous le nom org.kali.Fila.desktop)
├── install.sh               # Installation pour l'utilisateur, sans sudo
├── file_manager_service.py  # Ouverture depuis les autres applications (FileManager1)
├── app_paths.py             # Dossiers de réglages et de données
├── setup.sh                 # Installation des dépendances + lanceur utilisateur
├── requirements.txt         # Dépendances Python
└── tests/                   # Suite pytest (calculatrice, file_ops, URI, Git, Spotlight)
```

---

## Installation

```bash
chmod +x setup.sh main.py
./setup.sh
```

Paquets Debian/Kali installés par `setup.sh` :

- `python3`, `python3-gi`, `gir1.2-gtk-4.0`, `python3-send2trash`
- `poppler-utils` (optionnel, pour l'aperçu PDF dans Quick Look)
- `python3-pytest` (pour lancer la suite de tests)
- `git` (bouton branche + bascule `git switch`, `git pull` et commits récents dans la barre d'état)
- `gvfs-backends`, `gvfs-fuse` (montages `sftp://` / `smb://` et accès shell)
- `rclone`, `fuse3` (montage Google Drive avec client ID OAuth personnel)
- `ffmpeg` (optionnel, non installé par le script : vignettes des vidéos)
- `python3-xlib` (placement de Spotlight en haut de l'écran sous X11)

---

### Installer sans sudo

```bash
./install.sh               # application, icône et lanceur dans ~/.local
./install.sh --raccourcis  # et les raccourcis GNOME, avec Fila prêt dès l'ouverture de session
./install.sh --par-defaut  # et Fila comme gestionnaire de fichiers par défaut
```

`--par-defaut` fait ouvrir les dossiers dans Fila, y compris « Afficher dans le dossier » des navigateurs. Pour revenir à Nautilus :

```bash
gio mime inode/directory org.gnome.Nautilus.desktop
rm ~/.local/share/dbus-1/services/org.freedesktop.FileManager1.service
```

C'est une copie : relancez `./install.sh` après avoir modifié le code.

## Utilisation & instance unique

L'application utilise `Gio.ApplicationFlags.HANDLES_COMMAND_LINE` :

```bash
# Lancer Finder + Spotlight prêt en arrière-plan (fermer le Finder quitte l'app)
python3 main.py

# Garder l'app résidente même après fermeture du Finder
python3 main.py --resident

# Ouvrir ou mettre au premier plan le Finder sur un dossier précis
python3 main.py --finder --path ~/Documents

# Afficher / masquer Spotlight (bascule si l'instance tourne déjà)
python3 main.py --spotlight

# Se préparer en arrière-plan, sans ouvrir de fenêtre
python3 main.py --background

# Quitter proprement l'instance résidente
python3 main.py --quit
```

---

## Raccourcis clavier

### Finder & Quick Look

`Ctrl` remplace la touche `⌘` du Mac.

| Raccourci                            | Action                                                       |
| ------------------------------------ | ------------------------------------------------------------ |
| `Ctrl+1` / `2` / `3` / `4`           | Icônes / liste / colonnes / galerie                          |
| `Espace`                             | Coup d'œil (les flèches passent au fichier suivant)          |
| `Ctrl+T` / `Ctrl+W` / `Ctrl+Tab`     | Nouvel onglet / fermer / onglet suivant                      |
| `Alt+←` / `Alt+→`                    | Précédent / suivant                                          |
| `Ctrl+↑` ou `Retour arrière`         | Dossier parent                                               |
| `Entrée` ou `Ctrl+↓`                 | Ouvrir (`Entrée` peut renommer, voir Réglages)               |
| `←` / `→`                            | Changer de colonne (vue en colonnes)                         |
| `Ctrl+L` ou `Ctrl+Maj+G`             | Aller au dossier                                             |
| `Ctrl+K`                             | Se connecter à un serveur (aussi dans la barre latérale)                      |
| `Ctrl+F`                             | Rechercher                                                   |
| `Ctrl+I`                             | Lire les informations                                        |
| `Ctrl+D`                             | Dupliquer                                                    |
| `F2`                                 | Renommer (par lot si plusieurs éléments)                     |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V`       | Copier / couper / coller                                     |
| `Ctrl+Alt+C`                         | Copier le chemin                                             |
| `Ctrl+Z`                             | Annuler                                                      |
| `Suppr` ou `Ctrl+Retour arrière`     | Placer dans la corbeille                                     |
| `Ctrl+Maj+Retour arrière`            | Vider la corbeille (avec confirmation)                       |
| `Ctrl+Maj+N` / `Ctrl+Alt+N`          | Nouveau dossier / nouveau dossier avec la sélection          |
| `Ctrl+H` ou `Ctrl+Maj+.`             | Fichiers cachés                                              |
| `Ctrl+Alt+S` / `Ctrl+Maj+P`          | Barre latérale / panneau d'aperçu                            |
| `Ctrl+Maj+H` / `O` / `D` / `F`       | Dossier personnel / Documents / Bureau / Récents             |
| `Ctrl+,`                             | Réglages (apparence, accentuation, transparence, options)    |
| `Ctrl+Espace` / `Ctrl+Q`             | Spotlight / quitter                                          |

### À la souris (Spotlight)

Un clic sur un résultat fait la même chose qu'`Entrée` : il ouvre l'application ou le fichier, et entre dans un dossier. Les commandes et actions système demandent toujours une confirmation.

### Ouvrir un chemin (Spotlight)

Tapez un chemin : `~/Documents/`, `/etc/hosts`, `Documents/notes.txt` (relatif au dossier personnel) ou `file://…`. `Tab` complète le chemin, `Entrée` ouvre le dossier dans le Finder ou le fichier avec son application. Commencez un nom par `.` pour voir les fichiers cachés.

### Navigation dans les dossiers (Spotlight)

| Raccourci              | Action                                                                |
| ---------------------- | --------------------------------------------------------------------- |
| `Tab` / `→`            | Entrer dans le dossier sélectionné (`→` : curseur en fin de texte)    |
| `←` / `Retour arrière` | Remonter d'un niveau (champ vide)                                     |
| `Entrée`               | Entrer dans un dossier ; pendant la navigation, l'ouvrir (Finder)     |
| `Ctrl+Entrée`          | Ouvrir dans le Finder                                                 |
| `Échap`                | Quitter la navigation et revenir à la recherche, puis fermer Spotlight |

### Raccourcis globaux

**GNOME** : `./install.sh --raccourcis` règle `Alt+Espace` (Spotlight) et `Super+E` (Finder). `Alt+Espace` n'ouvre alors plus le menu de la fenêtre ; pour revenir en arrière, supprimez les deux raccourcis « Fila » dans **Paramètres** → **Clavier**, puis :

```bash
gsettings reset org.gnome.desktop.wm.keybindings activate-window-menu
```

Cette option lance aussi `fila --background` à l'ouverture de session, pour que Spotlight réponde dès le premier appui. Pour l'éviter, supprimez `~/.config/autostart/org.kali.Fila.desktop`.

**Xfce** : **Paramètres** → **Clavier** → **Raccourcis d'applications** → **Ajouter**, avec les commandes `fila --spotlight` et `fila --finder`. Pour une réponse immédiate dès le premier appui, ajoutez `fila --background` aux applications lancées au démarrage de la session.

---

## Limites connues GTK4 / X11 / Xfce (transparence & position Spotlight)

- **Positionnement exact** : GTK4 a supprimé `gtk_window_move()` (utilisé par GTK3). Sous X11, l'application place elle-même Spotlight vers le haut du moniteur actif grâce à `python3-xlib`. Sous Wayland, la fenêtre est agrandie par une zone transparente pour que la barre apparaisse à la même hauteur, si le bureau centre les nouvelles fenêtres (cas de GNOME). Sous X11 sans ce paquet, le placement est délégué au gestionnaire de fenêtres (sous Xfce : **Paramètres** → **Peaufinage des fenêtres** → onglet **Placement**).
- **Transparence & ombres** : les coins arrondis et l'ombre portée CSS de Spotlight nécessitent que le compositeur Xfwm4 soit activé (**Paramètres** → **Peaufinage des fenêtres** → onglet **Compositeur** → _Activer le compositeur d'affichage_). Sans compositeur, le fond autour des coins arrondis peut apparaître opaque.
- **Keep-above** : GTK4 ne fournit plus `set_keep_above()` en API portable ; le raccourci global appelle `present()` pour ramener Spotlight au premier plan.

---

## Indexation des fichiers

Un service démarre à l'ouverture de session et enregistre les **noms** de tous les fichiers (pas leur contenu) dans `~/.local/share/fila/index.db`. Spotlight et la recherche du Finder l'interrogent en quelques millisecondes.

- **Ordre** : Documents, Bureau, Téléchargements, Images, Musique et Vidéos, puis le reste du dossier personnel, les fichiers cachés, le système et les disques branchés. Le travail reprend où il s'était arrêté.
- **Discrétion** : priorité la plus basse, petites tranches séparées de pauses, ralenti sur batterie, si le PC est occupé ou si le processeur dépasse 70 °C.
- **Mises à jour** : en quelques secondes pour les dossiers non cachés du dossier personnel, dans la limite de 16 384 dossiers surveillés ; pour le reste, vérification toutes les 30 minutes (2 heures sur batterie).
- **Non indexés** : le contenu de `node_modules`, `.git`, `.cache`, `__pycache__` et des environnements Python, `/tmp`, les serveurs et Google Drive.

```bash
python3 ~/.local/lib/fila/file_indexer.py --status     # état (aussi dans les Réglages)
systemctl --user stop fila-indexer                     # arrêter jusqu'à la prochaine session
systemctl --user disable --now fila-indexer            # désactiver
```

## Connecter Google Drive

Cliquez sur **Google Drive** dans la barre latérale : tant qu'aucun compte n'est relié, Fila ouvre un guide en 7 étapes, avec des boutons vers les bonnes pages de Google, les commandes à copier et une aide en cas de problème. À la fin, **Vérifier et ouvrir mon Drive** affiche votre Drive dans le Finder.

Il faut `rclone`, `fuse3` et votre propre client OAuth : le client partagé de rclone cesse de fonctionner en 2026. Vos identifiants restent dans la configuration de rclone (`rclone config file` indique où).

## Limites du Finder

- Les tags demandent un système de fichiers avec attributs étendus (ext4, btrfs, xfs…). La liste d'un tag contient les éléments tagués ou déjà affichés par l'application.
- La corbeille affichée est celle du dossier personnel, pas celles des disques externes.
- Sur un serveur (`sftp://`, `smb://`), le Finder parcourt et ouvre les fichiers, sans les modifier.
- Les intitulés de groupe apparaissent en liste et en colonnes ; les vues icônes et galerie sont seulement ordonnées par groupe.

---

## Tests

```bash
python3 -m pytest -v
```
