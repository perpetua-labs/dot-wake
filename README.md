# dot-wake
Privater Weckkanal für perpetua-labs-dot. Kein Projektgedächtnis, keine Projektinhalte.

- Ein neuer Kommentar `wake` auf PR #1 weckt den Dot. Der Kommentar ist nur ein Signal; Inhalte laufen über credo.
- `.github/workflows/wake.yml` prüft stündlich (Minute 17) und weckt nur, wenn der letzte Wake mindestens 30 Minuten her ist. Jeder Wake, auch einer der credo-Bridge, wird in `state/last-wake.json` mit Zeit, Quelle und Zähler festgehalten; diese Commits halten das Repo zugleich aktiv.
- Das Repo bleibt privat: PR #1 zu sperren würde Fremde aussperren, aber auch den Kommentar des Workflows (HTTP 403, getestet 2026-12-20). Kosten: etwa 720 der 2.000 freien Runner-Minuten im Monat.
- Manueller Start: `gh workflow run wake.yml -R perpetua-labs/dot-wake [-f force=true]`.
