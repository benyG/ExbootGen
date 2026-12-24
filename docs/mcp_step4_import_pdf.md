# Étape 4 — Service MCP: import PDF local

Cette étape expose un endpoint MCP pour importer automatiquement des questions depuis des PDF locaux dans le domaine par défaut d’une certification (ou un module explicitement fourni).

## Endpoint

- `POST /pdf/api/mcp/import-local`
  - Entrée JSON:
    - `file_paths` (liste de chemins PDF). Si absent, la recherche automatique est utilisée.
    - `search_root` (optionnel) : répertoire de recherche des PDF pour `code_cert`.
    - `module_id` (optionnel) : cible directe.
    - `cert_id` (optionnel) : utilisé pour résoudre le `code_cert`.
    - `code_cert` (optionnel) : utilisé pour résoudre le domaine default.
  - Résolution du domaine :
    - si `module_id` est absent, l’endpoint cherche un module avec `modules.code_cert = code_cert`.
    - si `code_cert` est absent mais `cert_id` fourni, il est dérivé depuis `courses.code_cert_key` (fallback sur un `modules.code_cert`).
  - Import :
    - extraction PDF → détection des questions → contrôle → insertion en DB.
  - Retour : métriques globales + métriques par fichier.

## Contrôle avant insertion

Une question douteuse n'est pas insérée : elle est mise de côté. C'est le cas quand :

- le nombre de choix est anormal (moins de 2, plus de 6, ou autre que 2 pour un vrai/faux) ;
- une lettre manque ou revient deux fois dans la suite A, B, C… ;
- aucune bonne réponse n'est indiquée, ou elle désigne un choix qui n'existe pas ;
- l'énoncé est absent, ou la réponse est écrite avant les choix ;
- le texte contient « Answer: » ou une adresse web (sauf les adresses d'exemple, comme `example.com`) ;
- un choix est trop long pour la colonne `answers.text` (700 caractères, JSON compris).

La réponse contient `set_aside_questions` (le nombre) et `set_aside` : pour chaque question,
le début du texte, les raisons et `file`, le fichier de `uploads/set_aside/` qui la garde entière.
Pour la récupérer : ouvrir ce fichier, corriger la question, puis l'ajouter avec l'éditeur de questions.

## Recherche automatique via `code_cert`

- Si `file_paths` n’est pas fourni, l’endpoint cherche des PDF dont le nom commence par
  `{code_cert}_` (un underscore) dans `search_root` (ou `PDF_SEARCH_ROOT` par défaut).

## Contraintes de sécurité

- Les chemins relatifs sont résolus sous `PDF_SEARCH_ROOT`.
- Les chemins absolus sont acceptés uniquement s’ils existent.
- Les fichiers doivent être des PDF.

## Références code

- Endpoint MCP: `pdf_importer.py` (`/api/mcp/import-local`).
- Résolution du domaine default: `_fetch_default_module_id()`.
