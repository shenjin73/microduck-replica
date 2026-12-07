# 鸭子本地语音与听音乐

新版默认单击手柄右摇杆按钮 **R3** 开启监听，短“嘎”一声；松手说话，再次单击关闭，低“咕”一声。网页开关采用同样提示，只在实际切换时叫一次；Select、断开和服务退出等自动取消保持安静。默认 `ECHO_REPLY_MODE=duck`：已启用声控时执行明确坐站口令，音乐模式回答明确音乐问题；普通或未识别的话语保持安静，不复读人的声音，也不提供自由聊天。关闭会取消待处理的识别并停止录音/复读，再播放关闭提示。

提示声使用安装音效库的 WAV 时长，再加 100 毫秒启动余量和 350 毫秒尾音，期间暂停收音；提示声结束后稍停再说话。每次服务启动仍默认关闭监听和听音乐。

录音回放保留为单独的 `record` 命令，暂不绑定新按钮。明确需要旧复读行为时，可设置 `ECHO_REPLY_MODE=echo` 或传 `--reply-mode echo`；此时默认音调和语速提高到 1.25 倍，设为 1.0 可恢复原声。

本轮语音和网页音乐面板已通过SSH上机，分句问题经真人复测恢复。外放音乐声学和身体动作效果仍待真人验收，软件测试不代替这两项。详见 [本轮验证](../../docs/superpowers/verification/2026-10-25-audio-interaction.md)。下文初版历史验收对应按住说话的版本。

这是独立服务，通过 SSH 安装，沿用主程序的坐立动作接口，不重新烧录或重启 robotd/padd。只读旁听实体手柄，不独占输入设备。声音只放在内存，不保存对话录音文件。

**初版历史验收：2026-10-25 通过 SSH 部署到 duck-0de6（192.168.0.102），设为开机自启动。真实麦克风采集、变调回放、实体手柄 R3 按住/松开跑通。45项软件测试通过；用户随后明确确认真人语音“站起来和坐下都成功”。**

实际手柄为 Nintendo Switch Pro Controller，输入设备 /dev/input/event4。安装前后 robotd PID 1090、padd PID 1128 及启动时间均未变化，控制环保持 50 Hz。已设置服务 enabled，未为此重启整机；已配对手柄开机回连后，复读服务会自动检测。

适用硬件：64 位 Linux、TLV320AIC3104 HAT、已有正常的喇叭播放通路、支持 BTN_THUMBR 的实体手柄。采集的是项目初始化脚本使用的 Mic3R（右声道）。不支持网页模拟手柄的 R3。

## 听音乐与明确提问（已上机，外放与动作效果待验收）

网页可分别控制监听和听音乐；打开听音乐会同时打开麦克风，关闭监听会一起关闭音乐模式。R3 和网页读取同一个实际监听状态。实体手柄关闭时仍可从网页开始收音；真正的手柄断开、Select、输入溢出和服务退出会取消当前输入。

音乐模式复用这一条麦克风流，按短时能量起音及包络重复证据估计节奏和粗略感觉。轻快、舒缓、摇摆只是节奏反馈，不代表准确曲风或情绪识别。音乐不会送去普通复读或坐站口令识别。说“感觉怎么样”“喜欢这种歌吗”等明确问题时，单独的本地流式识别器复用已有 Vosk Model，按近期可靠节奏调用原生 chirp、coo、greet 音效；没有可靠节奏用 inquire。完整问题的逐词置信度至少 0.8；稳定完整 partial 保持 0.5 秒可以在音乐持续时回答，回应间隔至少 4 秒。提示声和尾音期间抑制自身收音。

连续采集请求 20 毫秒 period、80 毫秒 buffer；节拍时间按样本推进，避免驱动成批送达造成节奏失真。重复性估计只保留有限数值包络，每秒最多计算五次，状态读取复用缓存。平滑音乐通常需要数秒重复证据；没有清晰重复、声音停止或采集过期时不生成节拍。稳定读数只是音量包络的周期估计，强弱拍、倍速及混合节奏仍可能存在歧义；不同证据冲突时优先较强支持，不能保证唯一的音乐拍点。

