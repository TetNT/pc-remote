# PC Remote

Control your Windows PC from your phone over your home Wi-Fi. There's no app to install on the phone: scan a QR code from the tray icon and the remote opens in the phone's browser.

<p align="center">
  <img src="docs/pc-app.png" alt="PC Remote tray flyout on Windows" height="520">
  &nbsp;&nbsp;
  <img src="docs/phone.png" alt="PC Remote page on the phone" height="520">
</p>

<p align="center"><a href="https://buymeacoffee.com/appinbound"><img src="https://img.shields.io/badge/Buy%20me%20a%20coffee-support-FFDD00?logo=buymeacoffee&logoColor=black" alt="Buy me a coffee"></a></p>

## Features

- **Volume and media:** volume slider, mute, play/pause, previous and next.
- **Touchpad:** move, tap to click, two-finger scroll and right-click, drag.
- **Files and text, both ways:** send photos and files to the PC (saved in `Downloads\PC Remote`) once you accept them there, and copy text to the PC clipboard. From the PC, send text, files or pasted pictures to the phone, several at once, and download them there one by one or as a .zip.
- **Power:** sleep and shut down, with a cancel countdown.
- **Per-device permissions:** each phone has to be approved on the PC. You choose what it may do (media, mouse, files, power, managing other devices), and can block it at any time.
- **Tray app:** Windows 11-style flyout with an on/off switch, QR code, recent files and settings. It stops automatically after a period of inactivity and pauses on public networks.
- **7 languages:** English, German, French, Spanish, Dutch, Russian and Ukrainian, on both the PC and the phone.
- **Installer:** MSIX package suitable for the Microsoft Store, plus a portable build (see [packaging/README.md](packaging/README.md)).

## Running from source

Needs Windows 10/11 and Python 3.12.

```powershell
pip install -r requirements.txt
pythonw tray.py
```

Click the tray icon, scan the QR code with your phone, then approve the phone on the PC.

## Security heads-up

PC Remote is meant for a **trusted home network**. Please read this before using it anywhere else.

- **It uses plain HTTP, not HTTPS.** Anyone on the same Wi-Fi can see the traffic: which buttons you press, and the files and text you send.
- **Requests are signed.** Each phone gets its own key when it pairs. Every request is signed with that key (HMAC-SHA256) and can be used only once, so others on the network can't fake or replay commands. This prevents tampering, but nothing is encrypted.
- **The QR code is the key to pairing.** The link secret travels after `#` in the URL, so the browser never sends it over the network. Anyone who sees the QR code or link can still ask to pair, though, and only your approval on the PC lets them in. Make a new link in Settings if it has leaked.
- **Only approve phones you recognise.** Check that the device id shown on the PC matches the phone's screen. Give each phone only the permissions it needs; Power and "manage other devices" are off by default.
- **Public networks:** PC Remote pauses itself on networks Windows marks as public, unless you allow them in Settings. You can also restrict file and touchpad access to one network.
- **No cloud:** everything stays on your PC and local network. Nothing is sent to the developer or third parties.

## Support

If PC Remote is useful to you, you can [buy me a coffee](https://buymeacoffee.com/appinbound). Thank you!

## License

[MIT](LICENSE)
