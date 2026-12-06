"""Painel local da câmera térmica FLIR Boson (Hadron 640R).

Uso: python painel_termico.py   (abre http://localhost:8640)
Só altera a câmera quando você pede: recalibrar, trocar o ganho, aplicar ajustes ou reiniciar.
Nada é salvo como padrão de fábrica ou de inicialização.
"""
import binascii
import csv
import ctypes as C
import io
import json
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from bisect import bisect_left, bisect_right
from collections import deque
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

import numpy as np
import serial
from serial.tools import list_ports

PORT = 8640
W, H = 640, 512
PAGE = Path(__file__).with_name("painel.html")
LOGS = Path(__file__).with_name("logs")
CAPTURES = Path(__file__).with_name("capturas")
CAPTURE_TYPES = {"foto": "png", "video": "webm", "relatorio": "txt"}
MIN_FREE = 5e9  # stop recording below this much free disk space


class CameraError(Exception):
    pass


# ---------------------------------------------------------------- gravação de log

FILES = {
    "quadros.csv": "uma linha por quadro recebido; 'imagem' é a posição em imagens.bin (vazio = imagem não gravada)",
    "imagens.bin": "imagens brutas em sequência: uint16 little-endian, 512 linhas x 640 colunas; kelvin = valor x kelvin_por_unidade",
    "telemetria.bin": "telemetria de todos os quadros: uint16 little-endian, 1280 valores por quadro",
    "controle.csv": "bytes enviados (TX) e recebidos (RX) pela porta de controle, em hexadecimal",
    "eventos.csv": "conexões, erros, recalibrações e comandos pedidos no painel",
    "medidas.csv": "temperaturas (C) e estado da câmera, uma linha por segundo",
    "marcacoes.json": "marcações feitas no painel ao rever o log (só existe depois da primeira)",
}
COLUMNS = {
    "quadros": ["hora", "tempo_camera_s", "kelvin_por_unidade", "imagem"],
    "controle": ["hora", "direcao", "comando", "bytes"],
    "eventos": ["hora", "evento", "detalhe"],
    "medidas": ["hora", "minima", "maxima", "centro", "media", "sensor", "ganho", "estado_obturador"],
}


class Recording(threading.Thread):
    """Writes everything to disk on its own thread, so the video never waits."""

    def __init__(self, rate):
        super().__init__(daemon=True)
        self.rate = rate  # images per second, 0 = all
        self.folder = LOGS / time.strftime("%Y-%m-%d_%H-%M-%S")
        self.folder.mkdir(parents=True)
        self.items = queue.Queue()
        self.started, self.ended = time.time(), None
        self.next_image = 0
        self.frames = self.images = self.dropped = self.size = 0
        self.error = ""
        self.config = {"arquivos": FILES, "imagens_por_segundo": rate or "todas"}

    def put(self, *item):
        if not self.ended:
            self.items.put(item)

    def frame(self, words, stamp, unit):
        now = time.time()
        save = not self.rate or now >= self.next_image
        if save and self.rate:
            step = 1 / self.rate
            self.next_image = self.next_image + step if now - self.next_image < step else now + step
        if save and self.items.qsize() > 240:  # disk too slow: keep the data, skip the image
            save = False
            self.dropped += 1
        self.put("quadros", now, stamp / 1e7, unit, words[:2 * W].tobytes(), words[2 * W:].tobytes() if save else None)

    def run(self):
        opened = {}
        try:
            for name in COLUMNS:
                opened[name] = open(self.folder / f"{name}.csv", "w", encoding="utf-8", newline="")
            for name in ("imagens", "telemetria"):
                opened[name] = open(self.folder / f"{name}.bin", "wb")
            tables = {name: csv.writer(opened[name]) for name in COLUMNS}
            for name, columns in COLUMNS.items():
                tables[name].writerow(columns)
            checked = 0
            while (item := self.items.get()) is not None:
                kind, now, *values = item
                if kind == "quadros":
                    stamp, unit, telemetry, image = values
                    opened["telemetria"].write(telemetry)
                    values = [stamp, unit, "" if image is None else self.images]
                    self.frames += 1
                    if image is not None:
                        opened["imagens"].write(image)
                        self.images += 1
                tables[kind].writerow([f"{now:.4f}", *values])
                if time.time() - checked > 1:
                    checked = time.time()
                    for f in opened.values():
                        f.flush()
                    self.size = sum(f.tell() for f in opened.values())
                    if shutil.disk_usage(self.folder).free < MIN_FREE:
                        self.error = "Gravação encerrada: restam menos de 5 GB livres no disco."
                        break
        except OSError as e:
            self.error = f"Gravação encerrada: {e}"
        finally:
            self.ended = time.time()
            for f in opened.values():
                f.close()
            self.size = sum(p.stat().st_size for p in self.folder.iterdir())
            self.save_config()

    def save_config(self):
        self.config["resumo"] = self.status()
        (self.folder / "config.json").write_text(json.dumps(self.config, indent=2, ensure_ascii=False), encoding="utf-8")

    def status(self):
        return {"active": not self.ended, "folder": f"logs/{self.folder.name}", "error": self.error,
                "seconds": round((self.ended or time.time()) - self.started, 1), "frames": self.frames,
                "images": self.images, "dropped": self.dropped, "mb": round(self.size / 1e6, 1)}


