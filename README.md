# Kali macOS Suite (MVP)

Application de bureau native **Python 3 / GTK4 / PyGObject** pour **Kali Linux (Xfce/Debian)** réunissant deux outils inspirés de macOS dans un projet modulaire :

1. **Finder** : gestionnaire de fichiers avec vue en colonnes (**Miller Columns**), vue liste, barre latérale de favoris, fil d'Ariane cliquable et **Quick Look** (`Espace`).
2. **Spotlight** : lanceur rapide flottant sans bordure avec recherche d'applications `.desktop`, calculatrice sécurisée (`ast`), recherche de fichiers locaux et exécution de commandes shell (`>`).

---

## Architecture du projet

```text
kali-macos-suite/
├── main.py              # Point d'entrée (--finder, --spotlight, ou les deux)
├── finder_window.py     # Fenêtre principale Finder (Colonnes / Liste)
├── spotlight_window.py  # Lanceur rapide flottant Spotlight
├── quicklook.py         # Aperçu rapide Quick Look (images, texte <= 50 Ko, métadonnées)
├── file_ops.py          # Opérations fichiers sécurisées et asynchrones
├── style.css            # Thème GTK4 épuré façon macOS (clair & sombre, accent #007AFF)
├── requirements.txt     # Dépendances Python
├── setup.sh             # Script d'installation Debian/Kali
└── README.md            # Documentation
```

---

## Installation

Exécutez le script fourni :

```bash
chmod +x setup.sh main.py
./setup.sh
```

Ou installez les paquets manuellement :

```bash
sudo apt update
sudo apt install python3 python3-gi gir1.2-gtk-4.0 python3-send2trash
```

> **Note** : si `python3-send2trash` n'est pas installé, `file_ops.py` bascule automatiquement vers `Gio.File.trash()` pour la mise à la corbeille.

---

## Lancement

```bash
# Lancer Finder + Spotlight prêt en arrière-plan (Ctrl+Espace dans le Finder)
python3 main.py

# Lancer uniquement le Finder (avec un dossier optionnel)
python3 main.py --finder
python3 main.py --finder --path ~/Documents

# Lancer uniquement le Spotlight
python3 main.py --spotlight
```

---

## Raccourcis clavier

### Finder & Quick Look
| Raccourci | Action |
|---|---|
| `Espace` | Ouvrir / fermer l'aperçu rapide **Quick Look** |
| `Échap` | Fermer Quick Look ou vider la recherche |
| `Entrée` / double-clic | Ouvrir un fichier (application par défaut) ou un dossier |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | Copier / Couper / Coller |
| `Ctrl+Shift+N` | Créer un nouveau dossier |
| `F2` | Renommer l'élément sélectionné |
| `Suppr` | Mettre à la corbeille |
| `Ctrl+F` | Rechercher dans le dossier actif |
| `Ctrl+Espace` | Ouvrir Spotlight |
| `F5` | Actualiser |

### Spotlight
| Entrée | Action |
|---|---|
| `firefox` | Recherche dans les applications installées (`.desktop`) |
| `254 * 18` ou `(100 + 50) / 3` | Calcul sécurisé via `ast` (`Entrée` copie le résultat) |
| `rapport` | Recherche rapide dans `~` (ignore `.git`, `.cache`, etc.) |
| `> nmap -sV localhost` | Exécute la commande dans `xfce4-terminal` |
| `↑` / `↓` | Naviguer dans les résultats |
| `Entrée` | Lancer / ouvrir / copier |
| `Échap` | Masquer Spotlight |

---

## Configurer le raccourci global Xfce (`Ctrl+Espace`) pour Spotlight

1. Ouvrez **Paramètres** → **Clavier** → onglet **Raccourcis d'applications**.
2. Cliquez sur **Ajouter**.
3. Saisissez la commande (adaptez le chemin absolu si nécessaire) :
   ```bash
   python3 /home/okcid/Documents/kali-deb/kali-macos-suite/main.py --spotlight
   ```
4. Validez et appuyez sur **`Ctrl+Espace`** lorsque Xfce vous demande la combinaison de touches.
5. Vous pouvez maintenant invoquer Spotlight depuis n'importe quel bureau Xfce.
