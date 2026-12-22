# Shelly Pro 3EM für Victron Venus OS · Version 1.0

Der Dienst liest einen Shelly Pro 3EM im Dreiphasenprofil über `/rpc/Shelly.GetStatus`. Er veröffentlicht Leistung, Spannung, Strom, Frequenz und Energie auf dem D-Bus. Die Vorlage ist für einen PV-Erzeuger mit Geräteinstanz 40 eingerichtet. L1, L2 und L3 bleiben aktiv. Eine Phase darf dauerhaft 0 W liefern und ihren bisherigen Energiezähler behalten.

**Testversion.** Zuerst mit `--check` prüfen. Dieser Aufruf liest einmal vom Shelly und schreibt weder auf den D-Bus noch in die Konfiguration. Die automatisierten Tests verwenden simulierte Antworten und einen nachgebildeten D-Bus.

## Vor dem ersten Start

Benötigt werden Python 3 mit `requests`, D-Bus, GLib und die Venus-OS-Bibliothek `velib_python` mit verzögerter Registrierung und gruppierten Änderungen. Die Bibliothek wird unter `/opt/victronenergy/dbus-systemcalc-py/ext/velib_python` gesucht. Der GX muss die lokale HTTP-Schnittstelle des Shelly erreichen können. Keine Cloud-Verbindung erforderlich.

Die folgenden Befehle holen den Testbranch in ein neues, temporäres Verzeichnis. Die laufende Installation bleibt dabei unverändert. Alle Blöcke in derselben Shell ausführen und bei Fehlern anhalten.

```sh
work=$(mktemp -d) &&
wget -O "$work/shelly.zip" https://github.com/GrayDeathNBG/dbus-shelly-pro-3em-smartmeter/archive/refs/heads/feature/watchdog.zip &&
unzip -q "$work/shelly.zip" -d "$work"
src="$work/dbus-shelly-pro-3em-smartmeter-feature-watchdog"
dir=/data/dbus-shelly-pro-3em-smartmeter
svcdir=/service/dbus-shelly-pro-3em-smartmeter
driver=dbus-shelly-3em-smartmeter.py
ls "$src/$driver"
```

## Neuinstallation auf einem Testgerät

Nur bei freiem Installationsverzeichnis und freier Geräteinstanz ausführen. Für ein bestehendes System den nächsten Abschnitt verwenden.

```sh
mkdir "$dir" &&
cp -R "$src/." "$dir/" &&
cd "$dir" &&
vi config.ini
```

In `[ONPREMISE]` den lokalen `Host` eintragen. Adresse ohne `http://` und ohne Pfad angeben. Falls die Anmeldung am Shelly aktiviert ist, Benutzer und Passwort lokal setzen. Zugangsdaten, bearbeitete Konfiguration und Zählerdateien privat halten.

| Einstellung in [DEFAULT] | Bedeutung |
| --- | --- |
| `Role = pvinverter` | Meldet PV-Erzeugung. `grid` ist für einen Netzzähler vorgesehen. |
| `DeviceInstance = 40` | Ergibt bei PV die Kennung `com.victronenergy.pvinverter.http_40`. Beim Umstieg die bisherige Instanz beibehalten. |
| `Position = 0` | 0 = AC-Eingang 1, 1 = AC-Ausgang, 2 = AC-Eingang 2. Die Position an den elektrischen Anschlusspunkt anpassen. Der alte Treiber meldete immer 0. |
| `InvertPower = false` | Beibehalten, wenn PV-Erzeugung positiv angezeigt wird. `true` kehrt das Leistungsvorzeichen um und tauscht beide Energierichtungen auf allen Phasen und in der Summe. |
| `LogLevel = INFO` | Zeigt Start, Ausfall und Wiederkehr. Mit dem alten Wert `ERROR` fehlen diese Meldungen. |
| `SignOfLifeLog = 0` | 0 deaktiviert periodische Statusmeldungen. Ein positiver Wert setzt das Intervall in Minuten. |

