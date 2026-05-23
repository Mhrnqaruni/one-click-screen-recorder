# One-Click Screen Recorder

A tiny Windows screen recorder that lives in your taskbar tray.

Run one Python file, click the green icon to start, click the red icon to stop, and your MP4 is saved automatically beside the script.

## Why Use This

- One command to launch: `python screen_recorder.py`
- One click to record, one click to save
- Stays open after saving so you can record again
- Captures your screen, system audio, and microphone
- Saves clean timestamped MP4 files
- Uses FFmpeg hardware encoding when available for lower CPU usage
- No heavy desktop app, no complicated setup, no editor window

## How It Works

When the app starts, it places a small tray icon in the Windows taskbar notification area:

- Green icon: ready, not recording
- Red icon: recording
- Green icon while saving: finalizing the video

Every recording is saved in the same folder as `screen_recorder.py` with a date/time filename, for example:

```text
2026-05-23_14-30-10.mp4
```

## Requirements

- Windows 10 or Windows 11
- Python 3.10 or newer
- FFmpeg installed and available in your `PATH`
- Speakers or headphones for system-audio loopback capture
- A microphone if you want voice capture

The script uses these Python packages for reliable Windows audio capture:

```text
soundcard
numpy
```

If they are missing, the script tries to install them automatically with pip. You can also install them yourself:

```powershell
pip install -r requirements.txt
```

## Install FFmpeg

Download FFmpeg from:

https://ffmpeg.org/download.html

After installing, make sure `ffmpeg.exe` is in your Windows `PATH`.

Check it with:

```powershell
ffmpeg -version
```

If FFmpeg is not in `PATH`, you can point the script directly to it:

```powershell
$env:FFMPEG_PATH="C:\ffmpeg\bin\ffmpeg.exe"
python screen_recorder.py
```

## Quick Start

Clone the repo:

```powershell
git clone https://github.com/Mhrnqaruni/one-click-screen-recorder.git
cd one-click-screen-recorder
```

Install optional Python requirements:

```powershell
pip install -r requirements.txt
```

Run:

```powershell
python screen_recorder.py
```

Then use the tray icon:

1. Click green to start recording.
2. Click red to stop and save.
3. Click green again to make another recording.

## Output Path

Videos are saved in the same folder as the Python file:

```text
one-click-screen-recorder/
  screen_recorder.py
  2026-05-23_14-30-10.mp4
```

This makes it easy to keep the script and its recordings together. MP4 files are ignored by git so recordings are not accidentally uploaded.

## Useful Commands

Check your environment:

```powershell
python screen_recorder.py --check
```

Make a short test recording:

```powershell
python screen_recorder.py --seconds 5
```

## Optional Settings

You can tune behavior with environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `SCREEN_RECORDER_FPS` | `30` | Recording frame rate |
| `SCREEN_RECORDER_MONITOR` | `0` | Monitor index for FFmpeg desktop capture |
| `SCREEN_RECORDER_QUALITY` | `18` | Video quality value. Lower is larger/better, higher is smaller/lighter |
| `SCREEN_RECORDER_AUDIO_BITRATE` | `256k` | AAC audio bitrate |
| `SCREEN_RECORDER_SYSTEM_GAIN` | `1.0` | System audio volume multiplier |
| `SCREEN_RECORDER_MIC_GAIN` | `1.0` | Microphone volume multiplier |
| `SCREEN_RECORDER_AUTO_INSTALL_AUDIO` | `1` | Set to `0` to disable automatic pip install |

Example:

```powershell
$env:SCREEN_RECORDER_FPS="60"
$env:SCREEN_RECORDER_QUALITY="16"
python screen_recorder.py
```

## Notes

- The app is Windows-only because it uses Windows tray APIs and Windows audio capture.
- System audio is captured through Windows WASAPI loopback using the `soundcard` package.
- Video capture uses FFmpeg. On modern FFmpeg builds, it prefers Desktop Duplication capture and hardware H.264 encoders when available.
- If GPU encoding is unavailable, the script falls back automatically.

## Troubleshooting

If recording does not start, run:

```powershell
python screen_recorder.py --check
```

If system audio is silent:

- Make sure audio is playing through your normal speakers/headphones.
- Check Windows privacy and microphone settings.
- Try closing other apps that have exclusive control of the audio device.

If FFmpeg is not found:

- Install FFmpeg.
- Add the FFmpeg `bin` folder to your `PATH`.
- Or set `FFMPEG_PATH` before running the script.

## License

MIT License. Use it, modify it, and share it.
