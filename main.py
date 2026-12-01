# -*- coding: utf-8 -*-
"""本地 CosyVoice2 TTS 插件。

引擎在 venv_cosy 里常驻（engine/engine.py），这边只管三件事：
开关（要不要念、在哪个会话念）、挑话（切句、长度闸）、发语音条（Record）。
一条消息一行 JSON 进引擎，引擎每合成完一句回一条，够一句就发一句。
"""
import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.components import Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_NAME = os.path.basename(PLUGIN_DIR)
ENGINE_SCRIPT = os.path.join(PLUGIN_DIR, "engine", "engine.py")


def _plugin_data_dir():
    """持久化数据一律落在框架给的 data/plugin_data/<插件名> 下，插件目录和临时目录都不写。"""
    d = None
    try:
        from astrbot.api.star import StarTools

        d = StarTools.get_data_dir(PLUGIN_NAME)
    except Exception:
        d = None
    if not d:
        d = os.path.join(PLUGIN_DIR, "..", "..", "plugin_data", PLUGIN_NAME)
    d = os.path.normpath(str(d))
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


DATA_DIR = _plugin_data_dir()
STATE_PATH = os.path.join(DATA_DIR, "sessions.json")
ENGINE_LOG = os.path.join(DATA_DIR, "engine.log")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

NO_WINDOW = 0x08000000


def _d(cfg, key, default=None):
    try:
        v = cfg.get(key, default)
    except Exception:
        v = default
    return default if v is None else v


def _find_python(py, base):
    """配置里的 python 找不到就在工作目录下找 venv，再不行退回当前解释器。"""
    if py and os.path.isfile(py):
        return py
    if py and not os.path.isabs(py) and os.path.isfile(os.path.join(base, py)):
        return os.path.join(base, py)
    for rel in ("venv_cosy/Scripts/python.exe", "venv/Scripts/python.exe", "venv/bin/python"):
        cand = os.path.join(base, *rel.split("/"))
        if os.path.isfile(cand):
            return cand
    if py:
        logger.warning("[嗓子] 配置的 engine_python 不存在：%s" % py)
    return sys.executable


class Engine:
    """子进程客户端。读线程只管往队列里丢事件，主逻辑在 async 侧等。"""

    def __init__(self, python_exe, base, env, log_path):
        self.python_exe = python_exe
        self.base = base
        self.env = env
        self.log_path = log_path
        self.proc = None
        self.loop = None
        self.queues = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._ready = threading.Event()
        self.load_seconds = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    # ---------- 起停（同步，调用方丢线程里） ----------

    def _start_sync(self):
        if self.alive():
            return
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        lf = open(self.log_path, "ab", buffering=0)
        try:
            self.proc = subprocess.Popen(
                [self.python_exe, ENGINE_SCRIPT],
                cwd=self.base,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=lf,
                env=self.env,
                creationflags=NO_WINDOW,
            )
        finally:
            lf.close()
        self._ready.clear()
        threading.Thread(target=self._pump, daemon=True).start()
        return self._ready.wait(180)

    def _pump(self):
        try:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                ev = msg.get("event")
                if ev == "ready":
                    self.load_seconds = msg.get("load")
                    self._ready.set()
                    continue
                if ev == "fatal":
                    logger.error("[嗓子] 引擎加载失败：" + str(msg.get("msg")))
                    self._ready.set()
                    continue
                rid = msg.get("id")
                if not rid:
                    continue
                with self._lock:
                    q = self.queues.get(rid)
                if q is None or self.loop is None:
                    continue
                try:
                    self.loop.call_soon_threadsafe(q.put_nowait, msg)
                except RuntimeError:
                    pass
        except Exception as exc:
            logger.warning("[嗓子] 读引擎输出断了：%r" % (exc,))
        finally:
            self._ready.set()

    def _write_line(self, payload):
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            if not self.alive():
                raise RuntimeError("引擎没在跑")
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def stop(self):
        try:
            if self.alive():
                with self._write_lock:
                    self.proc.stdin.write(b'{"cmd":"quit"}\n')
                    self.proc.stdin.flush()
                self.proc.wait(timeout=5)
        except Exception:
            pass
        try:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass
        self.proc = None

    # ---------- 合成（async 侧） ----------

    async def ensure(self):
        if self.alive():
            return True
        ok = await asyncio.to_thread(self._start_sync)
        if not ok or not self.alive():
            raise RuntimeError("引擎起不来，看 data/engine.log")
        return True

    async def synth(self, text, on_part=None, speed=None, maxlen=None, volume=None,
                    play=None, timeout=600):
        await self.ensure()
        self.loop = asyncio.get_running_loop()
        rid = uuid.uuid4().hex[:12]
        q = asyncio.Queue()
        with self._lock:
            self.queues[rid] = q
        payload = {"id": rid, "text": text}
        if speed is not None:
            payload["speed"] = float(speed)
        if maxlen is not None:
            payload["maxlen"] = int(maxlen)
        if volume is not None:
            payload["volume"] = float(volume)
        if play is not None:
            payload["play"] = bool(play)
        try:
            await asyncio.to_thread(self._write_line, payload)
        except Exception:
            with self._lock:
                self.queues.pop(rid, None)
            raise
        parts = []
        try:
            while True:
                msg = await asyncio.wait_for(q.get(), timeout)
                ev = msg.get("event")
                if ev == "part":
                    parts.append(msg)
                    if on_part is not None:
                        await on_part(msg)
                elif ev == "done":
                    return {"parts": parts, "done": msg}
                elif ev == "error":
                    raise RuntimeError(msg.get("msg") or "合成出错")
        finally:
            with self._lock:
                self.queues.pop(rid, None)