```sh
cd "$dir" &&
python3 "$driver" --verify-install &&
python3 "$driver" --check
```

Gerätekennung, Position, Vorzeichen bei Erzeugung und kWh-Zähler prüfen. Wenn die Vorschau stimmt, den Dienst starten.

```sh
cd "$dir" && sh ./install.sh
```

Das Installationsskript prüft die lokalen Abhängigkeiten ohne HTTP-Zugriff, verlinkt den Dienst unter `/service` und trägt das Installationsskript einmalig in `/data/rc.local` ein. Bei vorhandenem `exit` den angezeigten Aufruf vor dieser Zeile einfügen. Die Routine benötigt beim Booten keine Verbindung zum Zähler.

## Bestehende Installation prüfen und umstellen

Die bestehende `config.ini` behalten. Im alten Treiber wurde die Position fest auf 0 gesetzt. Jetzt gilt die Konfiguration. Vor dem Wechsel Rolle, Geräteinstanz, Position und Log-Level prüfen.

```sh
python3 "$src/$driver" --config "$dir/config.ini" --verify-install &&
python3 "$src/$driver" --config "$dir/config.ini" --check
```

### Gesamtzähler wählen

Die frühere Version addierte alle 500 ms einen berechneten Ertrag. Nach einem Prozessneustart begann der Gesamtzähler erneut bei null. Version 1.0 übernimmt `total_act` und `total_act_ret` aus `emdata:0` und rechnet Wh in kWh um. Die Phasenzähler stammen wie bisher direkt vom Shelly.

- **Absolute Hardwarezähler** sind die Vorgabe. Bei einem neuen Testgerät ist kein Abgleich erforderlich. Auf einem bisherigen System kann der Sprung auf den absoluten Stand die Statistik verfälschen, wenn sie den Gesamtzähler verwendet.
- **Bisherige Gesamtstände fortführen** ist einmalig vor dem Stoppen des alten Dienstes möglich. Der alte Dienst muss mit demselben Gerät verbunden sein. Nur bei ursprünglicher Polarität und plausiblen Werten ausführen. Die beiden Befehle unmittelbar vor dem Wechsel ausführen.

```sh
python3 "$src/$driver" --config "$dir/config.ini" --prepare-upgrade &&
python3 "$src/$driver" --config "$dir/config.ini" --check
```

Der Abgleich schreibt einmalig `energy-baseline.json` neben die bestehende Konfiguration. Die Vorschau zeigt die rohen Hardwarestände und die resultierenden D-Bus-Werte. Die beiden Gesamtwerte starten ungefähr beim alten Stand und steigen mit den Zuwächsen im Shelly. L1 bis L3 behalten die absoluten Zähler. Die Datei zusammen mit `config.ini` aufbewahren. Bei Zählertausch oder einem Reset der Hardwarezähler die Stände vor der weiteren Verwendung abgleichen. Bereits aufgezeichnete Lücken werden nicht rückwirkend korrigiert.

### Dienst austauschen

Erst nach erfolgreicher Vorschau und Entscheidung zum Zählerstand fortfahren. Für eine vorhandene Standardinstallation das alte Programm und die Startdateien sichern. Auf genügend freien Speicher achten. Das Backup enthält gegebenenfalls Zugangsdaten.

```sh
backup=$(mktemp -d /data/shelly-backup.XXXXXX) &&
cd "$dir" &&
cp -p "$driver" config.ini install.sh restart.sh uninstall.sh "$backup/" &&
cp -p service/run "$backup/run" &&
echo "$backup" &&
svc -d "$svcdir" &&
sleep 2 &&
svstat "$svcdir"
```

Erst fortfahren, wenn `svstat` den Dienst als `down` meldet und kein alter Shelly-Prozess mehr läuft. Nur die Programmdateien ersetzen.

```sh
cd "$dir" &&
cp "$src/$driver" "$src/install.sh" "$src/restart.sh" "$src/uninstall.sh" . &&
cp "$src/service/run" service/run &&
sh ./install.sh &&
svc -u "$svcdir"
```

