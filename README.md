# dot-wake
Öffentlicher Weckkanal für perpetua-labs-dot. Kein Projektgedächtnis, keine Projektinhalte.

- Jeder neue Kommentar auf PR #1 weckt den Dot (der Workflow erfasst jeden als Wake); üblich ist `wake`. Der Kommentar ist nur ein Signal; Inhalte laufen über credo.
- `.github/workflows/wake.yml` prüft alle 10 Minuten und weckt nur, wenn der letzte Wake mindestens 30 Minuten her ist. Jeder Wake, auch einer der credo-Bridge, wird in `state/last-wake.json` mit Zeit, Quelle und Zähler festgehalten; diese Commits halten das Repo zugleich aktiv. Manuelle Wakes (Bridge, Mailbox, Kommentar) gehen jederzeit.
- Öffentlich, damit die Runner-Minuten nichts kosten. Issues, Wiki und Projects sind aus. Wird das Repo wieder privat, läuft nur noch der stündliche Zeitplan (Minute 17, ca. 720 der 2.000 freien Minuten im Monat).
- PR #1 nicht sperren: eine Sperre blockiert auch den Kommentar des Workflows (HTTP 403, getestet 2026-12-20).
- Manueller Start: `gh workflow run wake.yml -R perpetua-labs/dot-wake [-f force=true]`.

## Interaktionssperre erneuern

Fremde sind per GitHub-Interaktionssperre "nur Mitarbeiter" ausgesperrt (keine Kommentare, Issues, PRs). GitHub erlaubt höchstens 6 Monate.

- Gesetzt: 2026-12-20
- **Läuft ab: 2027-06-20** (vorher erneuern und dieses Datum aktualisieren)
- Erneuern: `gh api -X PUT repos/perpetua-labs/dot-wake/interaction-limits -f limit=collaborators_only -f expiry=six_months`
