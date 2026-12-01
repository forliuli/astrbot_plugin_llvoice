# -*- coding: utf-8 -*-
"""常驻 TTS 引擎。

stdin 一行 JSON 进，stdout 一行 JSON 出（其余输出全丢 stderr）。
  请求 {"id":"x","text":"要念的字","speed":1.1,"maxlen":30,"volume":1.0}
  回应 {"event":"part","id":"x","n":1,"total":2,"path":"...","seconds":1.68,"gen":4.1,"text":"..."}
       {"event":"done","id":"x","parts":2,"audio":6.44,"gen":13.7,"all_path":"..."}
       {"event":"error","id":"x","msg":"..."}
  启动完毕 {"event":"ready","load":7.8,"sr":24000}
  控制 {"cmd":"ping"} / {"cmd":"quit"}

一次性的 say_gguf.py 拆成服务：读入改管道，每句合成完立刻报一条，出错不退出。
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DATA_ROOT = os.path.normpath(os.path.join(PLUGIN_DIR, "..", "..", "plugin_data", os.path.basename(PLUGIN_DIR)))
BASE = os.environ.get("LLVOICE_BASE") or os.path.join(_DATA_ROOT, "voice_work")
ROOT = os.path.join(BASE, "_dl", "cosyvoice-main")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "third_party", "Matcha-TTS"))
os.chdir(ROOT)

# 协议走原 stdout，所有杂音（print、warning）引到 stderr，免得污染
PROTO = sys.stdout
sys.stdout = sys.stderr


_emit_lock = threading.Lock()


def emit(**kw):
    try:
        with _emit_lock:
            PROTO.write(json.dumps(kw, ensure_ascii=False) + "\n")
            PROTO.flush()
    except Exception:
        pass


def env_str(k, d):
    v = os.environ.get(k)
    return d if v is None or v == "" else v


def env_num(k, d, cast=float):
    try:
        return cast(os.environ.get(k, d))
    except Exception:
        return d


def _rel(x):
    """相对路径先按工作目录找，找不到退到插件目录（参考音随插件走）。"""
    if os.path.isabs(x):
        return x
    a = os.path.join(BASE, x)
    if os.path.exists(a):
        return a
    b = os.path.join(PLUGIN_DIR, x)
    return b if os.path.exists(b) else a


MODEL = _rel(env_str("LLVOICE_MODEL", "models/CosyVoice2-0.5B"))
GGUF = _rel(env_str("LLVOICE_GGUF", "gguf/cosyvoice_q8.gguf"))
REF = _rel(env_str("LLVOICE_REF", "assets/refs/R07.wav"))
PTEXT = env_str("LLVOICE_PTEXT", "前方的行驶速度好慢呀.")
TH = env_num("LLVOICE_THREADS", 8, int)
SPEED_D = env_num("LLVOICE_SPEED", 1.1)
GAP = env_num("LLVOICE_GAP", 0.12)
MAXLEN_D = env_num("LLVOICE_MAXLEN", 30, int)
PLAY_D = os.environ.get("LLVOICE_PLAY", "0").strip() in ("1", "true", "True", "on")

PLAY_ONE = os.path.join(PLUGIN_DIR, "engine", "play_one.py")
_play_q = queue.Queue()
_play_on = False
PLAY_BACKLOG = 3


def _plog(msg):
    t = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(t)) + (".%03d" % int((t - int(t)) * 1000))
    print("[play] %s | %.3f | %s" % (stamp, t, msg), flush=True)


def _play_loop():
    """一次只放一句。合成比播放快的时候，宁可丢旧句也不叠着放。

    直接在本线程 winsound 播，不起子进程——起 python 子进程偶发卡顿几十秒
    （2026-12-02 01:11 卡了 106s，01:58 那次卡 29s），合成与播放都不慢，卡在 CreateProcess。
    """
    import wave as _wave
    import io as _io
    try:
        import winsound as _ws
    except Exception:
        _ws = None
    while True:
        item = _play_q.get()
        if item is None:
            return
        path, vol = item
        t0 = time.time()
        _plog("GET qsize=%d %s" % (_play_q.qsize(), os.path.basename(path)))
        try:
            if _ws is None:
                raise RuntimeError("winsound 不可用")
            w = _wave.open(path, "rb")
            params = w.getparams()
            data = w.readframes(w.getnframes())
            w.close()
            if params.sampwidth == 2 and abs(float(vol) - 1.0) > 1e-6:
                import numpy as _np
                a = _np.frombuffer(data, dtype="<i2").astype(_np.float32) * float(vol)
                data = _np.clip(a, -32768, 32767).astype("<i2").tobytes()
            buf = _io.BytesIO()
            o = _wave.open(buf, "wb")
            o.setparams(params)
            o.writeframes(data)
            o.close()
            _ws.PlaySound(buf.getvalue(), _ws.SND_MEMORY)
            _plog("DONE cost=%.2f %s" % (time.time() - t0, os.path.basename(path)))
        except Exception as exc:
            _plog("FAIL cost=%.2f %s" % (time.time() - t0, exc))
            emit(event="warn", msg="音响没响：%s" % exc)


def _start_play_loop():
    global _play_on
    if _play_on:
        return
    _play_on = True
    threading.Thread(target=_play_loop, daemon=True, name="play").start()


def play_enqueue(path, vol):
    _start_play_loop()
    dropped = 0
    while _play_q.qsize() >= PLAY_BACKLOG:
        try:
            _play_q.get_nowait()
            dropped += 1
        except queue.Empty:
            break
    _play_q.put((path, float(vol or 1.0)))
    _plog("PUT qsize=%d drop=%d %s" % (_play_q.qsize(), dropped, os.path.basename(path)))


SOS, TASK, SPB = 151936, 151937, 151938
NSP = 6561
EOS_LOCAL = NSP
STOP = (NSP, NSP + 1, NSP + 2)
TOPP, TOPK, WIN, TAU = 0.8, 25, 10, 0.1


def _wid(s):
    """量长度按读音算：汉字一字一，英文数字串按字母数折成字（三四个字母算一个）。"""
    w = 0
    for tok in re.findall(r"[A-Za-z0-9]+|.", s):
        if len(tok) > 1 and tok.isascii() and tok.isalnum():
            w += max(1, (len(tok) + 2) // 3)
        else:
            w += 1
    return w


def split_text(t, maxlen=30):
    """一行一条；行内超长才按句末标点、再按逗号补救。"""
    t = (t or "").replace("\\n", "\n").strip()
    if not t:
        return []
    out = []
    for line in re.split(r"\n+", t):
        s = line.strip()
        if not s:
            continue
        if maxlen > 0 and _wid(s) > maxlen:
            for seg in re.findall(r"[^。！？!?；;…]+[。！？!?；;…]*", s):
                seg = seg.strip()
                if not seg:
                    continue
                if _wid(seg) > maxlen and re.search(r"[，,、]", seg):
                    out.extend(x.strip() for x in re.split(r"(?<=[，,、])", seg) if x.strip())
                else:
                    out.append(seg)
        else:
            out.append(s)
    return [x for x in out if re.search(r"[\w\u4e00-\u9fff]", x)]


def trim(y, sr, thresh=0.012, pad_ms=60):
    import numpy as np
    env = np.abs(y)
    if env.size == 0:
        return y
    idx = np.nonzero(env > thresh * max(env.max(), 1e-6))[0]
    if idx.size == 0:
        return y
    a = max(0, idx[0] - int(sr * pad_ms / 1000))
    b = min(len(y), idx[-1] + int(sr * pad_ms / 1000))
    return y[a:b]


def softmax(x):
    import numpy as np
    x = x - x.max()
    e = np.exp(x)
    return e / e.sum()


def ras_sampling(scores, decoded):
    import numpy as np
    probs = softmax(scores)
    order = np.argsort(-probs, kind="stable")
    cum, p, idx = 0.0, [], []
    for j in order:
        if cum < TOPP and len(p) < TOPK:
            cum += probs[j]; p.append(probs[j]); idx.append(j)
        else:
            break
    p = np.asarray(p, dtype=np.float64)
    idx = np.asarray(idx, dtype=np.int64)
    top = int(np.random.choice(idx, p=p / p.sum()))
    rep = int(np.sum(np.asarray(decoded[-WIN:]) == top)) if decoded else 0
    if rep >= WIN * TAU:
        s2 = scores.copy(); s2[idx] = -np.inf
        p2 = softmax(s2)
        top = int(np.random.choice(len(p2), p=p2))
    return top


class Voice:
    def __init__(self):
        t0 = time.time()
        import numpy as np
        import torch
        torch.set_num_threads(TH)
        import soundfile as sf
        from cosyvoice.cli.cosyvoice import CosyVoice2
        import llama_cpp
        from llama_cpp import (llama_batch_init, llama_batch_free, llama_decode,
                               llama_get_logits_ith, llama_get_memory, llama_memory_clear)
        self.np = np
        self.torch = torch
        self.sf = sf
        self.llama_cpp = llama_cpp
        self.batch_init = llama_batch_init
        self.batch_free = llama_batch_free
        self.decode = llama_decode
        self.logits_ith = llama_get_logits_ith
        self.get_memory = llama_get_memory
        self.memory_clear = llama_memory_clear

        t1 = time.time()
        # 解码走下面的 llama_cpp + gguf，CosyVoice2 里 torch 那套 Qwen2 从头到尾没人调。
        # 默认初始化会 from_pretrained(CosyVoice-BlankEN) 建一份空壳，再 load_state_dict(llm.pt)
        # 把权重读进来盖掉，两份加起来约 2.8G，读完就废。这里把两步都绕过去。
        # 想走原样加载（读 llm.pt、真正建 Qwen2）就把 LLVOICE_TORCH_LLM 设成 1。
        if env_str("LLVOICE_TORCH_LLM", "0").strip().lower() in ("1", "true", "yes", "on"):
            emit(event="warn", msg="按 LLVOICE_TORCH_LLM 走原样加载，会读 llm.pt 与 CosyVoice-BlankEN")
        else:
            try:
                import cosyvoice.llm.llm as _llm_mod
                from cosyvoice.cli.model import CosyVoice2Model as _C2Model

                def _enc_init(self_, pretrain_path):
                    torch.nn.Module.__init__(self_)
                    self_.pretrain_path = pretrain_path
                _llm_mod.Qwen2Encoder.__init__ = _enc_init

                def _load_flow_hift(self_, llm_model, flow_model, hift_model):
                    self_.flow.load_state_dict(torch.load(flow_model, map_location=self_.device, weights_only=True), strict=True)
                    self_.flow.to(self_.device).eval()
                    hd = {k.replace("generator.", ""): v for k, v in torch.load(hift_model, map_location=self_.device, weights_only=True).items()}
                    self_.hift.load_state_dict(hd, strict=True)
                    self_.hift.to(self_.device).eval()
                _C2Model.load = _load_flow_hift
            except Exception as exc:
                emit(event="warn", msg="跳过 torch LLM 失败，退回完整加载：%s" % exc)

        self.m = CosyVoice2(MODEL, load_jit=False, load_trt=False, fp16=False)
        self.sr = self.m.sample_rate
        emit(event="stage", what="torch", seconds=round(time.time() - t1, 2))

        t1 = time.time()
        self.llm = llama_cpp.Llama(model_path=GGUF, n_ctx=4096, n_batch=1024,
                                   n_threads=TH, logits_all=False, verbose=False)
        self.ctxp = self.llm._ctx.ctx
        self.NV = self.llm.n_vocab()
        self.NLOG = NSP + 3
        emit(event="stage", what="gguf", seconds=round(time.time() - t1, 2))

        t1 = time.time()
        mi = self.m.frontend.frontend_zero_shot("", PTEXT, REF, 24000, "")
        self.pt_list = mi["prompt_text"][0].tolist()
        self.pst = mi["llm_prompt_speech_token"][0].tolist()
        del mi["text"], mi["text_len"]
        self.mi = mi
        emit(event="stage", what="frontend", seconds=round(time.time() - t1, 2))
        self.load_seconds = round(time.time() - t0, 2)

    def synth(self, rid, text, speed=None, maxlen=None, volume=1.0, play=None):
        np, torch, sf = self.np, self.torch, self.sf
        speed = SPEED_D if speed is None else float(speed)
        maxlen = MAXLEN_D if maxlen is None else int(maxlen)
        play = PLAY_D if play is None else bool(play)
        pieces = split_text(text, maxlen)
        if not pieces:
            emit(event="error", id=rid, msg="没字可念")
            return
        outdir = os.path.join(BASE, "out", "engine")
        os.makedirs(outdir, exist_ok=True)
        stem = re.sub(r"[^0-9A-Za-z_-]", "", str(rid))[:24] or ("t%d" % int(time.time()))
        m, mi = self.m, self.mi
        t_all, first, talk = time.time(), None, []
        for n, s in enumerate(pieces, 1):
            t1 = time.time()
            try:
                tk, _ = m.frontend._extract_text_token(s)
                text_ids = torch.concat([mi["prompt_text"], tk], dim=1)[0].tolist()
                ids = [SOS] + text_ids + [TASK] + [SPB + t for t in self.pst]

                self.memory_clear(self.get_memory(self.ctxp), True)
                b = self.batch_init(len(ids), 0, 1)
                b.n_tokens = len(ids)
                for i, t in enumerate(ids):
                    b.token[i] = t
                    b.pos[i] = i
                    b.n_seq_id[i] = 1
                    b.seq_id[i][0] = 0
                    b.logits[i] = 1 if i == len(ids) - 1 else 0
                rc = self.decode(self.ctxp, b)
                self.batch_free(b)
                if rc != 0:
                    raise RuntimeError("llama_decode rc=%d" % rc)

                n_new = len(text_ids) - len(self.pt_list)
                min_len, max_len = int(n_new * 2), int(n_new * 20)
                pos, li = len(ids), len(ids) - 1
                silent = getattr(m.model, "silent_tokens", None) or None
                np.random.seed((hash(str(rid)) & 0xFFFF) + n)
                tokens, cur_silent = [], 0
                tllm = time.time()
                for i in range(max_len):
                    ptr = self.logits_ith(self.ctxp, li)
                    scores = np.ctypeslib.as_array(ptr, shape=(self.NV,))[SPB:SPB + self.NLOG].astype(np.float32)
                    if i < min_len:
                        scores[EOS_LOCAL] = -np.inf
                    top = ras_sampling(scores, tokens)
                    li = 0
                    if top in STOP:
                        break
                    if silent is not None and top in silent:
                        cur_silent += 1
                        if cur_silent > 5:
                            continue
                    else:
                        cur_silent = 0
                    tokens.append(top)
                    b = self.batch_init(1, 0, 1)
                    b.n_tokens = 1
                    b.token[0] = SPB + top
                    b.pos[0] = pos
                    b.n_seq_id[0] = 1
                    b.seq_id[0][0] = 0
                    b.logits[0] = 1
                    rc = self.decode(self.ctxp, b)
                    self.batch_free(b)
                    pos += 1
                    if rc != 0:
                        raise RuntimeError("llama_decode rc=%d" % rc)
                ell = time.time() - tllm

                uuid = "p%d" % n
                m.model.hift_cache_dict[uuid] = None
                tok = torch.tensor([tokens], dtype=torch.int32)
                wav = m.model.token2wav(token=tok, prompt_token=mi["flow_prompt_speech_token"],
                                        prompt_feat=mi["prompt_speech_feat"], embedding=mi["flow_embedding"],
                                        token_offset=0, uuid=uuid, stream=False, finalize=True, speed=speed)
                y = trim(wav.squeeze(0).numpy(), self.sr)
                m.model.hift_cache_dict.pop(uuid, None)
            except Exception as exc:
                emit(event="error", id=rid, msg="第 %d 句合成失败：%s" % (n, exc))
                return
            el = time.time() - t1
            if first is None:
                first = el
            pp = os.path.join(outdir, "%s_%02d.wav" % (stem, n))
            sf.write(pp, y, self.sr)
            if play:
                play_enqueue(pp, volume)
            talk.append(y)
            if n < len(pieces):
                talk.append(np.zeros(int(self.sr * GAP), dtype=np.float32))
            emit(event="part", id=rid, n=n, total=len(pieces), path=pp,
                 seconds=round(len(y) / self.sr, 2), gen=round(el, 2), text=s)
        audio = sum(len(x) for x in talk) / self.sr
        allp = os.path.join(outdir, "%s_all.wav" % stem)
        try:
            sf.write(allp, np.concatenate(talk), self.sr)
        except Exception:
            allp = ""
        emit(event="done", id=rid, parts=len(pieces), audio=round(audio, 2),
             gen=round(time.time() - t_all, 2), first=round(first or 0, 2), all_path=allp)


def main():
    t0 = time.time()
    try:
        voice = Voice()
    except Exception as exc:
        emit(event="fatal", msg="加载失败：%s" % exc)
        return 1
    emit(event="ready", load=voice.load_seconds, sr=voice.sr, total=round(time.time() - t0, 2))
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        cmd = msg.get("cmd")
        if cmd == "quit":
            break
        if cmd == "ping":
            emit(event="pong")
            continue
        rid = msg.get("id") or ("t%d" % int(time.time() * 1000))
        text = msg.get("text") or ""
        try:
            voice.synth(rid, text, msg.get("speed"), msg.get("maxlen"),
                        msg.get("volume", 1.0) or 1.0, msg.get("play", None))
        except Exception as exc:
            emit(event="error", id=rid, msg="%s" % exc)
    return 0


if __name__ == "__main__":
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
