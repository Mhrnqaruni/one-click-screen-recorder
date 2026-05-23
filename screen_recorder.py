import ctypes
import importlib
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import warnings
from ctypes import wintypes
from datetime import datetime
from pathlib import Path


LRESULT = wintypes.LPARAM
HICON = getattr(wintypes, "HICON", wintypes.HANDLE)
HCURSOR = getattr(wintypes, "HCURSOR", wintypes.HANDLE)
HBRUSH = getattr(wintypes, "HBRUSH", wintypes.HANDLE)
HINSTANCE = getattr(wintypes, "HINSTANCE", wintypes.HANDLE)
HMODULE = getattr(wintypes, "HMODULE", wintypes.HANDLE)
APP_NAME = "Python Screen Recorder"
FPS = int(os.environ.get("SCREEN_RECORDER_FPS", "30"))
MONITOR_INDEX = int(os.environ.get("SCREEN_RECORDER_MONITOR", "0"))
QUALITY = int(os.environ.get("SCREEN_RECORDER_QUALITY", "18"))
AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_BITRATE = os.environ.get("SCREEN_RECORDER_AUDIO_BITRATE", "256k")
AUDIO_CHUNK_FRAMES = 2048
SYSTEM_GAIN = float(os.environ.get("SCREEN_RECORDER_SYSTEM_GAIN", "1.0"))
MIC_GAIN = float(os.environ.get("SCREEN_RECORDER_MIC_GAIN", "1.0"))
AUTO_INSTALL_AUDIO_PACKAGES = os.environ.get("SCREEN_RECORDER_AUTO_INSTALL_AUDIO", "1") != "0"


def log(message):
    print(message, flush=True)


def script_dir():
    return Path(__file__).resolve().parent


def timestamped_output_path():
    return script_dir() / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.mp4"


def run_capture(args, timeout=12):
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    try:
        completed = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            startupinfo=startupinfo,
        )
    except Exception as exc:
        return 1, str(exc)
    return completed.returncode, completed.stdout or ""


def require_windows():
    if os.name != "nt":
        raise RuntimeError("This recorder is written for Windows only.")


def require_ffmpeg():
    ffmpeg = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg was not found. Install FFmpeg and make sure ffmpeg.exe is in PATH, "
            "or set FFMPEG_PATH to ffmpeg.exe."
        )
    return ffmpeg


def ffmpeg_has_filter(ffmpeg, name):
    code, output = run_capture([ffmpeg, "-hide_banner", "-filters"], timeout=20)
    return code == 0 and re.search(rf"\b{name}\b", output) is not None


def available_encoders(ffmpeg):
    code, output = run_capture([ffmpeg, "-hide_banner", "-encoders"], timeout=20)
    if code != 0:
        return set()
    return set(re.findall(r"\b(h264_nvenc|h264_qsv|h264_amf|libx264)\b", output))


def list_dshow_audio_devices(ffmpeg):
    code, output = run_capture(
        [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        timeout=15,
    )
    devices = []
    for line in output.splitlines():
        match = re.search(r'\]\s+"(.+?)"\s+\(audio\)', line)
        if match:
            devices.append(match.group(1))
    return devices


def dshow_quote_device(name):
    return f"audio={name}"


def choose_dshow_devices(devices):
    system_keywords = (
        "stereo mix",
        "what u hear",
        "wave out mix",
        "rec. playback",
        "loopback",
        "virtual-audio-capturer",
        "cable output",
        "voicemeeter output",
        "speaker output",
    )
    mic_keywords = ("microphone", "mic", "headset")

    system = None
    microphone = None
    for device in devices:
        lowered = device.lower()
        if system is None and any(keyword in lowered for keyword in system_keywords):
            system = device

    for device in devices:
        lowered = device.lower()
        if device == system:
            continue
        if microphone is None and any(keyword in lowered for keyword in mic_keywords):
            microphone = device

    if microphone is None:
        for device in devices:
            if device != system:
                microphone = device
                break

    return system, microphone


def import_audio_modules():
    try:
        return importlib.import_module("soundcard"), importlib.import_module("numpy")
    except ImportError:
        if not AUTO_INSTALL_AUDIO_PACKAGES:
            raise

    log("Installing audio packages for Windows system-audio loopback: soundcard numpy")
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--user",
            "--disable-pip-version-check",
            "soundcard",
            "numpy",
        ]
    )
    importlib.invalidate_caches()
    return importlib.import_module("soundcard"), importlib.import_module("numpy")