Bei Bedarf in derselben Shell das alte Programm wiederherstellen. Der alte Treiber beginnt seine berechneten Gesamtzähler beim Neustart erneut bei null. Die alte Software ignoriert eine vorhandene Abgleichdatei.

```sh
svc -d "$svcdir" &&
sleep 2 &&
cd "$dir" &&
cp -p "$backup/$driver" "$backup/config.ini" "$backup/install.sh" "$backup/restart.sh" "$backup/uninstall.sh" . &&
cp -p "$backup/run" service/run &&
svc -u "$svcdir"
```

## Betrieb und Diagnose

```sh
svstat /service/dbus-shelly-pro-3em-smartmeter
tail -n 15 /var/log/dbus-shelly-pro-3em-smartmeter/current.log
name=com.victronenergy.pvinverter.http_40
for key in Mgmt/ProcessVersion Connected UpdateIndex Position Ac/Power Ac/Frequency \
           Ac/L1/Power Ac/L2/Power Ac/L3/Power Ac/Energy/Forward Ac/Energy/Reverse \
           Watchdog/DisconnectCount Watchdog/LastMeasurementTime Watchdog/LastOutageSeconds
do
    printf '%s = ' "$key"
    dbus -y "$name" "/$key" GetValue
done
```

Der HTTP-Thread fragt den Shelly nominell alle 500 ms ab. Ein vollständiger Datensatz aktualisiert die Messwerte gemeinsam. Gleiche Wattwerte bei fortschreitender Gerätebetriebszeit sind gültig. Eine identische Antwort mit identischer Betriebszeit zählt als Wiederholung. Der Watchdog kann keinen internen Messstillstand erkennen, wenn das Gerät weiterhin plausible Werte mit fortschreitender Betriebszeit meldet.

Nach fünf Sekunden ohne frische Messung wechselt `/Connected` auf 0. AC-Messwerte werden ungültig (auf der Konsole oft `[]`). Beim nächsten gültigen Datensatz folgen `/Connected = 1` und die Messwerte automatisch. Fehlende Frequenzwerte bleiben einzeln ungültig. `/Ac/Frequency` übernimmt die erste gültige Frequenz in der Reihenfolge L1, L2, L3.

| D-Bus-Pfad | Bedeutung |
| --- | --- |
| `/UpdateIndex` | Steigt mit gültigen Datensätzen und springt nach 255 auf 0. |
| `/Watchdog/DisconnectCount` | Ausfälle seit Prozessstart, jeweils einmal pro Unterbrechung nach dem ersten Empfang. |
| `/Watchdog/LastMeasurementTime` | Lokale Empfangszeit der letzten gültigen Antwort als Unix-Zeit in Sekunden. |
| `/Watchdog/LastOutageSeconds` | Dauer der letzten abgeschlossenen Offline-Phase ab Erkennung, ohne die fünf Sekunden Wartezeit. Anfangs leer. |

Das Log rotiert bei 200.000 Byte mit fünf Sicherungen. Mit `/data/dbus-shelly-pro-3em-smartmeter/restart.sh` den überwachten Dienst neu starten. `/data/dbus-shelly-pro-3em-smartmeter/uninstall.sh` entfernt den Dienst und seinen Autostarteintrag. Programm und Konfiguration bleiben erhalten.

## Tests und Herkunft

Im unveränderten Checkout mit Python 3 ausführen.

```sh
python3 -m unittest discover -s tests -v
```

Die Tests nutzen [synthetische Beispieldaten](docs/shelly3em-status-sample.json). Der Fork basiert auf [funkmaster86](https://github.com/funkmaster86/dbus-shelly-pro-3em-smartmeter) und [fabian-lauer](https://github.com/fabian-lauer/dbus-shelly-3em-smartmeter). Weitere Informationen bieten die Dokumentationen zu [Shelly EM](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EM/), [Shelly EMData](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EMData/) und [Victron D-Bus](https://github.com/victronenergy/venus/wiki/dbus).
