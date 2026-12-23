# Ambiance

Un lecteur de musique pour Windows avec un visuel d'ambiance qui danse sur la musique. Il lit tous les formats audio courants en pleine qualité.

- **Bit-perfect** : moteur natif WASAPI exclusif (décodage ffmpeg), sans rééchantillonnage, enchaînement sans blanc entre les morceaux.
- **Tous formats** : MP3, FLAC, WAV, Ogg, Opus, AAC, ALAC, APE, WavPack, WMA, AIFF, DSD (dsf, dff) et bien d'autres.
- Fermer la fenêtre laisse jouer la musique : l'appli reste près de l'horloge. Un mini lecteur tient dans un coin de l'écran.
- Visuel plein écran aux couleurs du fond d'écran, liste de lecture, aléatoire, répétition, pochettes et tags.
- Glissez des fichiers ou des dossiers sur la fenêtre pour les ajouter.

## Installer

Téléchargez `Ambiance.exe` dans la page **Releases**. Gardez `ffmpeg.exe` à côté (fourni dans la release).

## Lancer depuis le code

```
pip install pywebview mutagen imageio-ffmpeg sounddevice numpy pillow pycaw comtypes pystray
python app.py [fichiers ou dossiers]
```

Construire l'exe : `python build_exe.py` (PyInstaller).

Pilotage à distance : quand le lecteur est ouvert, `%LOCALAPPDATA%\Ambiance\instance.json` donne un port local. `POST /<jeton>/ctl {"cmd": "play|pause|next|prev|volume|now"}` le commande depuis un script.

## Licence

MIT, voir `LICENSE`. ffmpeg a sa propre licence (LGPL/GPL).
