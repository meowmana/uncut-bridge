# uncut-bridge

给 [aistudio-api](https://github.com/DeconstructedCube/aistudio-api) 套一层 OpenAI 格式的翻译，让只认 OpenAI 接口的酒馆插件（比如写摘要的）也能用上它。

- 只用 Python 自带的库，一个文件，不用装任何东西
- 只在本机 `127.0.0.1:8765` 听，转给本机 `127.0.0.1:8080` 的 aistudio-api
- 钥匙原样转发，不存、不发给任何别的地方
- 四类安全设置全开到 `BLOCK_NONE`
- 流式请求（`stream: true`）接 aistudio-api 的流式口，边生成边吐
- 流式时谷歌还没出声的那段，每秒递一个空块：酒馆那层楼上的秒数会接着走，连接也不容易被当成断了掐掉
- 思考过程放在 `reasoning_content` 里递出去，酒馆能显示思考框
- 带 `[防截断]` 时，模型要是没走 reply、直接把正文写了出来（看着是变成流式了，这种正文照样会被掐），这一次会被掐掉悄悄重发，最多两次，思考框里会写一行“已掐掉重发”；还不听话才按普通流式放行，思考框里写“这次没防住”。放行的正文卡在一小段乱码上复读时会被掐断
- 上游 600 秒一个字都没给，会回一句 `upstream … sent nothing for 600s` 的报错，不再空回；要改等待时间设 `OAI_BRIDGE_TIMEOUT`（秒）
- aistudio-api 报错时，它给的号和原话原样写出来，比如 `[error 503] …`、`[error 502] Local proof minting failed…`：503 是谷歌那头挤，重新生成就行；502 签名失败多半是手机到谷歌的网断了
- 选了 `[防截断]`、模型写到输出上限正文没交出来时，会回一句 `[防截断] 模型写到输出上限…` 的提示，不再是一条空回复
- 酒馆那头停止或重新生成时，挂在 aistudio-api 上的那条请求一起掐掉，不让它占着后面的（流式才管；关了递空块 `OAI_BRIDGE_KEEPALIVE=0` 的，要等谷歌出声才发现酒馆走了）
- 模型列表里每个模型多一个 `[防截断]` 版本，选了才生效，不选照常走
- 正文后面单独一行写了 `<chapter_end>` 的，只把它前面的正文交给酒馆，后面的不要，当场挂断 aistudio-api 那条请求（aistudio-api 会跟着挂断谷歌）。要配合预设用，见下面“章末掐断”
- 支持工具调用：酒馆或插件（比如数据库填表）传来的工具会转给谷歌，谷歌调工具时按 OpenAI 的样子交回，流式也一样。选了 `[防截断]` 也不冲突：正文照样走防截断，插件的工具照样能调

## 防截断是什么

选 `gemini-xxx[防截断]` 时，翻译层会让谷歌不要直接写正文，而是调用一个叫 `reply` 的假工具，把整段正文当参数交回来，翻译层再把正文抠出来给酒馆。圈里传言这样被审查掐断得少。

先说清楚：

- 管不管用没有严格验证过，是传言
- 这也是在躲谷歌的审查，被抓到的话封的是 aistudio-api 登着的那个谷歌号，自己掂量
- 正文是一段一段到的：翻译层会让模型分几次调 `reply`，第一段短，后面每段一两个自然段，交一段酒馆里出一段

## 章末掐断

选 `[防截断]` 的什么都不用做：翻译层会多给模型一个交后记的工具 `afterword`，叫它正文全交完后调用；它一调就挂断，后记不显示。这时正文里出现 `<chapter_end>` 不算数（思维链里提到它也不会误掐），预设里加过下面那条的关掉。插件自带工具的请求（比如填表）不加这个。

不选 `[防截断]` 的，预设里加一条（角色选系统，放最末尾）：

```
正文全部写完后，另起一行单独输出 <chapter_end>，然后在它后面写一段不少于200字的后记，聊聊这一章的写作思路。<chapter_end> 必须原样照写，不加空格、不换成别的符号。
```

模型写到 `<chapter_end>` 时翻译层就挂断，后记不会出现在酒馆里，这次请求以“中途取消”结束，不是“正常写完”。

- 不选 `[防截断]` 时只认写完处的标签：它后面紧跟换行、是一次 `reply` 的最后几个字、或者是整段回复的结尾。模型在思考或大纲里顺嘴提到它（比如“确保 `<chapter_end>` 同步”）不算，照常放过去
- 实测这样不扣次数。aistudio-api 自己的面板照样会记一次，那是它自己的账，不代表谷歌扣了
- 别把 `<chapter_end>` 填进酒馆的“自定义停止词”：谷歌那头会自己停，翻译层看不见它，就掐不上
- Termux 里 `grep 掐断 ~/oai-bridge.log | tail -5` 能看到最近几次掐断的时间
- 不想要这个：设 `OAI_BRIDGE_END_TAG` 为空；想换个标签也是改它

## Termux 安装

装过 aistudio-oai-bridge（这个项目的前身）的，先粘这一行把旧的停掉、删掉旧的自启，再往下装：

```sh
pkill -f oai-bridge.py; sed -i '/oai-bridge/d' ~/.bashrc
```

没反应是正常的，冒出新的 `~ $` 就好。

先把 aistudio-api 装好跑起来，然后一次粘：

```sh
curl -fsSL https://raw.githubusercontent.com/meowmana/uncut-bridge/main/oai-bridge.py -o ~/oai-bridge.py
{ echo 'curl -sf --noproxy "*" -m 2 127.0.0.1:8765/health >/dev/null || (nohup ~/aistudio-api/.venv/bin/python ~/oai-bridge.py >~/oai-bridge.log 2>&1 &)'; cat ~/.bashrc 2>/dev/null; } > ~/.bashrc.new; mv ~/.bashrc.new ~/.bashrc
nohup ~/aistudio-api/.venv/bin/python ~/oai-bridge.py >~/oai-bridge.log 2>&1 &
sleep 1; curl -s --noproxy '*' 127.0.0.1:8765/health
```

- 国内下载 GitHub 文件常连不上，记得开梯子
- aistudio-api 没装在 `~/aistudio-api` 的，把第二行里的 python 路径改成你自己的

最后一行看到 `"ok": true` 就是起来了。以后每次打开 Termux 它会自己起，日志在 `~/oai-bridge.log`。

重开 Termux 以后模型不见了、上面那行检查什么都不显示的：多半是 11/22 之前装的，那时的安装命令在没有 `~/.bashrc` 的手机上写不进自启。粘这一行补上，再重开一次 Termux：

```sh
grep -qs oai-bridge ~/.bashrc || echo 'curl -sf --noproxy "*" -m 2 127.0.0.1:8765/health >/dev/null || (nohup ~/aistudio-api/.venv/bin/python ~/oai-bridge.py >~/oai-bridge.log 2>&1 &)' >> ~/.bashrc
```

## 电脑上（Linux / macOS / Windows）

程序本身不挑系统，有 Python 3.9 以上就能跑。下载 `oai-bridge.py`，在它所在的文件夹里：

```sh
python3 oai-bridge.py      # Linux / macOS
python oai-bridge.py       # Windows
```

看到 `oai-bridge on http://127.0.0.1:8765/v1` 就是起来了，窗口别关。aistudio-api 不在本机 8080 的话，先设 `OAI_BRIDGE_UPSTREAM` 指过去（Windows PowerShell 里是 `$env:OAI_BRIDGE_UPSTREAM="http://..."`）。

## 更新

Termux：菜单按 0 退到 `~ $`，粘这一行，下新版、停旧的、起新的：

```sh
curl -fsSL https://raw.githubusercontent.com/meowmana/uncut-bridge/main/oai-bridge.py -o ~/oai-bridge.new && mv ~/oai-bridge.new ~/oai-bridge.py && pkill -f oai-bridge.py; sleep 1; nohup ~/aistudio-api/.venv/bin/python ~/oai-bridge.py >~/oai-bridge.log 2>&1 &
```

再粘这行，看到 `"ok": true` 就是新版起来了：

```sh
curl -s --noproxy '*' 127.0.0.1:8765/health
```

自启那行不用动。下载要开梯子，没下下来的话旧的会照常跑着，换个网再粘一次就行。

Linux / macOS：在跑它的窗口按 Ctrl+C 关掉，在 `oai-bridge.py` 所在的文件夹里：

```sh
curl -fsSL https://raw.githubusercontent.com/meowmana/uncut-bridge/main/oai-bridge.py -o oai-bridge.py
python3 oai-bridge.py
```

Windows：在跑它的窗口按 Ctrl+C 关掉，在 `oai-bridge.py` 所在的文件夹里开 PowerShell：

```powershell
curl.exe -fsSL https://raw.githubusercontent.com/meowmana/uncut-bridge/main/oai-bridge.py -o oai-bridge.py
python oai-bridge.py
```

也可以直接在浏览器重新下 `oai-bridge.py`，把旧文件覆盖掉，再照常启动。

## 卸载

Termux：菜单按 0 退到 `~ $`，粘这一行，停掉、删掉自启、删掉关假流的开关、删掉文件：

```sh
pkill -f oai-bridge.py; sed -i '/oai-bridge/d; /OAI_BRIDGE_KEEPALIVE/d' ~/.bashrc; rm -f ~/oai-bridge.py ~/oai-bridge.log
```

没反应是正常的，冒出新的 `~ $` 就是删完了。

电脑上：在跑它的窗口按 Ctrl+C 关掉，再把 `oai-bridge.py`（下了 `check.py` 的话也一起）删掉。电脑上没有自启，也没装别的东西。

最后把酒馆和插件里填的 `http://127.0.0.1:8765/v1` 改回原来的地址，不然会连不上。

## 插件里怎么填

- 接口地址：`http://127.0.0.1:8765/v1`
- API Key：aistudio-api 的 `config.yaml` 里 `api_keys` 那把
- 模型：能直接拉列表，比如 `gemini-2.5-flash`，或者 `gemini-2.5-flash[防截断]`

## 酒馆聊天也走这里

- 聊天补全来源选「自定义（兼容 OpenAI）」，地址和密钥同上
- 想看思考：把「请求模型推理」勾上。酒馆的「推理强度」对 gemini 模型名不会发出来，选什么都一样

## 可调的环境变量

| 变量 | 默认 |
|---|---|
| `OAI_BRIDGE_UPSTREAM` | `http://127.0.0.1:8080` |
| `OAI_BRIDGE_PORT` | `8765` |
| `OAI_BRIDGE_HOST` | `127.0.0.1` |
| `OAI_BRIDGE_KEEPALIVE` | `1`。设成 `0` 就不在等的时候递空块 |
| `OAI_BRIDGE_REPLY_RETRIES` | `2`。带 `[防截断]` 时模型把正文写在 reply 外面，掐掉重发几次；`0` 是不重发 |
| `OAI_BRIDGE_DUMP` | 空。设成一个文件路径，就把谷歌回的每一行原样记进去（里面有你的正文，排查完记得删） |
| `OAI_BRIDGE_END_TAG` | `<chapter_end>`。见“章末掐断”，设成空就关掉 |
| `OAI_BRIDGE_EXTRA_MODELS` | `gemini-4-neon,gemini-4-hydrogen,gemini-4-carbon`。aistudio-api 的列表里没有也照样列出来（各带一个 `[防截断]`），逗号隔开，设成空就不加 |

不想要等的时候递空块（酒馆计时会回到僵着不动的老样子）：

Termux，装好以后菜单按 0 退到 `~ $` 粘这一行，以后每次自启也都是关着的：

```sh
{ echo 'export OAI_BRIDGE_KEEPALIVE=0'; cat ~/.bashrc 2>/dev/null; } > ~/.bashrc.new; mv ~/.bashrc.new ~/.bashrc; export OAI_BRIDGE_KEEPALIVE=0; pkill -f oai-bridge.py; sleep 1; nohup ~/aistudio-api/.venv/bin/python ~/oai-bridge.py >~/oai-bridge.log 2>&1 &
```

Linux / macOS 启动时写成 `OAI_BRIDGE_KEEPALIVE=0 python3 oai-bridge.py`；Windows PowerShell 先 `$env:OAI_BRIDGE_KEEPALIVE="0"` 再 `python oai-bridge.py`。

## 自检

```sh
python check.py
```

会起一个假的 Gemini 端，把模型列表、错钥匙、普通对话、流式、思考、防截断各走一遍。

想拿真谷歌试工具调用（翻译层要先跑着，会用掉五次请求）：

```sh
python try-tools.py
```

它装成一个要填表的插件，发表、收表、回传结果、开防截断再来一遍，每一步写通过还是没过。
