# Kali macOS Suite

Application de bureau native **Python 3 / GTK4 / PyGObject** (sans libadwaita) pour **Kali Linux (Xfce / X11)** réunissant :

1. **Finder** : vues virtualisées **Miller Columns** (`Gtk.ListView`) et **Liste triable** (`Gtk.ColumnView`, sélection multiple, glisser-déposer), surveillance `Gio.FileMonitor`, favoris modifiables, barre de chemin éditable (`Ctrl+L`), fichiers cachés (`Ctrl+H`), annulation (`Ctrl+Z`), progression/annulation des copies, « Ouvrir avec… » et **Quick Look** (`Espace`).
2. **Quick Look** : aperçu asynchrone des **images**, **texte/code** (50 Ko max), **PDF** (`pdftoppm`), **audio/vidéo** (`Gtk.Video`), et fiche métadonnées pour les autres types. Suit la sélection du Finder en direct.
3. **Spotlight** : lanceur rapide flottant avec **index de fichiers en arrière-plan**, anti-rebond, classement flou pondéré par la fréquence d'usage, sections par catégorie, **calculatrice AST sécurisée**, **conversions d'unités**, **applications récentes**, **actions système avec confirmation**, et **commandes `>` confirmées explicitement**.

---

## Architecture

```text
kali-macos-suite/
├── main.py                  # Instance unique (HANDLES_COMMAND_LINE), cycle de vie & thème
├── finder_window.py         # Fenêtre Finder pilotée par Gio.SimpleAction
├── finder_views.py          # Vues virtualisées (MillerColumn, FileListView, Preview)
├── file_model.py            # FileItem (GObject), Gio async, FileMonitor, Favorites, Undo
├── file_ops.py              # Opérations fichiers sécurisées (anti-récursion, lexists, lots)
├── gio_location.py          # Abstractions Gio.File / URI (local + sftp:// + smb://)
├── git_integration.py       # Détection dépôt/branche et bascule via `git switch`
├── network_gvfs.py          # Connexion sftp:// / smb:// GVfs + trousseau + clé d'hôte
├── gdrive_rclone.py         # Intégration Google Drive via rclone (OAuth personnel)
├── x11_window.py            # Centrage tiers supérieur Spotlight sous X11 (python3-xlib)
├── quicklook.py             # Aperçu rapide asynchrone (image, texte, PDF, média)
├── spotlight_window.py      # Interface Spotlight (catégories, confirmations, erreurs)
├── spotlight_index.py       # Index fichiers, fuzzy_score, UsageStore, convert_units
├── calculator.py            # Calculatrice AST sécurisée (virgule FR, round int, bornes)
├── style.css                # Design system GTK4 clair/sombre (@define-color)
├── packaging/build-deb.sh   # Constructeur de paquet Debian (.deb)
├── .github/workflows/release.yml # Release automatique GitHub Actions
├── kali-macos-suite.desktop # Lanceur bureau Xfce/freedesk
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
- `git` (bouton branche + bascule `git switch` dans la barre d'état)
- `gvfs-backends`, `gvfs-fuse` (montages `sftp://` / `smb://` et accès shell)
- `rclone`, `fuse3` (montage Google Drive avec client ID OAuth personnel)
- `python3-xlib` (centrage de Spotlight dans le tiers supérieur sous X11)

---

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

# Quitter proprement l'instance résidente
python3 main.py --quit
```

---

## Raccourcis clavier

### Finder & Quick Look

| Raccourci                      | Action                                                        |
| ------------------------------ | ------------------------------------------------------------- |
| `Espace`                       | Ouvrir / fermer **Quick Look**                                |
| `↑` / `↓`                      | Naviguer (Quick Look suit la sélection si ouvert)             |
| `←` / `→`                      | Changer de colonne (vue Miller)                               |
| `Alt+←` / `Alt+→`              | Historique Précédent / Suivant                                |
| `Retour arrière`               | Dossier parent                                                |
| `Ctrl+L`                       | Barre de chemin éditable                                      |
| `Ctrl+H`                       | Afficher / masquer les fichiers cachés                        |
| `Ctrl+F`                       | Filtrer le dossier actif                                      |
| `Ctrl+Z`                       | Annuler la dernière action (renommage, création, déplacement) |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | Copier / Couper / Coller                                      |
| `Ctrl+Shift+N`                 | Nouveau dossier                                               |
| `F2`                           | Renommer                                                      |
| `Suppr`                        | Mettre à la corbeille                                         |
| `F5`                           | Actualiser                                                    |
| `Ctrl+Espace`                  | Basculer Spotlight                                            |
| `Ctrl+Q`                       | Quitter l'application                                         |

### Raccourci global Xfce (`Ctrl+Espace`) pour Spotlight

1. **Paramètres** → **Clavier** → **Raccourcis d'applications** → **Ajouter**.
2. Commande :
   ```bash
   python3 /chemin/vers/kali-macos-suite/main.py --spotlight
   ```
3. Touches : **`Ctrl+Espace`**.

---

## Limites connues GTK4 / X11 / Xfce (transparence & position Spotlight)

- **Positionnement exact** : GTK4 a supprimé `gtk_window_move()` (utilisé par GTK3). Le placement centré dans le tiers supérieur est donc délégué au gestionnaire de fenêtres (**Xfwm4**). Vous pouvez l'ajuster via **Paramètres** → **Peaufinage des fenêtres** → onglet **Placement** (ou une règle `wmctrl`/`devilspie2` ciblant le titre `Spotlight`).
- **Transparence & ombres** : les coins arrondis et l'ombre portée CSS de Spotlight nécessitent que le compositeur Xfwm4 soit activé (**Paramètres** → **Peaufinage des fenêtres** → onglet **Compositeur** → _Activer le compositeur d'affichage_). Sans compositeur, le fond autour des coins arrondis peut apparaître opaque.
- **Keep-above** : GTK4 ne fournit plus `set_keep_above()` en API portable ; le raccourci `Ctrl+Espace` appelle `present()` pour ramener Spotlight au premier plan.

---

## Tests

```bash
python3 -m pytest -v
```