recording = None
log_lock = threading.Lock()


def log(kind, *values):
    if recording and not recording.ended:
        recording.put(kind, time.time(), *values)


def read_settings():
    try:
        return control.request(control.settings)
    except CameraError as e:
        return {"erro": str(e)}


def start_log(rate):
    global recording
    with log_lock:
        if recording and not recording.ended:
            raise CameraError("Já existe uma gravação em andamento.")
        try:
            new = Recording(rate)
        except OSError as e:
            raise CameraError(f"Não consegui criar a pasta do log: {e}")
        recording = new
        new.start()
        new.config["configuracao_inicio"] = read_settings()
        new.config["formatos_de_video"] = camera.formats
        new.save_config()


def stop_log():
    with log_lock:
        if recording and not recording.ended:
            recording.config["configuracao_fim"] = read_settings()
            recording.items.put(None)
            recording.join(30)


# ---------------------------------------------------------------- vídeo (Media Foundation)

def guid(text):
    return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


P, U32 = C.c_void_p, C.c_uint32
STREAM = U32(0xFFFFFFFC)  # first video stream
SRC_TYPE = guid("c60ac5fe-252a-478f-a0ef-bc8fa5f7cad3")
VIDCAP = guid("8ac3587a-4ae7-42d8-99e0-0a6013eef90f")
NAME = guid("60d0e559-52f8-4fa2-bbce-acdb34a8ec01")
IID_SOURCE = guid("279a808d-aec7-40c8-9c6b-a6b492c78a66")
SUBTYPE = guid("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
FRAME_SIZE = guid("1652c33d-d6b2-4012-b834-72030849a37d")


def call(obj, slot, *args):
    """Call a COM method by its vtable slot."""
    vtable = C.cast(obj, C.POINTER(C.POINTER(P))).contents
    types = [type(a) if isinstance(a, C._SimpleCData) else P for a in args]
    return C.WINFUNCTYPE(C.c_long, P, *types)(vtable[slot])(obj, *args)


def check(hr, what):
    if hr < 0:
        raise CameraError(f"{what} (0x{hr & 0xFFFFFFFF:08X})")


class Camera(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.image = None       # (H, W) uint16, kelvin / unit
        self.unit = 0.01        # kelvin per count: 0.01 in high gain, 0.02 in low gain
        self.telemetry = None   # first two rows of the frame
        self.times = deque(maxlen=120)
        self.formats = []
        self.status = "Procurando a câmera…"

    @property
    def live(self):
        return bool(self.times) and time.time() - self.times[-1] < 1.5

    @property
    def fps(self):
        t = list(self.times)
        return (len(t) - 1) / (t[-1] - t[0]) if self.live and len(t) > 10 else None

    def run(self):
        C.windll.ole32.CoInitializeEx(None, 0)
        C.windll.mfplat.MFStartup(0x00020070, 0)
        while True:
            source, reader = P(), P()
            try:
                self.open(source, reader)
                self.status = ""
                log("eventos", "video_conectado", "")
                while True:
                    self.read(reader)
            except CameraError as e:
                self.status = str(e)
            except Exception as e:  # keep the panel alive and retry
                self.status = f"Erro ao ler o vídeo: {e}"
            if self.times:
                log("eventos", "video_interrompido", self.status)
            if reader.value:
                call(reader, 2)
            if source.value:
                call(source, 12)
                call(source, 2)
            self.times.clear()
            time.sleep(1.5)

    def open(self, source, reader):
        attrs, devices, count = P(), C.POINTER(P)(), U32()
        check(C.c_long(C.windll.mfplat.MFCreateAttributes(C.byref(attrs), 1)).value, "Falha no Windows")
        call(attrs, 24, C.addressof(SRC_TYPE), C.addressof(VIDCAP))
        hr = C.c_long(C.windll.mf.MFEnumDeviceSources(attrs, C.byref(devices), C.byref(count))).value
        call(attrs, 2)
        check(hr, "Não consegui listar as câmeras")
        for i in range(count.value):
            device, name, size = P(devices[i]), C.c_wchar_p(), U32()
            call(device, 13, C.addressof(NAME), C.addressof(name), C.addressof(size))
            if not source.value and name.value and "FLIR" in name.value:
                hr = call(device, 33, C.addressof(IID_SOURCE), C.addressof(source))
                check(hr, "Não consegui abrir a câmera. Feche outros programas que a usem")
            call(device, 2)
        if not source.value:
            raise CameraError("Câmera não encontrada. Confira o USB no CON3.")
        hr = C.windll.mfreadwrite.MFCreateSourceReaderFromMediaSource(source, None, C.byref(reader))
        check(C.c_long(hr).value, "Não consegui ler a câmera")

        formats, chosen, i = [], False, 0
        while True:
            media, sub, size = P(), (C.c_ubyte * 16)(), C.c_uint64()
            if call(reader, 5, STREAM, U32(i), C.addressof(media)) < 0:
                break
            call(media, 10, C.addressof(SUBTYPE), C.addressof(sub))
            call(media, 8, C.addressof(FRAME_SIZE), C.addressof(size))
            code = bytes(sub[:4]).decode("ascii", "replace").strip()
            if code not in formats:
                formats.append(code)
            # 514 rows = 2 telemetry rows + 512 image rows
            if not chosen and code == "Y16" and (size.value & 0xFFFFFFFF) == H + 2:
                check(call(reader, 7, STREAM, P(None), media), "Formato Y16 recusado. Feche o app Câmera")
                chosen = True
            call(media, 2)
            i += 1
        if not chosen:
            raise CameraError("A câmera não ofereceu o formato Y16.")
        self.formats = formats

    def read(self, reader):
        index, flags, stamp, sample = U32(), U32(), C.c_int64(), P()
        hr = call(reader, 9, STREAM, U32(0), C.addressof(index), C.addressof(flags),
                  C.addressof(stamp), C.addressof(sample))
        check(hr, "O vídeo parou. Feche o app Câmera ou reconecte o USB")
        if flags.value & 3:  # error or end of stream
            raise CameraError("A câmera foi desconectada.")
        if not sample.value:
            return
        buffer, data, longest, size = P(), P(), U32(), U32()
        call(sample, 41, C.addressof(buffer))
        call(buffer, 3, C.addressof(data), C.addressof(longest), C.addressof(size))
        words = np.frombuffer(C.string_at(data, size.value), "<u2")
        call(buffer, 4)
        call(buffer, 2)
        call(sample, 2)
        if words.size == W * (H + 2):
            self.telemetry = words[:2 * W]
            image = words[2 * W:].reshape(H, W)
            # Below 20000 the high-gain scale would mean a scene under -73 C, so it is low gain.
            # This also covers automatic gain, where the camera switches by itself.
            low = control.info.get("gain") == 1 or np.median(image[::16, ::16]) < 20000
            self.unit, self.image = (0.02 if low else 0.01), image
            self.times.append(time.time())
            if recording and not recording.ended:
                recording.frame(words, stamp.value, self.unit)


# ---------------------------------------------------------------- porta de controle

GET = {
    "serial": 0x00050002, "part": 0x00050004, "sensor_serial": 0x00050006, "firmware": 0x00050022,
    "ffc_mode": 0x00050013, "ffc_temp": 0x00050009, "ffc_period": 0x0005000B, "gain": 0x00050015,
    "fpa": 0x00050030, "ffc_state": 0x0005000C, "ffc_last": 0x0005005D, "frames": 0x00020002,
    # only read for the log
    "ffc_desired": 0x00050055, "ffc_last_temp": 0x0005005E, "ffc_num_frames": 0x0000000E, "ffc_correction": 0x00000004,
    "averager": 0x0000000C, "nuc_desired": 0x0005005F, "external_sync": 0x00050099,
}
SET = {"ffc": 0x00050007, "gain": 0x00050014, "reboot": 0x00050010}  # recalibrate now, gain mode, restart


class Tune(NamedTuple):
    """A setting the panel can change. Codes and layouts come from the Boson SDK 3.0."""
    get: int
    set: int
    layout: str
    allowed: object     # (lowest, highest) for a number, list for fixed options
    place: int = 0      # position inside the layout
    kelvin: bool = False

    def ok(self, value):
        return value in self.allowed if isinstance(self.allowed, list) else self.allowed[0] <= value <= self.allowed[1]

    def decode(self, data):
        value = struct.unpack(self.layout, data)[self.place]
        return round(value - 273.15 * self.kelvin, 2)


AIR = (-40, 150)  # C, for the temperatures around the target
TUNE = {
    "emissivity": Tune(0x00420078, 0x00420077, ">f", (10, 100)),
    "background": Tune(0x0042007A, 0x00420079, ">f", AIR, kelvin=True),
    "air_transmission": Tune(0x00420074, 0x00420073, ">f", (10, 100)),
    "air_temp": Tune(0x00420076, 0x00420075, ">f", AIR, kelvin=True),
    "window_transmission": Tune(0x0042006E, 0x0042006D, ">f", (10, 100)),
    "window_temp": Tune(0x0042006C, 0x0042006B, ">f", AIR, kelvin=True),
    "window_reflection": Tune(0x00420070, 0x0042006F, ">f", (0, 90)),
    "window_reflected_temp": Tune(0x00420072, 0x00420071, ">f", AIR, kelvin=True),
    "ffc_mode": Tune(0x00050013, 0x00050012, ">I", [0, 1]),
    "ffc_period": Tune(0x0005000B, 0x0005000A, ">I", [0, 60, 120, 300, 600, 1200, 1800]),
    "ffc_temp": Tune(0x00050009, 0x00050008, ">H", [0, 5, 10, 20, 30, 50]),
    "ffc_num_frames": Tune(0x0000000E, 0x0000000D, ">H", [2, 4, 8, 16]),
    "filter_columns": Tune(0x00080002, 0x00080001, ">I", [0, 1]),
    "filter_rows": Tune(0x00280002, 0x00280001, ">I", [0, 1]),
    "filter_grain": Tune(0x000C0002, 0x000C0001, ">I", [0, 1]),
    "flip_vertical": Tune(0x000500AA, 0x000500A9, ">I", [0, 1]),    # "revert" in the FLIR documents
    "flip_horizontal": Tune(0x000500A8, 0x000500A7, ">I", [0, 1]),  # "invert"
    "spot_meter": Tune(0x00430001, 0x00430000, ">I", [0, 1]),  # the accuracy indicator needs it on
    "gain_frames": Tune(0x000500CB, 0x000500CC, ">I", (0, 100000)),
    "gain_seconds": Tune(0x000500CD, 0x000500CE, ">f", (0, 3600)),
    # one structure: population %, temperature to low gain, population %, temperature back to high gain
    "gain_area_low": Tune(0x000500D2, 0x000500D3, ">IfIf", (0, 100), 0),
    "gain_area_high": Tune(0x000500D2, 0x000500D3, ">IfIf", (0, 100), 2),
    "gain_to_low": Tune(0x000500D2, 0x000500D3, ">IfIf", (0, 180), 1, True),
    "gain_to_high": Tune(0x000500D2, 0x000500D3, ">IfIf", (0, 180), 3, True),
}
GET |= {name: t.get for name, t in TUNE.items()}
SET |= {name: t.set for name, t in TUNE.items()} | {"temp_table": 0x003E0007}
COMMANDS = {code: name for name, code in GET.items()} | {code: f"definir_{name}" for name, code in SET.items()}
FIXED = ("serial", "part", "sensor_serial", "firmware", "ffc_mode", "ffc_temp", "ffc_period")
GAINS = {"0", "1", "2"}  # high, low, automatic
START, END, ESC = 0x8E, 0xAE, 0x9E


def unpack(raw):
    """Split an answer into (function, result, data); None when it is incomplete."""
    out, i = bytearray(), 1
    while i < len(raw) - 1:
        if raw[i] == ESC:
            out.append((raw[i + 1] + 13) & 0xFF)
            i += 2
        else:
            out.append(raw[i])
            i += 1
    return (*struct.unpack(">II", out[5:13]), bytes(out[13:-2])) if len(out) >= 15 else None


class Control(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.info = {}
        self.port = None
        self.ffc_times = deque(maxlen=200)
        self.jobs = queue.Queue()
        self.gain_changed = 0
        self.stale = False  # settings changed: read the fixed values again

    def run(self):
        while True:
            try:
                device = next((p.device for p in list_ports.comports() if p.vid == 0x09CB), None)
                if device:
                    with serial.Serial(device, 921600, timeout=0.3) as link:
                        self.poll(link, device)
            except Exception:  # unplugged or port in use: try again
                pass
            if self.port:
                log("eventos", "controle_desconectado", self.port)
            self.info, self.port = {}, None
            time.sleep(1.5)

    def poll(self, link, device):
        info = {name: self.decode(name, self.get(link, name)) for name in FIXED}
        self.port, last = device, None
        log("eventos", "controle_conectado", device)
        while True:
            self.run_jobs(link)
            if self.stale:
                self.stale = False
                info = {name: self.decode(name, self.get(link, name)) for name in FIXED}
            now = {k: int.from_bytes(self.get(link, k), "big") for k in ("fpa", "gain", "ffc_state", "ffc_last", "frames")}
            if last is not None and now["ffc_last"] != last:
                self.ffc_times.append(time.time())
                log("eventos", "recalibracao", f"quadro {now['ffc_last']}")
            last = now["ffc_last"]
            self.info = {**info, **now}
            time.sleep(0.15)

    @staticmethod
    def decode(name, value):
        if name == "part":
            return value.rstrip(bytes(1)).decode("ascii", "replace")
        if name == "firmware":
            return ".".join(str(n) for n in struct.unpack(">iii", value))
        if name in TUNE:
            return TUNE[name].decode(value)
        return int.from_bytes(value, "big")

    def settings(self, link):
        """Every setting we know how to read; None when the camera does not answer."""
        values = {}
        for name in GET:
            try:
                values[name] = self.decode(name, self.ask(link, GET[name], attempts=1))
            except (IOError, struct.error):
                values[name] = None
        return values

    def tunes(self, link):
        """Adjustable settings; None when refused, or when the value shows that the unit is not the expected one."""
        values = {}
        for name, t in TUNE.items():
            try:
                value = self.decode(name, self.ask(link, t.get, attempts=1))
                values[name] = value if isinstance(t.allowed, list) or t.ok(value) else None
            except (IOError, struct.error):
                values[name] = None
        return values

    def tune(self, link, wanted):
        before = self.tunes(link)
        groups = {}
        for name, value in wanted.items():
            if before[name] is None:
                raise CameraError("A câmera não oferece um dos ajustes pedidos.")
            groups.setdefault(TUNE[name].set, []).append((TUNE[name], value))
        after = before | wanted
        if {"gain_to_low", "gain_to_high"} & set(wanted) and after["gain_to_low"] <= after["gain_to_high"]:
            raise CameraError("A temperatura para ir ao ganho baixo precisa ser maior que a de voltar ao alto.")
        if {"gain_area_low", "gain_area_high"} & set(wanted) and after["gain_area_low"] + after["gain_area_high"] < 100:
            raise CameraError("As duas áreas do ganho automático precisam somar pelo menos 100%.")
        self.stale = True
        try:
            for code, changes in groups.items():
                first = changes[0][0]
                parts = list(struct.unpack(first.layout, self.ask(link, first.get)))
                for t, value in changes:
                    parts[t.place] = type(parts[t.place])(value + 273.15 * t.kelvin)
                self.ask(link, code, struct.pack(first.layout, *parts), attempts=1)
        finally:
            if any(code >> 16 == 0x42 for code in groups):  # the camera only uses these after rebuilding its tables
                for table in (0, 1):  # low gain, high gain
                    self.ask(link, SET["temp_table"], struct.pack(">I", table), attempts=1)
        return self.tunes(link)

    def request(self, action):
        """Run action(link) on the serial thread and wait for its result."""
        if not self.port:
            raise CameraError("A câmera não está conectada.")
        job = {"action": action, "done": threading.Event(), "error": None, "result": None}
        self.jobs.put(job)
        if not job["done"].wait(10):
            raise CameraError("A câmera não respondeu.")
        if job["error"]:
            raise CameraError(job["error"])
        return job["result"]

    def command(self, name, value=b""):
        log("eventos", f"comando_{name}", value.hex())
        if name == "gain":
            self.gain_changed = time.time()
        # One attempt only: repeating could trigger the shutter twice
        self.request(lambda link: self.ask(link, SET[name], value, attempts=1))

    def reboot(self, link):
        try:
            self.ask(link, SET["reboot"], attempts=1)
        except IOError as e:  # it may restart before answering; only a refusal is an error
            if str(e).startswith("código 0x"):
                raise

    def run_jobs(self, link):
        while not self.jobs.empty():
            job = self.jobs.get()
            try:
                link.timeout = 2
                job["result"] = job["action"](link)
            except CameraError as e:
                job["error"] = str(e)
            except Exception as e:
                job["error"] = f"A câmera recusou o comando ({e})."
            finally:
                job["done"].set()
                link.timeout = 0.3  # fails if the camera has just left the USB

    def get(self, link, name):
        return self.ask(link, GET[name])

    @staticmethod
    def ask(link, function, value=b"", attempts=3):
        body = struct.pack(">BIII", 0, 0, function, 0xFFFFFFFF) + value
        body += struct.pack(">H", binascii.crc_hqx(body, 0x1D0F))
        body = b"".join(bytes([ESC, b - 13]) if b in (START, ESC, END) else bytes([b]) for b in body)
        error = "sem resposta"
        for _ in range(attempts):
            link.reset_input_buffer()
            packet = bytes([START]) + body + bytes([END])
            log("controle", "TX", COMMANDS[function], packet.hex(" "))
            link.write(packet)
            raw = link.read_until(bytes([END]))
            log("controle", "RX", COMMANDS[function], raw.hex(" "))
            if answer := unpack(raw):
                answered, result, data = answer
                if answered == function and result == 0:
                    return data
                error = f"código 0x{result:X}"
        raise IOError(error)


def read_tunes():
    """Current values, plus the ones found the first time, so it is always possible to go back."""
    values = control.request(control.tunes)
    path = Path(__file__).with_name(f"ajustes_originais_{control.info.get('serial', 'camera')}.json")
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    original = {k: v for k, v in values.items() if v is not None} | saved
    if original != saved:
        path.write_text(json.dumps(original, indent=2), encoding="utf-8")
    return {"error": None, "values": values, "original": original, "limits": {k: t.allowed for k, t in TUNE.items()}}


def apply_tunes(wanted):
    if not isinstance(wanted, dict) or not all(
            k in TUNE and isinstance(v, (int, float)) and TUNE[k].ok(v) for k, v in wanted.items()):
        raise CameraError("Há um valor fora do limite.")
    log("eventos", "comando_ajuste", " ".join(f"{k}={v}" for k, v in wanted.items()))
    return {"error": None, "values": control.request(lambda link: control.tune(link, wanted))}


def save_capture(kind, data):
    """Photo, video or report made by the page."""
    now = time.time()
    path = CAPTURES / f"{kind}_{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(now))}-{int(now * 1000) % 1000:03d}.{CAPTURE_TYPES[kind]}"
    try:
        CAPTURES.mkdir(exist_ok=True)
        path.write_bytes(data)
    except OSError as e:
        raise CameraError(f"Não consegui salvar: {e}")
    return {"error": None, "file": f"{CAPTURES.name}/{path.name}"}


# ---------------------------------------------------------------- medidas

def celsius(value, unit):
    return round(float(value) * unit - 273.15, 1)


def measure(image, unit):
    """Max, min and center as 5x5 averages, so one bad pixel cannot win."""
    c = np.pad(image.astype(np.int64), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    m = (c[5:, 5:] - c[:-5, 5:] - c[5:, :-5] + c[:-5, :-5]) / 25

    def point(index):
        y, x = np.unravel_index(index, m.shape)
        return {"x": int(x) + 2, "y": int(y) + 2, "t": celsius(m[y, x], unit)}

    return {"max": point(m.argmax()), "min": point(m.argmin()),
            "center": {"x": W // 2, "y": H // 2, "t": celsius(m[H // 2 - 2, W // 2 - 2], unit)},
            "mean": celsius(image.mean(), unit)}


camera, control = Camera(), Control()
history = deque(maxlen=300)  # 5 min, one point per second


def record():
    while True:
        # Readings are mixed for a moment while the gain changes: leave them out of the chart
        if camera.live and time.time() - control.gain_changed > 4:
            m = measure(camera.image, camera.unit)
            history.append([round(time.time(), 1), m["min"]["t"], m["max"]["t"], m["center"]["t"]])
            i = control.info
            log("medidas", m["min"]["t"], m["max"]["t"], m["center"]["t"], m["mean"],
                i["fpa"] / 10 if i else "", i.get("gain", ""), i.get("ffc_state", ""))
        time.sleep(1)


def state():
    live = camera.live
    return {
        "now": time.time(), "live": live, "status": camera.status, "fps": camera.fps,
        "formats": camera.formats, "points": measure(camera.image, camera.unit) if live else None,
        "history": list(history), "port": control.port, "info": control.info,
        "ffc": list(control.ffc_times), "log": recording.status() if recording else None,
        "telemetry": [[i, int(v)] for i, v in enumerate(camera.telemetry) if v] if live else [],
    }


# ---------------------------------------------------------------- leitura de logs

FRAME_BYTES = W * H * 2


def date_of(folder):
    try:
        return time.strftime("%d/%m/%Y %H:%M:%S", time.strptime(folder.name, "%Y-%m-%d_%H-%M-%S"))
    except ValueError:
        return folder.name


def is_log(folder):
    return (folder / "quadros.csv").is_file()


def list_logs(folder):
    """Logs inside a folder; if the folder is itself a log, only that one."""
    folder = Path(folder) if folder else LOGS
    if is_log(folder):
        found = [folder]
    else:
        found = sorted((p for p in folder.iterdir() if is_log(p)), reverse=True) if folder.is_dir() else []
    logs = []
    for p in found:
        images = p / "imagens.bin"
        size = images.stat().st_size if images.is_file() else 0
        logs.append({"path": str(p), "name": date_of(p), "images": size // FRAME_BYTES,
                     "mb": round(sum(f.stat().st_size for f in p.iterdir()) / 1e6, 1)})
    return {"folder": str(folder), "own": folder == LOGS, "single": is_log(folder), "logs": logs}


class SavedLog:
    def __init__(self, folder):
        self.folder = Path(folder)
        if not is_log(self.folder):
            raise CameraError("Essa pasta não é um log do painel.")
        images = self.folder / "imagens.bin"
        count = images.stat().st_size // FRAME_BYTES if images.is_file() else 0
        rows = self.table("quadros")
        self.all_times = [float(r[0]) for r in rows]
        # (time, position in telemetria.bin, position in imagens.bin, kelvin per count)
        self.frames = [(float(r[0]), i, int(r[3]), float(r[2])) for i, r in enumerate(rows) if r[3] and int(r[3]) < count]
        self.events = [[float(r[0]), r[1], r[2]] for r in self.table("eventos")]
        self.control = self.table("controle")
        self.control_times = [float(r[0]) for r in self.control]
        try:
            self.config = json.loads((self.folder / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):  # the recording was cut before it could be saved
            self.config = {}
        self.fixed = {}
        for moment in ("configuracao_fim", "configuracao_inicio"):
            self.fixed |= {k: v for k, v in self.config.get(moment, {}).items() if v is not None and k != "erro"}

    def table(self, name):
        path = self.folder / f"{name}.csv"
        text = path.read_bytes().decode("utf-8", "replace") if path.is_file() else ""
        text = text[:text.rfind("\n") + 1]  # a cut recording can end in half a line
        return [r for r in csv.reader(io.StringIO(text, newline="")) if len(r) == len(COLUMNS[name])][1:]

    def summary(self):
        rows = [[float(v) for v in r[:4]] for r in self.table("medidas")]
        group = len(rows) // 600 + 1  # keep the chart light without losing peaks
        history = []
        for i in range(0, len(rows), group):
            t, low, high, center = zip(*rows[i:i + group])
            history.append([t[0], min(low), max(high), round(sum(center) / len(center), 1)])
        return {"path": str(self.folder), "name": date_of(self.folder), "times": [f[0] for f in self.frames],
                "history": history, "gap": group * 4, "events": self.events, "marks": self.marks(),
                "start": self.config.get("configuracao_inicio", {}), "end": self.config.get("configuracao_fim", {})}

    def marks(self):
        path = self.folder / "marcacoes.json"
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        except ValueError:
            raise CameraError("O arquivo marcacoes.json deste log está danificado.")

    def save_marks(self, marks):
        clean = sorted(({"t": float(m["t"]), "text": str(m["text"])[:200]} for m in marks), key=lambda m: m["t"])
        (self.folder / "marcacoes.json").write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")

    def image(self, n):
        _, _, position, unit = self.frames[n]
        return np.fromfile(self.folder / "imagens.bin", "<u2", W * H, offset=position * FRAME_BYTES).reshape(H, W), unit

    def state(self, n):
        """Same shape as state(), as it was when image n was recorded."""
        now, position, _, _ = self.frames[n]
        telemetry = np.fromfile(self.folder / "telemetria.bin", "<u2", 2 * W, offset=position * 4 * W)
        a, b = bisect_left(self.all_times, now - 0.5), bisect_right(self.all_times, now + 0.5)
        span = self.all_times[b - 1] - self.all_times[a]
        last = bisect_right(self.control_times, now)
        info, traffic = {}, []
        for i in range(last - 1, max(last - 60, 0) - 1, -1):
            t, way, name, text = self.control[i]
            value = None
            if way == "RX" and name in GET:
                try:
                    answer = unpack(bytes.fromhex(text))
                    if answer and answer[1] == 0:
                        value = Control.decode(name, answer[2])
                        info.setdefault(name, value)
                except (ValueError, IndexError, struct.error):  # damaged answer: show only its bytes
                    pass
            if len(traffic) < 20:
                traffic.append([float(t), way, name, text, value])
        return {"now": now, "live": True, "status": "", "fps": (b - a - 1) / span if span > 0 else None,
                "formats": self.config.get("formatos_de_video", []), "points": measure(*self.image(n)),
                "port": None, "info": {**self.fixed, **info}, "traffic": traffic,
                "ffc": [t for t, name, _ in self.events if name == "recalibracao"],
                "telemetry": [[i, int(v)] for i, v in enumerate(telemetry) if v]}


@lru_cache(maxsize=3)
def read_log(folder):
    return SavedLog(folder)


def saved_log(folder):
    if recording and not recording.ended and Path(folder) == recording.folder:
        raise CameraError("Esse log ainda está sendo gravado. Pare a gravação para abri-lo.")
    return read_log(folder)


CHOOSER = """
import sys, tkinter
from tkinter import filedialog
sys.stdout.reconfigure(encoding="utf-8")
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)
print(filedialog.askdirectory(parent=root, title="Escolha a pasta do log", initialdir=sys.argv[1]), end="")
"""


def choose_folder():
    # Its own process: the window must not run on a server thread
    done = subprocess.run([sys.executable, "-c", CHOOSER, str(LOGS)], capture_output=True, encoding="utf-8",
                          creationflags=subprocess.CREATE_NO_WINDOW)
    if done.returncode:
        raise CameraError("Não consegui abrir a janela de pastas do Windows.")
    return done.stdout


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        # Only answer to this computer's own address
        if self.headers.get("Host") not in (f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
            return self.reply(403, "text/plain", b"")
        if self.path == "/":
            self.reply(200, "text/html; charset=utf-8", PAGE.read_bytes())
        elif self.path == "/state":
            self.reply(200, "application/json", json.dumps(state()).encode())
        elif self.path == "/frame" and camera.live:
            self.reply(200, "application/octet-stream", camera.image.tobytes(), {"X-Unit": camera.unit})
        elif self.path == "/frame":
            self.reply(204, "application/octet-stream", b"")
        elif self.path.startswith("/saved/") and self.headers.get("X-Painel"):  # only this page may name folders to read
            self.saved()
        elif self.path == "/tune" and self.headers.get("X-Painel"):
            try:
                answer = read_tunes()
            except CameraError as e:
                answer = {"error": str(e)}
            except (OSError, ValueError) as e:
                answer = {"error": f"Não consegui guardar os valores originais: {e}"}
            self.reply(200, "application/json", json.dumps(answer).encode())
        elif self.path == "/settings" and self.headers.get("X-Painel"):
            try:
                answer = {"error": None, "values": control.request(control.settings)}
            except CameraError as e:
                answer = {"error": str(e)}
            self.reply(200, "application/json", json.dumps(answer).encode())
        else:
            self.reply(404, "text/plain", b"")

    def saved(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            folder, n = query.get("log", ""), int(query.get("n", 0))
            if url.path == "/saved/list":
                answer = list_logs(folder)
            elif url.path == "/saved/open":
                answer = saved_log(folder).summary()
            elif url.path == "/saved/state":
                answer = saved_log(folder).state(n)
            elif url.path == "/saved/frame":
                image, unit = saved_log(folder).image(n)
                return self.reply(200, "application/octet-stream", image.tobytes(), {"X-Unit": unit})
            else:
                return self.reply(404, "text/plain", b"")
        except CameraError as e:
            answer = {"error": str(e)}
        except (OSError, ValueError, IndexError) as e:
            answer = {"error": f"Não consegui ler o log: {e}"}
        self.reply(200, "application/json", json.dumps(answer).encode())

    def do_POST(self):
        # The custom header stops other websites from sending commands here
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Host") not in (f"localhost:{PORT}", f"127.0.0.1:{PORT}") or not self.headers.get("X-Painel"):
            return self.reply(403, "text/plain", b"")
        try:
            if self.path == "/ffc":
                control.command("ffc")
            elif self.path.startswith("/gain/") and self.path[6:] in GAINS:
                control.command("gain", struct.pack(">I", int(self.path[6:])))
            elif self.path in ("/log/start/0", "/log/start/10", "/log/start/1"):
                start_log(int(self.path.rsplit("/", 1)[1]))
            elif self.path == "/reboot":
                log("eventos", "comando_reboot", "")
                control.request(control.reboot)
            elif self.path.startswith("/save/") and self.path[6:] in CAPTURE_TYPES:
                return self.reply(200, "application/json", json.dumps(save_capture(self.path[6:], body)).encode())
            elif self.path == "/log/stop":
                stop_log()
            elif self.path == "/tune":
                return self.reply(200, "application/json", json.dumps(apply_tunes(json.loads(body))).encode())
            elif self.path == "/saved/choose":
                return self.reply(200, "application/json", json.dumps({"error": None, "folder": choose_folder()}).encode())
            elif self.path == "/saved/marks":
                data = json.loads(body)
                try:
                    saved_log(data["log"]).save_marks(data["marks"])
                except OSError as e:
                    raise CameraError(f"Não consegui salvar a marcação: {e}")
            else:
                return self.reply(404, "text/plain", b"")
            self.reply(200, "application/json", b'{"error": null}')
        except CameraError as e:
            self.reply(200, "application/json", json.dumps({"error": str(e)}).encode())

    def reply(self, code, kind, body, headers={}):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        for name, value in headers.items():
            self.send_header(name, str(value))
        if code != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, reuse would let two panels share the port
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a closed tab is not an error
            super().handle_error(request, client_address)


if __name__ == "__main__":
    url = f"http://localhost:{PORT}"
    show = "--no-browser" not in sys.argv
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"O painel já está aberto em {url}")
        if show:
            webbrowser.open(url)
        sys.exit()
    for worker in (camera, control, threading.Thread(target=record, daemon=True)):
        worker.start()
    print(f"Painel em {url}  (Ctrl+C para fechar)", flush=True)
    if show:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
