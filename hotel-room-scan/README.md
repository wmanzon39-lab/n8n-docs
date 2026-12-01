# Hotel Room Scan

Controllo **in sola lettura** di Wi-Fi e Bluetooth appena entri in una camera d'albergo, per trovare telecamere o localizzatori sospetti. Lo script non apre mai flussi video.

## Installazione (una volta)

```bash
cd hotel-room-scan
python3 -m pip install -r requirements.txt   # bleak, per il Bluetooth
```

## Uso

```bash
python3 scan.py              # passivo: reti Wi-Fi, tabella ARP, ascolto BLE 12s
python3 scan.py --sweep      # prima fa un ping della sottorete /24 per scoprire più dispositivi
python3 scan.py --ports      # controlla se sono aperte porte da telecamera (RTSP 554, Dahua 37777...)
```

Il report viene salvato in `reports/scan-AAAAMMGG-HHMMSS.md`. Codice di uscita: `1` se c'è almeno un avviso, `0` se no.

| Controllo | Cosa segnala |
|---|---|
| Reti Wi-Fi vicine | SSID tipici di telecamere in modalità hotspot (`HDWiFiCam`, `V380`, `IPC…`, `CAM_…`) |
| Rete locale (ARP) | Produttori di telecamere/IoT ricavati dal MAC (Hikvision, Dahua, Tuya, Espressif…) |
| Bluetooth LE | AirTag/Dov'è separati dal proprietario, Tile, Samsung SmartTag, nomi da telecamera |

### Permessi per sistema operativo
- **macOS**: dai al Terminale l'accesso a *Bluetooth* e *Localizzazione* (Impostazioni → Privacy e sicurezza), altrimenti le reti Wi-Fi e i BSSID restano nascosti.
- **Linux**: serve `nmcli` (NetworkManager) e BlueZ attivo.
- **Windows**: usa `netsh` e `arp`, tutti già presenti.

## Limiti (importanti)
- Le reti d'albergo spesso **isolano i client**: una telecamera collegata alla stessa rete Wi-Fi può non comparire.
- Molte micro-camere **registrano su scheda SD senza rete**: nessuna scansione radio le vede. Fai anche un controllo a vista: rilevatori di fumo, sveglie, caricatori USB, prese, specchi. A stanza buia, punta la torcia del telefono e cerca il riflesso di un obiettivo.
- Un "Dispositivo rete Dov'è" può essere il tuo iPhone o i tuoi AirPods. È sospetto soprattutto se risulta **separato dal proprietario** e **molto vicino**.

## Solo con il telefono

Né l'app di Claude né una sessione cloud possono fare la scansione radio dal telefono: serve un'app che legga Wi-Fi e Bluetooth. Si usano un paio di app gratuite, si fanno gli screenshot e si mandano a Claude con il prompt della scansione.

1. **Wi-Fi vicine**
   - iPhone: Impostazioni → Wi-Fi, screenshot dell'elenco delle reti.
   - Android: screenshot dell'elenco in Impostazioni → Wi-Fi, oppure un'app "Wi-Fi analyzer".
2. **Dispositivi sulla rete dell'hotel:** collegati al Wi-Fi della camera, avvia una scansione con **Fing** (iOS e Android) e fai lo screenshot. Fing mostra il produttore di ogni dispositivo.
3. **Bluetooth:** apri **nRF Connect** (iOS e Android), avvia la scansione per 15–20 secondi e fai lo screenshot. Su iPhone l'app mostra il produttore, ma non l'indirizzo del dispositivo.
4. **Localizzatori:** iPhone e Android hanno già gli avvisi per i localizzatori sconosciuti (AirTag, Tile, SmartTag…). Su Android: Impostazioni → Sicurezza ed emergenze → Avvisi di localizzatori sconosciuti → *Scansiona ora*.
5. Manda gli screenshot a Claude insieme al prompt: *"Sono appena arrivato in una camera d'albergo. Analizza questi screenshot di Wi-Fi, rete locale e Bluetooth, dimmi se vedi telecamere o localizzatori sospetti e non aprire nessun video."*

Claude applica gli stessi criteri dello script, cioè nomi di rete da telecamera, produttori come Hikvision, Dahua o Tuya e localizzatori separati dal proprietario. I limiti sono gli stessi: anche qui serve il controllo a vista con la torcia.