def find_soundcard_devices(sc):
    default_speaker = None
    system_loopback = None
    microphone = None

    try:
        default_speaker = sc.default_speaker()
    except Exception:
        default_speaker = None

    loopbacks = []
    try:
        loopbacks = [
            mic
            for mic in sc.all_microphones(include_loopback=True)
            if getattr(mic, "isloopback", False)
        ]
    except Exception:
        loopbacks = []

    if default_speaker is not None:
        try:
            candidate = sc.get_microphone(default_speaker.name, include_loopback=True)
            if getattr(candidate, "isloopback", False):
                system_loopback = candidate
        except Exception:
            system_loopback = None

    if system_loopback is None and default_speaker is not None:
        speaker_name = default_speaker.name.lower()
        for candidate in loopbacks:
            name = candidate.name.lower()
            if speaker_name in name or name in speaker_name:
                system_loopback = candidate
                break

    if system_loopback is None and loopbacks:
        system_loopback = loopbacks[0]

    try:
        candidate = sc.default_microphone()
        if not getattr(candidate, "isloopback", False):
            microphone = candidate
    except Exception:
        microphone = None

    if microphone is None:
        try:
            for candidate in sc.all_microphones(include_loopback=False):
                if not getattr(candidate, "isloopback", False):
                    microphone = candidate
                    break
        except Exception:
            microphone = None

    return system_loopback, microphone


class SoundcardAudioFeeder:
    def __init__(self, server_socket):
        self.server_socket = server_socket
        self.conn = None
        self.thread = None
        self.stop_event = threading.Event()
        self.error_queue = queue.Queue()
        self.active = False
        self.system_name = None
        self.microphone_name = None

    def start(self):
        sc, np = import_audio_modules()
        system_loopback, microphone = find_soundcard_devices(sc)
        if system_loopback is None and microphone is None:
            raise RuntimeError("No usable Windows audio devices found through soundcard.")

        self.system_name = getattr(system_loopback, "name", None)
        self.microphone_name = getattr(microphone, "name", None)
        self.thread = threading.Thread(
            target=self._run,
            args=(sc, np, system_loopback, microphone),
            name="audio-feeder",
            daemon=True,
        )
        self.thread.start()
        self.active = True

    def stop(self):
        self.stop_event.set()
        self._close_socket(self.conn)
        self._close_socket(self.server_socket)
        if self.thread is not None:
            self.thread.join(timeout=8)

    def _close_socket(self, sock):
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

    def _to_stereo(self, np, data, frames):
        if data is None:
            return np.zeros((frames, AUDIO_CHANNELS), dtype=np.float32)
        data = np.asarray(data, dtype=np.float32)
        if data.ndim == 1:
            data = data.reshape((-1, 1))
        if data.shape[0] < frames:
            pad = np.zeros((frames - data.shape[0], data.shape[1]), dtype=np.float32)
            data = np.vstack((data, pad))
        elif data.shape[0] > frames:
            data = data[:frames]
        if data.shape[1] == 1:
            data = np.repeat(data, AUDIO_CHANNELS, axis=1)
        elif data.shape[1] > AUDIO_CHANNELS:
            data = data[:, :AUDIO_CHANNELS]
        return data

    def _run(self, sc, np, system_loopback, microphone):
        recorders = []
        try:
            warnings.filterwarnings("ignore", message="data discontinuity in recording")
            self.server_socket.settimeout(0.5)
            while not self.stop_event.is_set():
                try:
                    self.conn, _addr = self.server_socket.accept()
                    break
                except socket.timeout:
                    continue
            if self.stop_event.is_set() or self.conn is None:
                return

            system_recorder = None
            mic_recorder = None

            if system_loopback is not None:
                system_recorder = system_loopback.recorder(
                    samplerate=AUDIO_RATE,
                    channels=AUDIO_CHANNELS,
                    blocksize=AUDIO_CHUNK_FRAMES,
                )
                system_recorder.__enter__()
                recorders.append(system_recorder)

            if microphone is not None:
                mic_recorder = microphone.recorder(
                    samplerate=AUDIO_RATE,
                    channels=AUDIO_CHANNELS,
                    blocksize=AUDIO_CHUNK_FRAMES,
                )
                mic_recorder.__enter__()
                recorders.append(mic_recorder)

            silence = np.zeros((AUDIO_CHUNK_FRAMES, AUDIO_CHANNELS), dtype=np.float32)
            while not self.stop_event.is_set():
                system_audio = silence
                mic_audio = silence

                if system_recorder is not None:
                    system_audio = self._to_stereo(
                        np, system_recorder.record(numframes=AUDIO_CHUNK_FRAMES), AUDIO_CHUNK_FRAMES
                    )
                if mic_recorder is not None:
                    mic_audio = self._to_stereo(
                        np, mic_recorder.record(numframes=AUDIO_CHUNK_FRAMES), AUDIO_CHUNK_FRAMES
                    )

                mixed = (system_audio * SYSTEM_GAIN) + (mic_audio * MIC_GAIN)
                np.clip(mixed, -1.0, 1.0, out=mixed)
                pcm = (mixed * 32767.0).astype("<i2", copy=False).tobytes()
                self.conn.sendall(pcm)

        except (BrokenPipeError, ConnectionError, OSError):
            pass
        except Exception as exc:
            self.error_queue.put(exc)
        finally:
            for recorder in reversed(recorders):
                try:
                    recorder.__exit__(None, None, None)
                except Exception:
                    pass
            self._close_socket(self.conn)
            self._close_socket(self.server_socket)


