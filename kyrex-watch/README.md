# Kyrex Chat for Wear OS

Private preview for Galaxy Watch8. The watch uses its normal internet connection through a paired phone or Wi-Fi. It needs neither an LTE plan nor a Kyrex phone app. Use a locked watch, a trusted network and your own Kyrex server.

## Install a test build

1. Open the successful **Kyrex Watch** run for the commit you reviewed. Download **kyrex-watch-debug** from Artifacts while signed into GitHub. Extract the ZIP. Use the APK only on your own test watch.
2. Install [Android SDK Platform Tools](https://developer.android.com/tools/releases/platform-tools) on the computer. Put the APK in the extracted platform-tools folder and open PowerShell there.
3. Connect the computer and watch to the same private Wi-Fi. On the watch open Settings → About watch → Software information. Tap Software version repeatedly until developer mode is enabled. In Developer options enable ADB debugging and Wireless debugging. Tap **Pair new device**.
4. Replace the example addresses below. Enter the watch's pairing code at the ADB prompt. Use the separate connection port from the main Wireless debugging screen for the second and third commands.

```powershell
.\adb.exe pair 192.168.1.25:37123
.\adb.exe connect 192.168.1.25:39821
.\adb.exe -s 192.168.1.25:39821 install -r .\kyrex-watch-debug.apk
.\adb.exe disconnect 192.168.1.25:39821
```

5. Disable Wireless debugging and ADB debugging. See [Google's watch debugging guide](https://developer.android.com/training/wearables/get-started/debug-wifi) for connection issues. CI debug builds can have different signing keys. If an upgrade fails with a signature mismatch, revoke the previous watch in Connections, uninstall the watch app and install the new APK. This clears local pairing.

## Pair and talk

- Open Kyrex Chat on your computer. Under Connections → Voice select **Pair Galaxy Watch**. Older web builds can use **Pair voice phone** or **Generate compatibility code** instead. That device may be listed as Android phone. Generate a separate code for each device. A new code replaces an unused one.
- In Kyrex Chat on the watch enter the exact HTTPS origin shown in Connections and the case-sensitive Voice code within ten minutes. This is separate from the ADB pairing code. Never paste codes into chat or a terminal.
- Tap **Talk** and grant microphone permission. Tap Talk again if prompted. The watch asks before moving an existing listener. Moving it stops the other listener. Restart PC voice manually later. Voice access does not enable remote desktop control.
- Speak after Listening appears. With the speaker and follow-ups enabled the microphone reopens after playback. Say “stop listening” on your turn, tap Stop, or leave the app. Stop ends local listening and playback. Requests already submitted can still complete. Check Recent before repeating a request.
- **Type** sends one text request. **Recent** fetches up to four messages from the shared Voice conversation. It is not a complete inbox. Open full Chat for long replies.
- **Review approval** requests a fresh review from Kyrex for a single eligible pending task. Read the details before confirming. Leave it pending if unsure. Other approvals stay in full Chat.
- Long-press a tile and add Kyrex Chat from the tile picker. Tapping the tile opens the app without recording. If the watch face supports an app shortcut, select Kyrex Chat there.
- **Unlink** forgets the encrypted local credential. Revoke the device separately in Connections, especially if the watch is lost.

Version 0.2 uses Android speech recognition. Each Talk session reads the shared reply voice under Connections → Voice. A shared voice sends reply text through Kyrex to your selected provider and can incur speech charges. Device voice uses Android speech. If shared audio fails, read the reply on screen. The app never silently substitutes watch speech. Select Settings on the watch to turn the speaker or follow-ups off. Typed questions remain silent. Audio handling depends on the configured system services. A missing speech service or muted speaker may require Type. Kyrex chat uses existing account services and normal usage charges. No background microphone, continuous sync, push service or on-watch model is bundled. Nearby speech can be recognized as a command. Use Type in noisy or shared spaces.

## Validation

With JDK 17, Android SDK 35 and Gradle 8.11.1 run `gradle -p kyrex-watch testDebugUnitTest assembleDebug lintDebug` from the repository root. The build shares the Android Voice account client and excludes the phone wake assets.

On real hardware, check a typed question, Recent on the watch and full Chat on the phone. Try two spoken turns, then Stop during a reply. Confirm the mic stays off. Test the tile and cancel a listener transfer with PC voice running. Repeat on Bluetooth with watch Wi-Fi off, then on Wi-Fi without the phone. Check revoked pairing and offline errors. Use a harmless pending review and leave it pending.
