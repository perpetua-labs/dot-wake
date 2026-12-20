# dot-wake
Weckkanal für perpetua-labs-dot. Kein Projektgedächtnis, keine Projektinhalte.

- Ein neuer Kommentar `wake` auf PR #1 weckt den Dot. Der Kommentar ist nur ein Signal; Inhalte laufen über credo.
- `.github/workflows/wake.yml` weckt automatisch, sobald der letzte Wake mindestens 30 Minuten her ist (Prüfung alle 10 Minuten). Jeder Wake, auch einer der credo-Bridge, wird in `state/last-wake.json` mit Zeit und Zähler festgehalten; diese Commits halten das Repo zugleich aktiv.
- Zeitplan und Kommentar-Erfassung laufen nur, solange das Repo öffentlich ist (kostenlose Runner). Ein manueller Start (`workflow_dispatch`, optional `force`) geht immer.
