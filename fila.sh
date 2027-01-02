#!/bin/sh
# Lanceur de Fila (@APP@ est remplacé à l'installation).
# Raccourcis globaux : si Fila tourne déjà, déclencher son action directement (environ 10 ms)
# au lieu de démarrer Python pour transmettre la commande (150 à 400 ms).
# gapplication transmet aussi le jeton d'activation, pour que la fenêtre prenne le focus.
case "$*" in
    --spotlight|--finder)
        gapplication action org.kali.Fila "${1#--}" 2>/dev/null && exit 0
        ;;
esac
exec python3 "@APP@/main.py" "$@"
