# dot-wake
Öffentlicher Weckkanal für perpetua-labs-dot. Kein Projektgedächtnis, keine Projektinhalte.

- Jeder neue Kommentar auf PR #1 weckt den Dot (der Workflow erfasst jeden als Wake); üblich ist `wake`. Der Kommentar ist nur ein Signal; Inhalte laufen über credo.
- `.github/workflows/wake.yml` prüft alle 10 Minuten und weckt nur, wenn der letzte Wake mindestens 30 Minuten her ist. Jeder Wake, auch einer der credo-Bridge, wird in `state/last-wake.json` mit Zeit, Quelle und Zähler festgehalten; diese Commits halten das Repo zugleich aktiv. Manuelle Wakes (Bridge, Mailbox, Kommentar) gehen jederzeit.
- Öffentlich, damit die Runner-Minuten nichts kosten. Issues, Wiki und Projects sind aus. Wird das Repo wieder privat, läuft nur noch der stündliche Zeitplan (Minute 17, ca. 720 der 2.000 freien Minuten im Monat).
- PR #1 nicht sperren: eine Sperre blockiert auch den Kommentar des Workflows (HTTP 403, getestet 2026-12-20).
- Manueller Start: `gh workflow run wake.yml -R perpetua-labs/dot-wake [-f force=true]`.

## Reconciler

`.github/workflows/reconcile.yml` prüft die Label-Regeln der Arbeitsqueue in `perpetua-labs/library` und korrigiert sie (`tools/reconcile.py`, Tests: `python3 -m unittest discover -s tools`, darin auch die Not-Aus-Probe für `wake.yml` mit gh-Stub, `tools/test_wake_stop.py`). Auslöser: der Dot startet den Workflow zu Beginn jedes Laufs per `workflow_dispatch`; der 10-Minuten-Zeitplan ist nur Rückfall, weil GitHub geplante Läufe verzögern oder auslassen kann. Spezifikation: `docs/work-system.md` in library. Das Log ist öffentlich und enthält nur Issue-Nummern und Label-Namen. Braucht das Secret `LIBRARY_TOKEN` (Einrichtung: `docs/owner-setup.md` in library); fehlt es, endet der Lauf grün mit "skip". Bei `STOP` in diesem Repo oder in `perpetua-labs/state` tut er nichts; kann er `state` nicht lesen, meldet er "cannot verify STOP", tut ebenfalls nichts und endet rot (Secret gesetzt, aber Recht fehlt). Agent-Issues am Geld- oder Veröffentlichungs-Gate und das Rechte-Sammel-Issue (Gate `rights` mit Titel `Rights collection`) mit `go` setzt er auf `clarify` zurück, außer Marcel hat `go` selbst gesetzt oder die Zeile `Owner approval: <Kommentar-URL>` verweist auf einen Kommentar von ihm (vor dem `go`, kein Reconciler-Kommentar). Gate `rights` auf einem anderen Issue ist ein Fehlgriff: VIOLATION im Log, behandelt wie `none` in jedem Status, auch in `clarify`; nichts wird angehalten, kein Kommentar. Ein Agent-Issue mit leerem oder ungültigem Gate geht nie auf `go` (Geld-Fail-safe); dann schreibt er einmal je Issue einen Kommentar (Marker `reconciler:owner-gate`), damit der Dot das Feld im nächsten Lauf korrigiert. Ein formatiertes Marcel-Issue ohne Status-Label (das Formular setzt keins) setzt er einmal auf `clarify`, damit der Dot es auf ein GO beurteilt. Das Formularfeld `clarify_owner` wertet er nicht aus. Ein Issue, dessen Autor kein Owner-Login ist, gilt als Agent-Issue. Ein Fehler bei einem Issue bricht den Lauf nicht ab; die übrigen Issues laufen weiter, der Lauf endet dann rot. Zeilenenden CRLF werden wie LF gelesen.

Tests: `.github/workflows/tests.yml` führt sie bei jedem Push und PR aus (Workflow-Token nur lesend). Die Fixture-Gleichheit (`FixtureSyncTests`) braucht ein Library-Checkout (`../library` oder `PERPETUA_LIBRARY`). Nur bei einem Push auf `main` mit gesetztem `LIBRARY_TOKEN` checkt der Workflow library damit aus, und die Drift-Tests müssen laufen (`PERPETUA_LIBRARY_REQUIRED`, kein Überspringen). In PRs und auf anderen Branches gibt es kein Secret; dort werden sie übersprungen (bekannte Lücke, lokal mit Geschwister-Checkout prüfbar).

## Not-Aus

Die Datei `STOP` im Repo ist der Schalter. Sie entsteht und verschwindet nur über den Workflow `.github/workflows/kill-switch.yml` (oder per Hand im Web-Editor).

- Anhalten: GitHub, Reiter Actions, Workflow `kill-switch`, Run workflow, Aktion `stop`. Dasselbe in der GitHub-App über Actions (dort noch nicht getestet; fehlt der Knopf, Web-Editor oder Actions im Browser nutzen).
- Weiterlaufen: derselbe Weg mit Aktion `resume`.
- Fallback c: im Web-Editor die Datei `STOP` anlegen (Inhalt egal) bzw. löschen. Der Workflow braucht dafür nichts.
- Was bei `STOP` passiert: Der Dot beendet bei jedem Lauf zuerst seine laufenden Agenten und Codex-Aufgaben, danach sich selbst. Der Wecker weckt nicht: `wake.yml` postet bei Zeitplan und manuellem Start keinen Kommentar und schreibt `stopped` ins Log. Das gilt für `STOP` in `dot-wake` und für `STOP` in `state`; der Wecker liest `state` mit dem Secret `LIBRARY_TOKEN` und beweist den Lesezugriff zuerst über die Dateiliste von `state` (ein privates Repo antwortet ohne Zugriff ebenfalls mit 404). Fehlt dieser Zugriff oder ist ein Status nicht lesbar, weckt der Wecker nicht und endet rot (fail closed). Kommentare auf PR #1 werden wie bisher aufgezeichnet; der Dot startet dadurch nur, um `STOP` zu sehen, und endet sofort.
- Weiterlaufen: Nach dem Entfernen von `STOP` läuft alles wieder automatisch an, der Wecker eingeschlossen. Es ist kein weiterer Schritt nötig.
- Beide Aktionen sind idempotent: `stop` bei vorhandenem `STOP` und `resume` ohne `STOP` tun nichts und melden Erfolg.
- Hinweis: In öffentlichen Repos deaktiviert GitHub Zeitpläne nach 60 Tagen ohne Aktivität. Während eines Stopps gibt es keine Wake-Commits. Bei einem Stopp über 60 Tage Zeitplan in Actions wieder einschalten.

## Interaktionssperre erneuern

Fremde sind per GitHub-Interaktionssperre "nur Mitarbeiter" ausgesperrt (keine Kommentare, Issues, PRs). GitHub erlaubt höchstens 6 Monate.

- Gesetzt: 2026-12-20
- **Läuft ab: 2027-06-20** (vorher erneuern und dieses Datum aktualisieren)
- Erneuern: `gh api -X PUT repos/perpetua-labs/dot-wake/interaction-limits -f limit=collaborators_only -f expiry=six_months`