def encoder_candidates(encoders):
    candidates = []
    if "h264_nvenc" in encoders:
        candidates.append(
            (
                "NVIDIA NVENC",
                ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(QUALITY), "-b:v", "0"],
            )
        )
    if "h264_qsv" in encoders:
        candidates.append(
            (
                "Intel Quick Sync",
                ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", str(QUALITY)],
            )
        )
    if "h264_amf" in encoders:
        candidates.append(
            (
                "AMD AMF",
                ["-c:v", "h264_amf", "-quality", "quality", "-qp_i", str(QUALITY), "-qp_p", str(QUALITY)],
            )
        )
    candidates.append(("x264 CPU", ["-c:v", "libx264", "-preset", "ultrafast", "-crf", str(QUALITY)]))
    return candidates


class FFmpegRecorder:
    def __init__(self, ffmpeg):
        self.ffmpeg = ffmpeg
        self.proc = None
        self.audio_feeder = None
        self.output_path = timestamped_output_path()
        self.temp_path = self.output_path.with_suffix(".recording.mp4")
        self.log_file = None
        self.log_path = self.output_path.with_suffix(".ffmpeg.log")
        self.audio_server = None
        self.audio_port = None
        self.audio_mode = "none"
        self.encoder_name = None
        self.stopping = False
        self.ddagrab = ffmpeg_has_filter(ffmpeg, "ddagrab")

    def start(self):
        encoders = available_encoders(self.ffmpeg)
        use_python_audio = False
        try:
            import_audio_modules()
            use_python_audio = True
        except Exception as exc:
            log(f"Python WASAPI audio is unavailable: {exc}")

        if use_python_audio:
            self.audio_mode = "python"
            log("Audio mode: Windows WASAPI loopback + microphone through Python.")
        else:
            self.audio_mode = "dshow"
            log("Audio mode: FFmpeg DirectShow fallback.")

        failures = []
        for encoder_name, encoder_args in encoder_candidates(encoders):
            if self.audio_mode == "python":
                self._prepare_audio_server()
            self.encoder_name = encoder_name
            cmd = self._build_command(encoder_args)
            log(f"Starting recording with {encoder_name}...")
            self.log_file = open(self.log_path, "wb")
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=self.log_file,
                text=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

            try:
                if self.audio_mode == "python":
                    self.audio_feeder = SoundcardAudioFeeder(self.audio_server)
                    self.audio_feeder.start()
                    if self.audio_feeder.system_name:
                        log(f"System audio: {self.audio_feeder.system_name}")
                    else:
                        log("System audio: not found")
                    if self.audio_feeder.microphone_name:
                        log(f"Microphone: {self.audio_feeder.microphone_name}")
                    else:
                        log("Microphone: not found")

                time.sleep(2.0)
                if self.audio_feeder is not None and not self.audio_feeder.error_queue.empty():
                    raise self.audio_feeder.error_queue.get()
                if self.proc.poll() is None:
                    log(f"Recording started: {self.output_path.name}")
                    return

                stderr = self._read_stderr()
                failures.append((encoder_name, stderr))
            except Exception as exc:
                failures.append((encoder_name, str(exc)))
                self._kill_process()

            if self.audio_feeder is not None:
                self.audio_feeder.stop()
                self.audio_feeder = None
            self._close_audio_server()
            self._close_log_file()
            self._cleanup_temp()

        message = "Could not start recording."
        if failures:
            message += "\n\n" + "\n\n".join(f"{name} failed:\n{text[-1200:]}" for name, text in failures)
        raise RuntimeError(message)

    def _video_input_args(self):
        if self.ddagrab:
            source = f"ddagrab=framerate={FPS}:draw_mouse=1:output_idx={MONITOR_INDEX}"
            return ["-thread_queue_size", "1024", "-f", "lavfi", "-i", source], True
        return [
            "-thread_queue_size",
            "1024",
            "-f",
            "gdigrab",
            "-framerate",
            str(FPS),
            "-draw_mouse",
            "1",
            "-i",
            "desktop",
        ], False

    def _dshow_audio_input_args(self):
        devices = list_dshow_audio_devices(self.ffmpeg)
        system_device, mic_device = choose_dshow_devices(devices)
        inputs = []
        labels = []

        if system_device:
            log(f"DirectShow system-audio device: {system_device}")
            inputs.extend(["-thread_queue_size", "1024", "-f", "dshow", "-i", dshow_quote_device(system_device)])
            labels.append("system")
        else:
            log("DirectShow system-audio device not found. Enable Stereo Mix or install a loopback device if needed.")

        if mic_device:
            log(f"DirectShow microphone device: {mic_device}")
            inputs.extend(["-thread_queue_size", "1024", "-f", "dshow", "-i", dshow_quote_device(mic_device)])
            labels.append("mic")
        else:
            log("DirectShow microphone device not found.")

        return inputs, labels

    def _prepare_audio_server(self):
        self._close_audio_server()
        self.audio_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.audio_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.audio_server.bind(("127.0.0.1", 0))
        self.audio_server.listen(1)
        self.audio_port = self.audio_server.getsockname()[1]

    def _close_audio_server(self):
        if self.audio_server is not None:
            try:
                self.audio_server.close()
            except Exception:
                pass
        self.audio_server = None
        self.audio_port = None

    def _build_command(self, encoder_args):
        video_input, video_needs_download = self._video_input_args()
        cmd = [
            self.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            *video_input,
        ]

        audio_inputs = 0
        if self.audio_mode == "python":
            audio_url = f"tcp://127.0.0.1:{self.audio_port}"
            cmd.extend(["-thread_queue_size", "1024", "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", audio_url])
            audio_inputs = 1
        elif self.audio_mode == "dshow":
            dshow_args, _labels = self._dshow_audio_input_args()
            cmd.extend(dshow_args)
            audio_inputs = len(_labels)

        filter_parts = []
        map_args = []

        if video_needs_download:
            filter_parts.append("[0:v]hwdownload,format=bgra[v]")
            map_args.extend(["-map", "[v]"])
        else:
            map_args.extend(["-map", "0:v"])

        if audio_inputs == 1:
            first_audio_index = 1
            filter_parts.append(f"[{first_audio_index}:a]aresample=async=1:first_pts=0[a]")
            map_args.extend(["-map", "[a]"])
        elif audio_inputs > 1:
            first_audio_index = 1
            audio_labels = []
            for offset in range(audio_inputs):
                in_idx = first_audio_index + offset
                label = f"a{offset}"
                filter_parts.append(f"[{in_idx}:a]aresample=async=1:first_pts=0[{label}]")
                audio_labels.append(f"[{label}]")
            filter_parts.append(
                "".join(audio_labels)
                + f"amix=inputs={audio_inputs}:duration=longest:dropout_transition=0:normalize=0[a]"
            )
            map_args.extend(["-map", "[a]"])
        else:
            map_args.append("-an")

        if filter_parts:
            cmd.extend(["-filter_complex", ";".join(filter_parts)])

        cmd.extend(map_args)
        cmd.extend(encoder_args)
        cmd.extend(
            [
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                AUDIO_BITRATE,
                "-ar",
                str(AUDIO_RATE),
                "-ac",
                "2",
                "-movflags",
                "+faststart",
            ]
        )
        cmd.append(str(self.temp_path))
        return cmd

    def stop(self):
        if self.stopping:
            return
        self.stopping = True
        log("Stopping recording and saving MP4...")

        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.stdin.write(b"q")
                self.proc.stdin.flush()
            except Exception:
                pass
        if self.audio_feeder is not None:
            self.audio_feeder.stop()
            self.audio_feeder = None
        self._close_audio_server()

        if self.proc is not None:
            try:
                self.proc.wait(timeout=90)
            except subprocess.TimeoutExpired:
                log("FFmpeg did not finish in time; terminating it.")
                self._kill_process()

        self._close_log_file()
        if self.proc is not None and self.proc.returncode not in (0, None):
            stderr = self._read_stderr()
            raise RuntimeError(f"FFmpeg ended with code {self.proc.returncode}.\n{stderr[-2000:]}")

        if self.temp_path.exists():
            if self.output_path.exists():
                self.output_path.unlink()
            self.temp_path.rename(self.output_path)
            self._cleanup_log()
            log(f"Saved: {self.output_path}")
        else:
            raise RuntimeError("FFmpeg did not create the expected recording file.")

    def _read_stderr(self):
        try:
            if self.log_path.exists():
                return self.log_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        return ""

    def _close_log_file(self):
        if self.log_file is not None:
            try:
                self.log_file.close()
            except Exception:
                pass
            self.log_file = None

    def _cleanup_log(self):
        try:
            if self.log_path.exists():
                self.log_path.unlink()
        except Exception:
            pass

    def _kill_process(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

    def _cleanup_temp(self):
        try:
            if self.temp_path.exists():
                self.temp_path.unlink()
        except Exception:
            pass


class WinTrayIcon:
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_LBUTTONUP = 0x0202
    WM_RBUTTONUP = 0x0205
    WM_USER = 0x0400
    WM_TRAYICON = WM_USER + 20

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    def __init__(self, on_click):
        self.on_click = on_click
        self.user32 = ctypes.windll.user32
        self.shell32 = ctypes.windll.shell32
        self.kernel32 = ctypes.windll.kernel32
        self._configure_winapi()
        self.class_name = "PythonScreenRecorderTrayWindow"
        self.hwnd = None
        self.icons = {}
        self.wndproc_ref = None
        self.click_started = False

    def _configure_winapi(self):
        self.kernel32.GetModuleHandleW.restype = HMODULE
        self.user32.CreateWindowExW.restype = wintypes.HWND
        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HANDLE,
            HINSTANCE,
            ctypes.c_void_p,
        ]
        self.user32.CreateIcon.restype = HICON
        self.user32.CreateIcon.argtypes = [
            HINSTANCE,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.BYTE,
            wintypes.BYTE,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self.user32.RegisterClassW.restype = ctypes.c_ushort
        self.user32.DefWindowProcW.restype = LRESULT
        self.user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        self.shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    def create(self):
        self._register_window_class()
        self.hwnd = self.user32.CreateWindowExW(
            0,
            self.class_name,
            APP_NAME,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self.kernel32.GetModuleHandleW(None),
            None,
        )
        if not self.hwnd:
            raise ctypes.WinError()

        self.icons["red"] = self._create_color_icon((230, 38, 38))
        self.icons["green"] = self._create_color_icon((20, 170, 80))
        self.icons["gray"] = self._create_color_icon((110, 110, 110))
        self.update("green", "Ready. Click to start recording.")

    def update(self, color, tip):
        nid = self._notify_data(self.icons[color], tip)
        action = self.NIM_MODIFY if self.click_started else self.NIM_ADD
        if not self.shell32.Shell_NotifyIconW(action, ctypes.byref(nid)):
            raise ctypes.WinError()
        self.click_started = True

    def remove(self):
        if self.hwnd:
            try:
                nid = self._notify_data(self.icons.get("gray"), APP_NAME)
                self.shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
        for hicon in self.icons.values():
            if hicon:
                self.user32.DestroyIcon(hicon)

    def run(self):
        msg = wintypes.MSG()
        while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

    def quit(self):
        if self.hwnd:
            self.user32.PostMessageW(self.hwnd, self.WM_CLOSE, 0, 0)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == self.WM_TRAYICON and lparam in (self.WM_LBUTTONUP, self.WM_RBUTTONUP):
            self.on_click()
            return 0
        if msg == self.WM_CLOSE:
            self.user32.DestroyWindow(hwnd)
            return 0
        if msg == self.WM_DESTROY:
            self.user32.PostQuitMessage(0)
            return 0
        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _register_window_class(self):
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        self.wndproc_ref = WNDPROC(self._wndproc)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", HINSTANCE),
                ("hIcon", HICON),
                ("hCursor", HCURSOR),
                ("hbrBackground", HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        wndclass = WNDCLASSW()
        wndclass.lpfnWndProc = self.wndproc_ref
        wndclass.hInstance = self.kernel32.GetModuleHandleW(None)
        wndclass.lpszClassName = self.class_name
        atom = self.user32.RegisterClassW(ctypes.byref(wndclass))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:
                raise ctypes.WinError(err)

    def _notify_data(self, hicon, tip):
        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", HICON),
                ("szTip", wintypes.WCHAR * 128),
            ]

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        nid.uCallbackMessage = self.WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = tip[:127]
        return nid

    def _create_color_icon(self, rgb):
        width = height = 32
        r, g, b = rgb
        xor = bytearray()
        for _y in range(height):
            for x in range(width):
                border = x in (0, width - 1) or _y in (0, height - 1)
                if border:
                    xor.extend((0, 0, 0, 255))
                else:
                    xor.extend((b, g, r, 255))
        and_mask = bytes([0] * (((width + 31) // 32) * 4 * height))
        and_buffer = ctypes.create_string_buffer(and_mask)
        xor_buffer = ctypes.create_string_buffer(bytes(xor))
        hicon = self.user32.CreateIcon(
            self.kernel32.GetModuleHandleW(None),
            width,
            height,
            1,
            32,
            and_buffer,
            xor_buffer,
        )
        if not hicon:
            raise ctypes.WinError()
        return hicon


def check_environment():
    require_windows()
    ffmpeg = require_ffmpeg()
    log(f"FFmpeg: {ffmpeg}")
    log(f"ddagrab available: {ffmpeg_has_filter(ffmpeg, 'ddagrab')}")
    log(f"Encoders: {', '.join(sorted(available_encoders(ffmpeg))) or 'none found'}")
    dshow_devices = list_dshow_audio_devices(ffmpeg)
    log("DirectShow audio devices:")
    for device in dshow_devices:
        log(f"  - {device}")
    try:
        sc, _np = import_audio_modules()
        system_loopback, microphone = find_soundcard_devices(sc)
        log("Python WASAPI devices:")
        log(f"  system: {getattr(system_loopback, 'name', 'not found')}")
        log(f"  mic: {getattr(microphone, 'name', 'not found')}")
    except Exception as exc:
        log(f"Python WASAPI devices unavailable: {exc}")


def seconds_arg():
    if "--seconds" not in sys.argv:
        return None
    index = sys.argv.index("--seconds")
    if index + 1 >= len(sys.argv):
        raise RuntimeError("Use --seconds N.")
    return max(1, int(float(sys.argv[index + 1])))


def main():
    require_windows()
    if "--check" in sys.argv:
        check_environment()
        return 0

    ffmpeg = require_ffmpeg()
    timed_seconds = seconds_arg()
    if timed_seconds is not None:
        recorder = FFmpegRecorder(ffmpeg)
        try:
            recorder.start()
            log(f"Timed test recording for {timed_seconds} seconds...")
            time.sleep(timed_seconds)
        finally:
            recorder.stop()
        return 0

    state_lock = threading.Lock()
    state = {"name": "idle", "recorder": None}
    quitting = threading.Event()
    error_holder = []
    tray = WinTrayIcon(on_click=lambda: request_toggle())

    def set_idle_tip():
        tray.update("green", "Ready. Click to start recording.")

    def start_recording():
        with state_lock:
            if state["name"] != "idle":
                return
            state["name"] = "starting"
            recorder = FFmpegRecorder(ffmpeg)
            state["recorder"] = recorder

        try:
            tray.update("red", "Starting recording...")
            recorder.start()
            with state_lock:
                if state["recorder"] is recorder:
                    state["name"] = "recording"
            tray.update("red", "Recording. Click to stop and save.")
            if quitting.is_set():
                stop_recording(quit_after=True)
        except Exception as exc:
            error_holder.append(exc)
            log(f"Error while starting: {exc}")
            with state_lock:
                if state["recorder"] is recorder:
                    state["recorder"] = None
                    state["name"] = "idle"
            set_idle_tip()
            if quitting.is_set():
                tray.quit()

    def stop_recording(quit_after=False):
        with state_lock:
            recorder = state["recorder"]
            if state["name"] not in ("starting", "recording") or recorder is None:
                if quit_after:
                    tray.quit()
                return
            state["name"] = "saving"

        try:
            tray.update("green", "Saving video...")
            recorder.stop()
        except Exception as exc:
            error_holder.append(exc)
            log(f"Error while saving: {exc}")
        finally:
            with state_lock:
                if state["recorder"] is recorder:
                    state["recorder"] = None
                    state["name"] = "idle"
            if quit_after or quitting.is_set():
                tray.quit()
            else:
                set_idle_tip()

    def request_toggle():
        with state_lock:
            current_state = state["name"]
        if current_state == "idle":
            threading.Thread(target=start_recording, name="start-recorder", daemon=True).start()
            return
        if current_state == "recording":
            threading.Thread(target=stop_recording, name="stop-recorder", daemon=True).start()
            return
        log(f"Recorder is {current_state}; click ignored.")

    def handle_signal(_signum, _frame):
        quitting.set()
        with state_lock:
            current_state = state["name"]
        if current_state == "starting":
            return
        if current_state == "recording":
            threading.Thread(
                target=stop_recording,
                kwargs={"quit_after": True},
                name="stop-recorder",
                daemon=True,
            ).start()
        else:
            tray.quit()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        tray.create()
        log("Tray icon is green while idle. Click it to start recording; click again when red to save.")
        tray.run()
    finally:
        tray.remove()
        with state_lock:
            recorder = state["recorder"]
            current_state = state["name"]
            state["name"] = "saving"
        if recorder is not None and current_state in ("starting", "recording"):
            try:
                recorder.stop()
            except Exception as exc:
                error_holder.append(exc)

    if error_holder:
        raise error_holder[0]
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(str(exc))
        raise SystemExit(1)
