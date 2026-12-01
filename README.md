# LLVoice

一键本地部署 CosyVoice2 q8 量化版（gguf）接入 AstrBot。CPU 运行不吃显卡，插件内容下载约 3.1 GB，需要一些时间。

## 一、它能干什么

- `/说话 今天想吃点什么` —— 把这句话合成语音条发出去
- `/嗓子 开|关|状态` —— 按会话开关
- `/音响 开|关|状态` —— 同时从本机音箱放出来（测试用）
- `/语音条 开|关|状态` —— 回复自动念
- `/引擎 开|关|状态` —— 手动起停引擎

一条消息一行 JSON 进引擎，引擎每合成完一句回一条，够一句就发一句。

## 二、装之前要准备的三样

插件不带模型，模型太大。三样东西，模型和源码都放在魔搭上，不用碰 GitHub。

```
data/voice_work/
  models/CosyVoice2-0.5B/        模型，约 2.4 GB
  gguf/cosyvoice_q8.gguf         语言模型权重，约 657 MB
  _dl/cosyvoice-main/            CosyVoice 源码，带 third_party/Matcha-TTS
```

都来自这个仓库：

https://www.modelscope.cn/models/modelscope_mp_889048682/astrbot-plugin-llvoice-model

### 1. 模型

仓库里 21 个文件、5.2 GB。其中 `llm.pt`（1.9 GB）和 `CosyVoice-BlankEN/`（946 MB）是 torch 那套语言模型的权重，插件默认用 gguf 跑，这两份不会读，下的时候排掉就行，实际只要 2.4 GB：

```
modelscope download --model modelscope_mp_889048682/astrbot-plugin-llvoice-model --local-dir <工作目录>/models/CosyVoice2-0.5B --exclude "llm.pt" "CosyVoice-BlankEN/*"
```

没装 `modelscope` CLI 就在网页上挑文件下，落到同一个目录。要下全量就把 `--exclude` 去掉。

### 2. gguf

同仓库里的 `gguf/cosyvoice_q8.gguf`，657 MB，下到 `<工作目录>/gguf/` 下。要改名的话改 `LLVOICE_GGUF` 环境变量。

### 3. 源码

同仓库里的 `src/cosyvoice-main.zip`，解开后目录名保持 `cosyvoice-main`，放在 `<工作目录>/_dl/` 下。里面已经带了 `third_party/Matcha-TTS`，不用另外下。

参考音不用管，插件自带 `assets/refs/R07.wav`，配套文本已经填好。

## 三、装 Python 环境

引擎不能用 AstrBot 自己的 python，要单独造一个虚拟环境。下面所有源都在国内，不用翻墙：

```
python -m venv <工作目录>/venv_cosy
<工作目录>/venv_cosy/Scripts/python.exe -m pip install -U pip -i https://pypi.tuna.tsinghua.edu.cn/simple
<工作目录>/venv_cosy/Scripts/python.exe -m pip install torch==2.3.1 -i https://pypi.tuna.tsinghua.edu.cn/simple
<工作目录>/venv_cosy/Scripts/python.exe -m pip install "setuptools<81" wheel -i https://pypi.tuna.tsinghua.edu.cn/simple
<工作目录>/venv_cosy/Scripts/python.exe -m pip install --no-build-isolation openai-whisper==20231117 -i https://pypi.tuna.tsinghua.edu.cn/simple
<工作目录>/venv_cosy/Scripts/python.exe -m pip install <插件目录>/wheels/llama_cpp_python-0.3.38-py3-none-win_amd64.whl
<工作目录>/venv_cosy/Scripts/python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
<工作目录>/venv_cosy/Scripts/python.exe -m pip install -e <工作目录>/_dl/cosyvoice-main -i https://pypi.tuna.tsinghua.edu.cn/simple
```

python 建议 3.10~3.12，3.12 上跑通过。

这几行的顺序不能乱，踩过的坑：

- `torch` 单独一行先装。清华 pypi 上的 Windows 版 torch 本身就是 CPU 版，不带 CUDA，不用另找源。要换源就用阿里的 torch 镜像：`pip install torch==2.3.1 -f https://mirrors.aliyun.com/pytorch-wheels/cpu/ -i https://pypi.tuna.tsinghua.edu.cn/simple`。别装 2.6 那类新版，会和 CUDA 包纠缠，本机无独显，白等。
- `pyworld` 别让它自己挑，0.3.4 只有源码包，3.12 上编不过，`requirements.txt` 里钉的是 0.3.5（有 cp312 wheel）。
- `openai-whisper` 20231117 是源码包，隔离构建里报 `No module named 'pkg_resources'`，所以要先把 `setuptools<81` 和 `wheel` 揣上，再带 `--no-build-isolation` 单独装它。
- `llama-cpp-python` 在 Windows 上自己编要 MSVC，官方预编译源（`abetlen.github.io`）国内基本连不上，所以 win_amd64 的 wheel 随插件带了，就在 `wheels/` 下，按上面那行用文件路径装。装完能 import 就行，包里的 dll 已经齐了。
- `flow_matching` 那条链路要 `lightning`，漏了会在 import 阶段倒，`requirements.txt` 里有。
- 结束时长按 Ctrl+C，stderr 可能蹦一条 llama_cpp `__del__` 的 `'NoneType' object is not callable`，是销毁噪声，不影响合成。
- 整套环境落下来约 2.6 GB。torch 省不掉：flow 和 hift 是 torch 的，gguf 只替掉语言模型那一段。

## 四、配置

进 AstrBot 面板，插件配置里填两项就够了：

- `engine_python`：指向上面那个 venv 里的 python.exe。留空会自动去工作目录找 `venv_cosy` 或 `venv`。
- `work_root`：留空就用插件目录下的 `data/voice_work`。模型放别处才改它。

`enabled` 打开，先用 `/说话 你好` 试。

起不来先看插件目录下 `data/engine.log`。

## 五、注意

- 只支持 Windows：引擎起子进程用了无窗口标志，本机外放用了 winsound。
- 合成一句中文大概几秒，第一次会慢，因为要加载模型和提参考音特征。
- 发出去的语音条是原始音量，`volume` 只影响本机外放的音量。
- 引擎默认绕过 torch 那一层：CosyVoice2 里那个 Qwen2 语言模型从头到尾没人调用（解码走 llama.cpp + gguf），但默认初始化会建一份空壳再读 `llm.pt` 盖上去，两份加起来约 2.9 GB，读完就废。这部分被跳过了。想走原样加载就把环境变量 `LLVOICE_TORCH_LLM` 设成 `1`，那时必须下全量模型（5.2 GB）。