仅 toggle 模式提供私有 `/run/duck-echo/control.sock`（目录 0700、socket 0600）。每连接一条 UTF-8 JSON 行，最多 8192 字节，只支持 `{"method":"status"}` 或 `{"method":"set","listening":true,"music":true}`；布尔值必须是 JSON true/false。返回监听、音乐、节奏和短故障信息，不提供录音、转写或任意机器人命令。服务重启默认关闭。hold 保留旧的按住说话行为，没有网页音乐控制 socket。

音乐问答需要已安装本地识别模型。模型未就绪会在状态里显示音乐识别故障；单独的录音回放及显式 echo 模式仍可使用。软件假 ALSA/UNIX socket 测试不等于真实外放音乐、混响和提问识别已通过验收。

## 中文口令模式

本地声控模式：说“坐下”“站起来”等明确短口令时执行对应动作；普通话语默认不回放。“不要坐下”、多个动作混在一句里、低置信度识别不会触发动作。按 Select、手柄断线或输入溢出会取消未执行的旧口令并关闭持续监听。

命令目录在 `command_catalog.py`，共享称呼、礼貌前缀和句尾语气与各命令动作模板组合生成词表；解析仍要求整句匹配，不做关键词或谐音猜测。当前支持：

- 坐/座/坐下、站/站起来（也支持单字“起”）：沿用原有姿态状态检查和幂等处理；
- 走/前进、退/后退：持续发送受限速度，直到收到下一条有效命令；同方向重复命令不会新建任务；
- 左转、右转：先停止持续移动，短转约 1 秒后停止，不恢复之前的行走；
- 抬头：小幅抬头后回正；
- 看左边、看右边：头部向对应方向短转后回正；
- 张嘴：张嘴约 0.9 秒后合上，取消或异常也会合嘴；
- 叫、叫两声：播放一次或两次 `chirp`，两次之间按音效时长留间隔；
- 停/停下/停一停：始终优先清除速度，不要求当前已站好。

“先停一停”“请向前走”“麻烦你把头抬起来”等模板组合都可识别。否定、引用和多动作句仍拒绝执行。持续移动由独立后台任务维持，识别线程可继续接收下一条命令；新命令先停止旧任务，R3 关闭、Select、卸力、服务退出、更新或状态异常也会取消移动，任务结束统一发送 `robot.stop`，并保留 robotd 的 deadman 兜底。

已经在鸭子 CPU 上通过 14 条合成测试语音，覆盖正向口令、否定、引用、混合动作和普通话语，识别约 0.26–0.51 秒，峰值内存约 144 MB。使用含未知语音及否定形式的小词表，避免完整听写的 6–7 秒延迟。用户随后使用实际麦克风与 R3 测试，并确认站起和坐下均成功。

验收后曾出现 SSH 与网页均不可达。后续经蓝牙配网恢复连接，将这台鸭子固定到 TP-LINK_5G_6494（5240 MHz），关闭其他已保存网络的自动连接及 Wi-Fi 省电。网页连续 20 次访问均成功。语音关闭约 160 秒、开启约 180 秒的蓝牙记录均无断链，手柄数据最大间隔均不足 49 毫秒；开启期间完成真人复读、坐下与站起，已取得两次动作 accepted=true 的日志。用户确认复读和摇杆均正常；另一次看到灯闪时，动作也正常，记录中没有对应断链。此前日志确有真实掉线，尚未确定其原因，短时复测不能证明长期间歇问题彻底消失。详见 docs/network-20261025.md 与本地 artifacts/duck-network-20261025/final-verification.json。

使用 Vosk small-cn-0.22，模型和依赖放在 /opt/duck-echo 内，不上传语音。完整录音不写入文件，日志只记口令类别、置信度和动作回执，不记普通对话文本。每次会先读当前坐立状态，重复“坐下”不会反向站起；主程序拒绝姿态请求时不绕过。坐着卸力后的恢复仍遵循现有固件要求。

单击模式在说话停顿后处理一句，最长 10 秒；识别结果超过 6 秒不再执行。自己复读和动作提示声期间会抑制收音，尾音结束后继续监听。普通自动分句适合安静环境，持续外放音乐时应开启音乐模式。

