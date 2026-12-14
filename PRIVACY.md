# Datenschutzerklärung – untis-sync

Stand: 14. Dezember 2026

untis-sync ist ein privates Skript, das ausschließlich vom Entwickler selbst genutzt wird. Es läuft lokal auf dem eigenen Rechner.

## 1. Welche Daten werden verarbeitet?
- **WebUntis:** Stundenplan und Prüfungstermine des eigenen Kontos (Datum, Uhrzeit, Fach, Prüfungsart).
- **Google Kalender:** Das Skript legt einen eigenen Kalender („Stundenplan“) an und erstellt, ändert oder löscht darin nur Termine, die es selbst angelegt hat. Andere Kalender und Termine werden nicht verändert.

## 2. Wo werden die Daten gespeichert?
Die Zugangsdaten (WebUntis-Login in `config.json`, Google-OAuth-Token in `token.json`) liegen ausschließlich lokal auf dem Rechner des Nutzers. Es gibt keinen Server und keine Datenbank des Entwicklers.

## 3. Weitergabe
Es werden keine Daten an Dritte weitergegeben, verkauft oder für Werbung oder Analyse genutzt. Daten fließen nur zwischen WebUntis, dem lokalen Rechner und Google Kalender.

## 4. Nutzung von Google-Nutzerdaten
Die über die Google Calendar API erhaltenen Daten werden nur genutzt, um die Termine im eigenen Kalender „Stundenplan“ aktuell zu halten. Die Nutzung entspricht der [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), einschließlich der Anforderungen zur eingeschränkten Nutzung (Limited Use).

## 5. Widerruf und Löschung
- Der Google-Zugriff kann jederzeit unter https://myaccount.google.com/permissions widerrufen werden.
- Das Löschen von `token.json` und `config.json` entfernt alle gespeicherten Zugangsdaten lokal.
- Der Kalender „Stundenplan“ kann in Google Kalender jederzeit gelöscht werden.

## 6. Kontakt
GitHub: https://github.com/Mxchx09