@register(
    "astrbot_plugin_llvoice",
    "llvoice",
    "本地 CosyVoice2 语音条：常驻引擎、按句出",
    "0.1.2",
)
class LlvoicePlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self.enabled = bool(_d(self.config, "enabled", False))
        self.preload = bool(_d(self.config, "preload", True))
        self.auto_reply_speak = bool(_d(self.config, "auto_reply_speak", False))
        self.speed = _d(self.config, "speed", 1.1)
        self.maxlen = int(_d(self.config, "maxlen", 30))
        self.gap = float(_d(self.config, "gap", 0.12))
        self.threads = int(_d(self.config, "threads", 8))
        self.volume = float(_d(self.config, "volume", 1.0))
        self.play_local = bool(_d(self.config, "play_local", False))
        self.live = bool(_d(self.config, "live", True))
        self.sessions = set(_d(self.config, "enabled_sessions", []) or [])
        self.state = {}

        base = str(_d(self.config, "work_root", "") or "").strip()
        if not base:
            base = os.path.join(DATA_DIR, "voice_work")
        elif not os.path.isabs(base):
            base = os.path.join(DATA_DIR, base)
        base = os.path.normpath(base)
        py = _find_python(str(_d(self.config, "engine_python", "") or "").strip(), base)
        env = os.environ.copy()
        env.update({
            "LLVOICE_BASE": base,
            "LLVOICE_MODEL": str(_d(self.config, "model_dir", "models/CosyVoice2-0.5B")),
            "LLVOICE_GGUF": str(_d(self.config, "gguf_path", "gguf/cosyvoice_q8.gguf")),
            "LLVOICE_REF": str(_d(self.config, "ref_audio", "assets/refs/R07.wav")),
            "LLVOICE_PTEXT": str(_d(self.config, "ref_text", "前方的行驶速度好慢呀.")),
            "LLVOICE_SPEED": str(self.speed),
            "LLVOICE_GAP": str(self.gap),
            "LLVOICE_MAXLEN": str(self.maxlen),
            "LLVOICE_THREADS": str(self.threads),
            "LLVOICE_PLAY": "1" if self.play_local else "0",
            "PYTHONIOENCODING": "utf-8",
        })
        self.engine = Engine(py, base, env, ENGINE_LOG)
        self._warm_task = None
        self._busy = asyncio.Lock()

    # ---------- 生命周期 ----------

    async def initialize(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self._load_state()
        if self.enabled and self.preload:
            self._warm_task = asyncio.create_task(self._warm())
        logger.info("[嗓子] 插件起来了，总闸 %s，预热 %s" % ("开" if self.enabled else "关", "开" if self.preload else "关"))

    async def _warm(self):
        try:
            await self.engine.ensure()
            logger.info("[嗓子] 引擎预热好了，加载 %ss" % self.engine.load_seconds)
        except Exception as exc:
            logger.warning("[嗓子] 预热失败：%s" % exc)

    async def terminate(self):
        if self._warm_task:
            self._warm_task.cancel()
            self._warm_task = None
        await asyncio.to_thread(self.engine.stop)

    # ---------- 状态 ----------

    def _load_state(self):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                self.state = json.load(f) or {}
        except Exception:
            self.state = {}

    def _save_state(self):
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.warning("[嗓子] 开关没存上：%s" % exc)

    def _persist(self, key, value):
        """改一个配置项并写回插件配置文件，重载后还是这个值。"""
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
        data[key] = value
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.warning("[嗓子] 配置没写回去：%s" % exc)
            return False
        try:
            self.config[key] = value
        except Exception:
            pass
        return True

    def _wanted(self, event):
        if not self.enabled:
            return False
        umo = getattr(event, "unified_msg_origin", "") or ""
        if umo in self.state:
            return bool(self.state[umo])
        if self.sessions and umo not in self.sessions:
            return False
        return True

    # ---------- 发送 ----------

    async def _send_parts(self, event, res, live):
        for part in res["parts"]:
            path = part.get("path")
            if not path or not os.path.exists(path):
                continue
            try:
                await event.send(MessageChain(chain=[Record.fromFileSystem(path)]))
                if not live:
                    break
            except Exception as exc:
                logger.warning("[嗓子] 语音条没发出去：%s" % exc)
                break

    async def speak(self, event, text, live=None):
        """把一段话变成语音条发出去。返回用了多少句。"""
        text = (text or "").strip()
        if not text:
            return 0
        live = self.live if live is None else bool(live)
        try:
            async with self._busy:
                res = await self.engine.synth(text, speed=self.speed, maxlen=self.maxlen,
                                              volume=self.volume, play=self.play_local)
        except Exception as exc:
            logger.error("[嗓子] 合成失败：%s" % exc)
            raise
        await self._send_parts(event, res, live)
        return len(res["parts"])

    # ---------- 指令 ----------

    @filter.command("说话", desc="把这句话念出来")
    async def say_cmd(self, event: AstrMessageEvent, text: GreedyStr):
        t = str(text or "").strip()
        if not t:
            yield event.plain_result("念什么？写在后面。")
            return
        if not self.engine_ok_for_cmd():
            yield event.plain_result("嗓子关着，或者引擎没装好。看 data/engine.log。")
            return
        try:
            n = await self.speak(event, t)
        except Exception as exc:
            yield event.plain_result("没念成：%s" % exc)
            return
        if n == 0:
            yield event.plain_result("这句没合成出声音。")

    def engine_ok_for_cmd(self):
        return self.enabled

    @filter.command("嗓子", desc="开关语音输出")
    async def voice_cmd(self, event: AstrMessageEvent, arg: str = ""):
        a = (arg or "").strip()
        umo = getattr(event, "unified_msg_origin", "") or ""
        if a in ("开", "on", "1"):
            self.state[umo] = True
        elif a in ("关", "off", "0"):
            self.state[umo] = False
        elif a in ("状态", "status", ""):
            on = self._wanted(event)
            alive = self.engine.alive()
            yield event.plain_result(
                "总闸 %s｜这个会话 %s｜引擎 %s%s"
                % (
                    "开" if self.enabled else "关",
                    "开" if on else "关",
                    "在跑" if alive else "没起",
                    "（加载 %ss）" % self.engine.load_seconds if self.engine.load_seconds else "",
                )
            )
            return
        else:
            yield event.plain_result("开 / 关 / 状态")
            return
        self._save_state()
        yield event.plain_result("这个会话的嗓子%s了" % ("开" if self.state[umo] else "关"))

    # ---------- 三条开关指令 ----------

    def _switches(self):
        return "音响 %s｜语音条 %s｜引擎 %s" % (
            "开" if self.play_local else "关",
            "开" if self.auto_reply_speak else "关",
            "在跑" if self.engine.alive() else "没起",
        )

    @filter.command("音响", desc="开关本机音箱播放")
    async def speaker_cmd(self, event: AstrMessageEvent, arg: str = ""):
        a = (arg or "").strip()
        if a in ("开", "on", "1"):
            self.play_local = True
        elif a in ("关", "off", "0"):
            self.play_local = False
        elif a in ("状态", "status", ""):
            yield event.plain_result(self._switches())
            return
        else:
            yield event.plain_result("开 / 关 / 状态")
            return
        self._persist("play_local", self.play_local)
        yield event.plain_result("本机音响%s了，语音条不动" % ("开" if self.play_local else "关"))

    @filter.command("语音条", desc="开关回复自动念")
    async def voicebar_cmd(self, event: AstrMessageEvent, arg: str = ""):
        a = (arg or "").strip()
        if a in ("开", "on", "1"):
            self.auto_reply_speak = True
        elif a in ("关", "off", "0"):
            self.auto_reply_speak = False
        elif a in ("状态", "status", ""):
            yield event.plain_result(self._switches())
            return
        else:
            yield event.plain_result("开 / 关 / 状态")
            return
        self._persist("auto_reply_speak", self.auto_reply_speak)
        yield event.plain_result("回复自动念%s了" % ("开" if self.auto_reply_speak else "关"))

    @filter.command("引擎", desc="起停本地语音引擎")
    async def engine_cmd(self, event: AstrMessageEvent, arg: str = ""):
        a = (arg or "").strip()
        if a in ("开", "on", "1"):
            if self.engine.alive():
                yield event.plain_result("引擎本来就在跑，加载 %ss" % self.engine.load_seconds)
                return
            yield event.plain_result("起引擎，等它加载，大概半分钟")
            try:
                await self.engine.ensure()
            except Exception as exc:
                yield event.plain_result("起不来：%s" % exc)
                return
            yield event.plain_result("引擎在跑，加载 %ss" % self.engine.load_seconds)
            return
        if a in ("关", "off", "0"):
            if not self.engine.alive():
                yield event.plain_result("引擎本来就停着")
                return
            async with self._busy:
                await asyncio.to_thread(self.engine.stop)
            yield event.plain_result("引擎停了，内存放了。音响和语音条这会儿都用不了")
            return
        if a in ("状态", "status", ""):
            yield event.plain_result(self._switches())
            return
        yield event.plain_result("开 / 关 / 状态")

    # ---------- 回复自动念 ----------

    @filter.on_decorating_result()
    async def _maybe_speak(self, event: AstrMessageEvent):
        want_voice = self.auto_reply_speak and self._wanted(event)
        if not want_voice and not self.play_local:
            return
        if not self.enabled:
            return
        try:
            res = event.get_result()
            if res is None or not getattr(res, "chain", None):
                return
            plain = ""
            for comp in res.chain:
                if isinstance(comp, Plain):
                    plain += comp.text or ""
            text = re.sub(r"https?://\S+", "", plain).strip()
            text = re.sub(r"[`*#>\[\]]", "", text)
            if len(text) < 2 or len(text) > 200:
                return
            async with self._busy:
                out = await self.engine.synth(text, speed=self.speed, maxlen=self.maxlen,
                                              volume=self.volume, play=self.play_local)
            if not want_voice:
                return
            sent = 0
            for part in out["parts"]:
                path = part.get("path")
                if path and os.path.exists(path):
                    res.chain.append(Record.fromFileSystem(path))
                    sent += 1
                    if not self.live:
                        break
            if sent:
                res.chain[:] = [c for c in res.chain if not isinstance(c, Plain)]
        except Exception as exc:
            logger.warning("[嗓子] 自动念失败：%s" % exc)