需要恢复旧版按住说话时，在 `/etc/default/duck-echo` 中设置 `ECHO_TRIGGER_MODE=hold`，然后只重启 `duck-echo` 服务。hold 模式仍在松开 R3 后处理；声控录满 10 秒时取消这一句。

```bash
# 先更新运行文件，再准备本地识别依赖和模型。离线安装可提供 ARM64/cp313 wheels。
sudo python3 /home/radxa/duck-echo/install.py
sudo python3 /opt/duck-echo/install_speech.py --mode actions \
  --archive /home/radxa/duck-echo/vosk-model-small-cn-0.22.zip \
  --wheels /home/radxa/duck-echo/arm64-wheels

# 观察识别，暂不执行动作：
sudo python3 /opt/duck-echo/install_speech.py --mode shadow

# 关闭口令识别（需要复读时另设 ECHO_REPLY_MODE=echo）：
sudo python3 /opt/duck-echo/install_speech.py --mode off
```

来源：[Vosk 官方模型](https://alphacephei.com/vosk/models)、[ARM64 安装支持](https://alphacephei.com/vosk/install)。

## SSH 上机

将本文件夹上传到鸭子的 `/home/radxa/duck-echo`。在鸭子上执行：

```bash
cd /home/radxa/duck-echo
arecord -l
python3 duck_echo.py devices
sudo python3 install.py prepare-mic
python3 duck_echo.py probe --seconds 3
python3 duck_echo.py record --seconds 4
sudo python3 install.py
journalctl -u duck-echo -n 30 --no-pager
```

`probe` 的 3 秒内在麦克风旁说话，输出包含 peak、rms、dbfs；静音/过短/采集失败时退出码为 2。`record` 命令在 4 秒内录音，然后播放；播放进程退出成功才会输出 `playback_ok: true`。进程成功仍需耳朵确认实际音质和喇叭响度。

安装需要 sudo；服务以 radxa 用户运行，并加入 audio/input/robot 附加组。依赖系统 Python 3、alsa-utils 和 systemd，无需下载 Python 包。

## 原声与设备设置

```bash
sudo nano /etc/default/duck-echo
# ECHO_PITCH=1.0 为原声，1.25 为较高较快的声音。
# ECHO_CHANNEL=1 为 Mic3R 右声道；仅硬件确实接左路时改成 0。
sudo systemctl restart duck-echo
```

仅重启复读服务。声卡名不同则修改 ECHO_CAPTURE/ECHO_PLAYBACK；本安装脚本的麦克风设置专用于 aic3104，其他声卡须另按其硬件确认采集通路。

## 诊断与撤回

- 配套新版 padd 存在时，服务读取 `/run/padd/mapping-state.json`，选择 padd 的实际 evdev 节点，即使该手柄没有 Linux 默认 BTN_THUMBR（318）也支持。自定义 R3／Select 按原始按钮或帽轴绑定处理；自定义配置省略 R3 时不回退 318。旧安装从未提供该状态文件时，才沿用第一个支持默认 R3 的手柄。
- 校准暂停会取消现有监听、识别、待执行动作和回放，期间按键只更新基线；配置、设备、进程或暂停状态变化都会重新建立按键基线。启动或恢复时已按住 R3，需要先释放再按。已经读过新版状态后，状态消失／损坏／进程退出时保守停用，直到有效状态恢复。
- 录不到声音：查看 `arecord -l`、probe 电平和 Mic3R 焊接/线路；尚未验证本机硬件，不把静音归因为软件或焊接。
- 播放提示 Device busy：松开原有发声扳机后再试。原生音效与复读可能竞争硬件播放通路；本版会报错，不会停止 robotd 或篡改全局 ALSA 播放配置。
- 变调同时改变语速；本版支持按键后识别坐立短口令，不含连续唤醒、自由对话和保持语速的变声。

```bash
sudo systemctl stop duck-echo
sudo python3 /opt/duck-echo/install.py uninstall
```

卸载会关闭复读服务并恢复安装前的麦克风采集设置。程序和备份留在 /opt/duck-echo、/var/lib/duck-echo；喇叭音量不受该安装脚本修改。安装或升级失败时会尝试恢复本次修改的文件、采集设置和此前的复读服务状态；恢复失败会明确输出错误。

## DualSense 蓝牙麦克风与过滤手柄（正式服务已验收）

`dualsense_mic.py` 是独立的普通 DualSense（`054C:0CE6`）麦克风探测和 WAV 录音工具，不接管 `padd`、不转发手柄输入、不调用 robotd，也不改变当前 HAT 麦克风和服务配置。它需要系统 `libopus0` 运行时，通过 Python `ctypes` 调用，不需要 PipeWire、编译器或额外 Python 包。DualSense Edge 和第三方克隆不在本原型范围内。

2026-11-30 已在 Radxa Zero 3W / ARM64 实测：只读探测收到 2090 个扩展 `0x31` 报告；启用后录制 14.99 秒，1499 个音频帧、0 解码错误，peak 6543、RMS 594。现有 Vosk 模型离线识别出“站起来、坐下来、往前走、停下来”，随后自由句识别不完整。该结果证明采集和离线识别链路可用，不代表已接入实时服务或达到最终识别率。

首次配对时必须先让适配器保持 pairable，再配对手柄；否则可能得到 `Paired: yes`、`Bonded: no` 的临时配对，BlueZ 会拒绝建立 HID：

```bash
bluetoothctl pairable on
bluetoothctl pair <手柄MAC>
bluetoothctl trust <手柄MAC>
bluetoothctl connect <手柄MAC>
bluetoothctl info <手柄MAC>  # 必须确认 Bonded: yes，并出现 hidraw
```

先让鸭子停止运动并保留 Xbox 为运动手柄。按 Create + PS 配对 DualSense 后执行：

```bash
# 若系统还没有 Opus 运行时，只需安装一次；本原型不自动修改系统包。
sudo apt-get install libopus0

# 只列出 hidraw，不读写手柄。
python3 dualsense_mic.py list

# 只读探测：读取 feature 0x05 和输入报告，不发送麦克风启用报告。
python3 dualsense_mic.py probe-safe --seconds 3

# 明确启用麦克风并录 10 秒；录音期间在手柄附近说话。
python3 dualsense_mic.py capture --seconds 10 --output /tmp/dualsense-mic.wav
```

`probe-safe` 应看到 `0x31` 普通报告；`capture` 才会发送带 CRC 的 `0x32` 启用报告和 500 ms keepalive，输出 48 kHz、16 bit、单声道 WAV，并汇总音频帧数、解码错误、peak 和 RMS。没有音频帧、HID 断连、写失败或超过 2 秒无报告时返回非零退出码，不能把只生成 WAV 文件当成录音成功。

开启麦克风后，音频与普通输入共用 `0x31` 报告，物理 DualSense 的 evdev 摇杆可能出现假输入。原型阶段不得让 `padd` 接管它；工具发现 `/run/padd/mapping-state.json` 已选择 DualSense 或状态无法安全解析时会拒绝 `capture`。首次实测中 `padd` 曾自动选择 DualSense，因此录音后已立即断开手柄。录音结束后先重连/重启 DualSense 清除双工状态，再把它当普通手柄使用。

正式接入由以下文件和服务组成：

- `dualsense_bridge.py`：过滤所有音频报告，只把普通报告发给 `Microduck DualSense Filtered` 虚拟手柄，同时通过 `/run/dualsense-mic/pcm.sock` 输出 48 kHz 双声道 PCM。
- `dualsense-mic.rules`：隐藏物理 DualSense event 节点，保留 hidraw 和 uinput 的 input 组权限，防止 `padd` 读取未过滤输入。
- `dualsense-bridge.service`：桥接常驻，不能随监听开关退出。
- `dualsense-mic.conf`：把 `ECHO_CAPTURE` 切换为 `unix:/run/dualsense-mic/pcm.sock`。
- `r3_voice_bridge.py` 与 `r3-dualsense.conf`：独立 R3 服务按名称监听虚拟手柄，不要求修改受兼容性保护的官方 `duck_echo.py`。

2026-11-30 正式服务实测：`dualsense-bridge`、`padd`、`duck-echo`、`microduck-assistant`、`r3-voice-bridge` 和 `robotd` 全部 active，`voice-guard.py` 返回 0。R3 开启后说“停下来”，日志为 `speech command=stop`，动作接口返回 `accepted=true`、`stopped=true`。麦克风保持开启会增加手柄耗电；长期重连、其他动作命令和识别率 A/B 仍需继续验收。

## 离线验证

```bash
python3 -m unittest discover -v
python3 -m unittest -v test_dualsense_mic
python3 duck_echo.py --help
python3 dualsense_mic.py --help
```

Linux 集成测试用临时假 arecord/aplay/amixer 程序运行真实子进程，覆盖录放、限时、断线、声卡忙碌、麦克风设置恢复；不代表真机声音已经验收。

## 实时语音问答（assistantd）

`assistantd` 复用豆包实时语音 WebSocket，把 ASR、LLM 和 TTS 放在同一条云端会话中。`speech_control.py` 先走本地命令目录，命中命令时不调用云端；未命中且不是否定、引用或多动作的语音才转发给 assistantd。问答首版不开放动作工具。

未配置 Key 时，assistantd 仍保持运行，但请求会返回 `missing DoubaoVoice API key`。配置 `/etc/microduck/assistant.json` 或 `DOUBAO_VOICE_API_KEY` 后，再在 `/etc/default/duck-echo` 中设置 `ECHO_ASSISTANT=1` 并重启 `duck-echo` 与 `microduck-assistant`。不要为问答设置 `ECHO_ASSISTANT=1` 后再忘记配置凭据。

`microduck-assistant.service` 与 `duck-echo` 联动启动和停止。播放回答时通过现有 `playback` 控制接口抑制收音，播放结束后约 250 ms 恢复，并清理旧音频。`assistant.json` 中的 `playback_gain` 控制问答播放幅度（当前鸭子设为 `0.5`），不改变系统音量或原生鸭叫。当前使用 DeepSeek `tide` 男声，并启用 `robot_effect`。默认音效预设为 `robot`：46 Hz、深度 0.85 的环形调制，8 bit 量化 + 2 倍采样保持，3 ms 梳状滤波，220–4800 Hz 带通和轻失真，最后以 1.12 倍速率播放（音高和语速一起升高），刻意保留明显的机械感。`assistant.json` 新增两个可选项：`robot_preset` 取 `light`/`standard`/`robot`/`duckbot`/`heavy`，`voice_pitch` 覆盖预设的播放速率（0.75–1.6）。旧配置不写这两项时使用 `robot` 预设及其 1.12 倍速率。五个预设都已用 DeepSeek ASR 回测，识别文本与原始 TTS 一致。R3、Select、新问题或服务退出会取消当前 WebSocket 和播放。问答服务使用 `websockets 17.3`，不新增 Python 依赖。


## 只读排障 Agent

`microduck-analyzer.service` 提供整机状态和指定舵机的语音排障。云端模型只能选择固定白名单工具：`get_health`、`get_bus_status`、`get_service_status`、`get_servo_status`，以及唯一受控动作 `nudge_servo_and_restore`。不开放 Shell、任意文件写入或任意机器人 RPC。

“转动 11 号舵机”等命令只在本机提取出的合法编号与工具参数一致时执行；一次只能操作一颗，整机策略停止且 15 颗全部卸力后才进入维护。默认转动约 5°，回读确认后恢复原始位置、卸力并交还主程序。相同命令在 60 秒内去重。否定命令、非法编号、多颗编号和编号不一致均不执行。

语音可直接询问“电压正常吗”“哪颗舵机最热”“现在整机状态怎么样”“现在音量是多少”“音量调到 50%”和“当前连接的 WiFi 是哪一个”。当前鸭子使用 `robot_preset=light`、`voice_pitch=1.0`，以正常速度播放较清晰的轻电子音效。DeepSeek ASR、聊天和 TTS 均直连；TTS 显式使用 `proxy=None`，不读取环境代理。

功能边界和实机验收记录见主仓库 `working-docs/duck-agent-functional-spec.md`。
