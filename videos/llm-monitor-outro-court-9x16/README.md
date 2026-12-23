# LLM Monitor — outro logo court (9:16, 2,5 s)

Version courte de l'outro `llm-monitor-summit/outro-logo-9x16` (6 s), pour les shorts et les pubs :
même chorégraphie compressée, logo complet à 1,2 s puis tenu jusqu'à 2,5 s. Fond blanc, 1080x1920,
effets sonores seuls (pas de musique, pas de carillon).

- `index.html` : composition HyperFrames (tracé du symbole, quart de tour, « LLM Monitor » qui monte, signature qui se met au point).
- `tools/sfx.sh` : reconstruit `assets/sfx.wav` (impact + whoosh, pop, whoosh court, whoosh inversé, clic), crête à -1,5 dBFS.
- Rendu : `npx hyperframes@0.8.181 render -o renders/LLM-Monitor_outro-court_2-5s_9x16_sfx.mp4`

Le rendu est copié dans `../_modele-montage-9x16/assets/outro-court.mp4` pour le modèle de montage.
