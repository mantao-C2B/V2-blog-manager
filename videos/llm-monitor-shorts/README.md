# Shorts LLM Monitor : « Les prompts de vos clients »

Dix shorts verticaux 9:16 (21 à 30 s + outro de 2,5 s) tirés de la vidéo horizontale de 5 min
« Les prompts de vos clients » (Drive `1g4fTmv2NNuzBtnvvGtf5Pdk8DWUdMD-n`, 3840 × 2160). Ils sont faits pour
YouTube Shorts, LinkedIn et Google Ads.

Chaque short a :

- un montage de passages choisis : l'accroche d'abord, puis le propos ;
- un cadrage 9:16 centré sur l'intervenant, plan par plan ;
- des sous-titres LLM Monitor avec les mots clés surlignés en vert ;
- un titre d'accroche les 3 premières secondes et un petit logo LLM Monitor ;
- l'outro court (`assets/outro-court.mp4`) ;
- une miniature (image floutée + titre) et un titre de publication.

La musique de fond est déjà dans la vidéo d'origine : rien n'est ajouté.

Tout est modifiable dans l'interface (`editor/`, publiée comme artefact claude.ai) : sous-titres (texte, mots
en vert, temps, position par glisser-déposer), plans (début, fin, ordre, zoom, cadrage gauche-droite),
titre d'accroche, logo, miniature, titre, style et outro. Elle enregistre automatiquement et exporte le MP4.

## Fabrication

```bash
# 1. source (ignorée par git) et transcription
mkdir -p ../_sources/llm-shorts-prompts && echo '*' > ../_sources/llm-shorts-prompts/.gitignore
curl -sS -L -o ../_sources/llm-shorts-prompts/raw.mp4 "https://drive.usercontent.google.com/download?id=<ID>&export=download&confirm=t"
ffmpeg -i ../_sources/llm-shorts-prompts/raw.mp4 -vn -ac 1 -ar 16000 tools/audio16k.wav
python3 tools/transcribe.py tools/audio16k.wav tools/transcript.json          # large-v3, ≈ 15 min
# 2. plans de caméra et position du visage (détecteur YuNet, OpenCV ≥ 4.8)
mkdir -p tools/models && curl -sSL -o tools/models/face_detection_yunet_2023mar.onnx \
  https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
python3 -I tools/track.py ../_sources/llm-shorts-prompts/raw.mp4 tools/track.json   # ≈ 3 min
# 3. shorts
python3 tools/shorts.py edits          # edits/sXX.json ; relire les lignes imprimées (mots verts entre crochets)
python3 tools/shorts.py footage        # assets/sXX.mp4 (rendu) + editor/media/sXX.mp4 (interface), ≈ 30 min
python3 tools/shorts.py render         # renders/*.mp4 (build + npx hyperframes render, short par short)
python3 tools/shorts.py editor         # editor/index.html, edits.json, fonts/, media/outro.mp4
```

Pour vérifier un short : `python3 tools/shorts.py build s03`, puis `npx hyperframes check` et
`npx hyperframes snapshot --at 0.6,8,15`. HyperFrames n'accepte qu'une composition racine à la fois :
`build` réécrit `index.html` pour le short demandé.

Les miniatures PNG se font avec le code de l'interface (Chrome + playwright-core) : servir `editor/`
(`python3 -m http.server 8770`), ouvrir `index.html#sXX`, puis `window.__shorts.thumbPNG()`.

Publication de l'interface (outil `publish_files`) : `index.html`, `edits.json`, `fonts/*.woff2` et `media/*.mp4`
depuis `editor/`, en plusieurs appels, avec une limite de 64 Mo par appel. Ensuite
`declare_capabilities {"db": {}, "user": {}, "downloads": true}`. Les montages modifiés sont enregistrés dans
`montage/sXX`.

## Réglages (`project.json`)

| Clé | Rôle |
| --- | --- |
| `shorts` | pour chaque short : `segments` (passages `[début, fin]` en secondes de la source, dans l'ordre de lecture), `hook` (titre d'accroche, `*mot*` = vert, `\n` = ligne), `title` (titre de publication), `thumb` (texte de la miniature) |
| `corrections` | `[temps, mot transcrit, correction]` : noms propres et erreurs de Whisper ; un 4e élément remplace le mot tel quel, ponctuation comprise |
| `keywords`, `bound`, `max_chars` | mots en vert, paires jamais séparées, longueur max d'une ligne |
| `caption_style`, `caption_size`, `caption_y` | style, taille et hauteur des sous-titres (0,755 : sous le menton sur les plans serrés, au-dessus de l'interface YouTube) |
| `footage` | 1440 × 1920 : 180 px de marge de chaque côté pour recadrer un plan dans l'interface |

## Ce qui est réglé (et pourquoi)

- **Centrage.** `track.py` repère les changements de plan (différence d'images) et le visage (YuNet, 6 images/s).
  Le recadrage est fixe par plan, centré sur la position médiane du visage ; il suit une rampe quand l'intervenant
  se déplace dans le plan. Les zooms se font autour du visage.
- **Raccords.** La source change souvent d'angle au début d'une phrase. Un éclat de moins de 0,4 s d'un autre angle
  au bord d'un passage est remplacé par une image figée du plan voisin, et le son continue.
- **Son.** La musique est dans la source, donc les pauses ne sont pas resserrées (elle sauterait). Entre deux
  passages non contigus, le son se croise sur 0,12 s. Fondu de 0,3 s avant l'outro, normalisation à −14 LUFS.
- **Sous-titres.** Corrections de transcription appliquées avant la découpe. La ponctuation française reste collée
  au mot (espace insécable avant ? ! : ;). Les guillemets de Whisper sont retirés.
- **Zones d'interface.** L'interface peut montrer les zones couvertes par YouTube (bas, colonne de droite, icônes
  du haut) et la découpe 4:5 du fil LinkedIn.
