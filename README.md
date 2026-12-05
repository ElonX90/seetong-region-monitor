# Seetong 区域监控

预览 Seetong 云端摄像头，在本机检测选定区域的人数，保存抓拍和录像，并通过 WxPusher 发送事件提醒。可同时启用第 1、2、3 路，也可以只开启其中任意一路或两路。支持 Windows、WSL Ubuntu 和 Linux x86_64。

## 架构与实现

```mermaid
flowchart LR
    Camera[Seetong 摄像头与云信令] --> SDK[Windows x64 Seetong SDK]
    SDK -->|压缩视频包| FFmpeg[FFmpeg]
    FFmpeg -->|解码帧| Detection[Python 区域人数检测]
    Detection -->|JPEG 与人数| Dashboard[本机监控网页]
    FFmpeg -->|MPEG-TS 分段| Recorder[录像与容量管理]
    Detection -->|人数变化与抓拍| Recorder
    Recorder -->|事件录像保存后| Push[WxPusher 手机提醒]
    Recorder -->|抓拍与录像| Playback[HTTPS 事件回看]
    Push -->|签名链接| Playback
```

| 模块 | 实现 |
| --- | --- |
| 云取流 | `seetong-login-probe.py` 登录 Seetong 云端，读取设备列表及 P2P 信令配置。原厂 SDK 注册设备，按从 1 开始的通道号订阅视频，媒体回调将压缩包交给 FFmpeg。 |
| Windows 与 Linux | `seetong-monitor.py` 启动 `seetong_wine.py` 作为取流子进程。Windows 使用本机 Python 加载原厂 SDK，Linux 或 WSL 使用 Wine 内的 Windows x64 Python 加载同一套 DLL。子进程通过标准输入接收连接参数，经带临时令牌的回环 TCP 连接传回视频包。主进程负责解码、检测、录像和网页。解码长时间没有新帧或取流退出时，主进程清理旧连接并自动重连。 |
| 预览与人数检测 | FFmpeg 解码画面，Python 用 ONNX Runtime 运行 YOLOX，合并重复人体框，以人体框底边中心判断人是否在选定区域内。人数稳定约 1 秒后更新，增加时保存带检测框的 JPEG。网页以轮询方式读取预览、人数和事件列表，检测区域按通道保存。 |
| 事件与连续录像 | `seetong_recording.py` 接收 FFmpeg 按原视频编码封装的 MPEG-TS 分段。事件分段先短暂缓存在内存中，区域有人时写入事件文件，清空并经过尾录时间后结束。连续录像可独立开启。两类录像各有磁盘配额，写入前清理相应类型最旧的已保存文件。 |
| 消息与手机回看 | `seetong_alerts.py` 在事件录像保存后向绑定的 WxPusher 设备发送消息。启用 HTTPS 回看时，`seetong_event_share.py` 提供独立的回环服务，按文件名和到期时间校验签名，仅提供该事件的描述、抓拍和视频。首次播放时用 FFmpeg 转成 H.264 MP4，并支持浏览器按字节范围读取和拖动进度。 |

监控网页和控制 API 只监听回环地址。Windows 默认端口为 `8765`，Ubuntu 一键部署用 `18767`，手动启动示例用 `18765`。启用手机回看时，事件回看服务默认使用独立端口 `18766`。录像、截图、区域设置、容量配置和凭据都放在运行时数据目录，直接启动时默认是 `outputs/seetong-data/`，可用 `--data-dir` 改动。仓库忽略默认数据目录、签名密钥、SDK 副本和模型文件。

`start.cmd` 是 Windows 入口，`deploy/` 放 Ubuntu 安装脚本和系统服务，`outputs/` 放应用程序与运行时校验清单。

## Windows 本地一键启动

克隆仓库后，双击根目录的 `start.cmd`。首次运行需要联网，脚本会检查 Python 和 FFmpeg，缺少时用 WinGet 安装，然后创建项目内的 `.venv`、安装 Python 依赖并下载和校验 YOLOX 模型。已有监控服务运行时，脚本直接打开监控页。

取流需要本机已安装相匹配的 Seetong 1.0.12.3 Windows 客户端，或已有下文所述的 SDK 副本。脚本会从默认安装目录复制并校验所需 DLL。若电脑没有 WinGet，可先安装 64 位 Python 3.11、3.12 或 3.13，并把 `python` 和 `ffmpeg` 加入 PATH。

脚本打开 `http://127.0.0.1:8765/`。在「监控操作」勾选要启用的通道，再点「应用通道设置」。首次使用时在「设置」输入 Seetong 账号。点击任一路画面可放大，在「编辑区域」保存检测区后开启该路人体检测。也可双击 `outputs\启动监控.cmd` 进入同一流程。Linux 和 WSL 请按下文部署。

Windows DPAPI 加密的账号和密码、每路检测区域和截图保存在 `outputs/seetong-data/`。清除已保存的账号可在页面上操作。关闭启动窗口即可停止本机服务。

启动检测后，区域内从无人变为有人会自动保存事件录像。片段会尽量包含触发前约 8 秒的画面，并在确认区域清空后继续录约 2 秒。期间有其他人进入或离开时，录像会持续到区域清空。「区域事件」会显示截图、触发时间和区域人数变化，也可回看或下载相应的录像。

要在手机上接收提醒，安装 [WxPusher](https://wxpusher.zjiecode.com/download/)，在手机 App 的「我的 → SPT」复制令牌。把令牌粘贴到本机监控网页的「手机提醒」，填写设备名称并绑定。列表支持对每个设备发送测试提醒或解绑。每次事件录像保存后，监控服务会向已绑定的接收端推送通道和触发时间。SPT 用 Windows DPAPI 加密保存在 `outputs/seetong-data/`。也可在 WxPusher App 内绑定它支持的微信推送渠道。

配置手机可访问的 HTTPS 回看地址后，提醒会附上单次事件的签名链接。只要对应录像仍在保留，链接就可以打开；录像因存储上限被清理后，回看页及截图、视频和下载链接会提示已清理。升级前已经发出的 24 小时链接仍遵循原到期时间。手机提醒列表中的「测试录像提醒」会把最近一次已保存事件的链接发给所选设备。

区域人数持续增加 1 秒、减少 2 秒或归零 5 秒后才更新。每次确认变化只抓拍一次；短暂漏检不会结束录像。区域从无人变为有人时开启事件，确认无人后收尾，录像保存后向每台已绑定设备提交一条提醒。回看窗口单独读取录像总时长，和播放同时加载。事件录像采用两秒关键帧间隔，普通录像仍保留原始码流。

历史录像中的人物筛查使用同通道已核验的外观样本。可在事件行点「按最新反馈重新判断」。重新判断会排除该录像自身的样本，并保留已保存的人工反馈和对应截图。核验时可结合历史录像的通道和日期筛选，补充不同日期、衣着和光照下的样本。

勾选某路的「录像」并应用设置后，会保存该路的连续录像，约每 10 分钟分一段。人体检测触发的事件录像独立保存。页面顶部「历史录像」可按通道、日期和类型筛选，再回看或下载。录像保存在 `outputs/seetong-data/recordings/`，各路共享两类存储配额。「设置」中可调整事件视频及截图和连续录像的上限，默认分别为 2 GB 和 8 GB。达到上限时先删除该类最旧的已保存文件。

每路的启用、检测、连续录像和模型选择保存在 `channels.json`。已记住云账号时，服务启动后恢复保存的组合。各路独立取流和重连，人体推理共用一个轮流处理最新画面的队列。

人体检测使用 [OpenCV Zoo YOLOX INT8 模型](https://github.com/opencv/opencv_zoo/tree/main/models/object_detection_yolox)。下载下方的模型文件并保存为 `outputs/seetong-yolox.onnx`。本地取流依赖已安装的原厂 Seetong DLL。

在监控页的「人体检测模型」中可以切换模型。将 [YOLOX-Nano 权重](https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx) 下载为 `outputs/seetong-yolox-nano.onnx` 后，首次启动默认使用 Nano。服务会保存所选模型。遇到夜间强光或远处人员时，可切回原模型。Nano 权重的 SHA-256 为 `c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d`。

[下载 object_detection_yolox_2022nov_int8.onnx](https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/object_detection_yolox/object_detection_yolox_2022nov_int8.onnx)

## 固定本地取流依赖

在升级官方客户端前，运行 `python .\outputs\seetong_sdk.py`。它会从本机 Seetong 1.0.12.3 安装复制五个已校验的 DLL 到 `outputs/seetong-sdk/1.0.12.3/`。程序优先加载这份副本，并校验所有文件的 SHA-256。尚未固定时，程序可从同版本的官方安装目录加载。

仓库包含 SHA-256 清单和复制脚本。DLL 文件保存在本机。固定版本可隔离官方桌面客户端升级，取流仍依赖 Seetong 云服务和摄像头固件的兼容性。

### DLL 调用方式的来源

先用 REA 检查 `Funclib.dll` 的 PE 导出表，再用反汇编定位播放函数并推断参数的用途。导出表能确认函数名和地址。参数类型、实际取值和调用顺序通过反汇编与运行时观察交叉确认。

`outputs/seetong-official-trace.py` 用 Frida 跟踪官方客户端正常播放时的 SDK 调用。在实测中，客户端通过 `FC_AddWatch(key, 1, 0, 1)` 请求播放，`key` 由设备 ID 和通道号组成。`outputs/seetong-login-probe.py` 用 `ctypes` 声明调用和媒体回调，在登录自己的账号并取得设备及信令配置后复现该流程。回调收到的视频包再交给 FFmpeg 解码验证。

## Ubuntu 云服务器一键部署

需要一台启用了 systemd 的 Ubuntu 24.04 x86_64 服务器。从已有的 Windows Seetong 1.0.12.3 安装中准备上面校验过的 SDK 文件，并私下复制到服务器。装过本项目的服务器可复用已安装的 SDK。

```sh
git clone https://github.com/ElonX90/seetong-region-monitor.git
cd seetong-region-monitor
sudo bash deploy/install-ubuntu.sh /path/to/seetong-sdk/1.0.12.3
```

如果 SDK 已放在克隆目录的 `outputs/seetong-sdk/1.0.12.3/`，可省略路径参数。脚本校验 SDK，安装 Wine、FFmpeg 和 Python 依赖，下载并校验 Windows x64 Python 和 YOLOX 模型，最后以专用账号启动 `seetong-monitor.service` 并设为开机自启。程序安装在 `/opt/seetong-monitor/`，设置和录像保存在 `/var/lib/seetong-monitor/data/`。

在自己的电脑运行下面的命令，把 `USER@SERVER` 换成服务器的 SSH 用户和地址。保留该终端，浏览器打开 `http://127.0.0.1:18767/`。

```sh
ssh -N -L 127.0.0.1:18767:127.0.0.1:18767 USER@SERVER
```

首次打开网页时，填写自己的 Seetong 账号，选第 1 路，勾选「在本机记住账号和密码」和「同时保存连续录像」，点击「打开预览」。账号会保存在服务器的数据目录。之后系统服务会自动恢复第 1 路的连续录像。需要人数检测时，在预览中框选区域并开启检测。用 `systemctl status seetong-monitor` 或 `journalctl -u seetong-monitor -f` 查看服务状态和日志。

## Linux 与 WSL 手动运行

Linux 主进程运行检测、录像、网页和提醒。Wine 子进程加载 Windows x64 SDK，用回环连接转发视频。已在 WSL Ubuntu 24.04.4 和阿里云 Ubuntu 24.04.2 的 x86_64 环境验证摄像头取流和重启后恢复录像。

以下命令适用于 Debian 或 Ubuntu x86_64。把项目及本机已校验的 `outputs/seetong-sdk/1.0.12.3/` 和 `outputs/seetong-yolox.onnx` 私下复制到服务器。可同时复制 `seetong-data` 中的 `regions.json` 和 `storage.json`，以保留检测区域和容量设置。Windows 的 DPAPI 凭据需要在 Linux 网页上重新输入。

```sh
sudo apt install python3-venv ffmpeg wine xvfb xauth unzip
cd ~/seetong-monitor
python3 -m venv .venv
.venv/bin/pip install numpy onnxruntime Pillow
```

将 [Python 官网的 Windows embeddable package (64-bit)](https://www.python.org/downloads/windows/) 解压到 `~/seetong-monitor/win-python/`。也可使用 [官方 x64 NuGet 包](https://www.nuget.org/packages/python/3.12.10)，并以解压后的 `tools/python.exe` 替代命令中的 `win-python/python.exe`。Windows Python 只用标准库。若在 WSL 验证，把项目和 SDK 复制到 Linux 文件系统，直接从 `/mnt/c` 加载 SDK 在实测中发生了异常。

```sh
export WINEPREFIX="$HOME/.local/share/seetong-wine"
xvfb-run -a wine "$PWD/win-python/python.exe" "$(winepath -w "$PWD/outputs/seetong_wine.py")" --self-test
xvfb-run -a .venv/bin/python outputs/seetong-monitor.py \
  --wine-python "$PWD/win-python/python.exe" --port 18765 --autostart 1
```

从本机连接服务器时，使用 SSH 隧道。监控网页只监听服务器的回环地址。

```sh
ssh -N -L 18765:127.0.0.1:18765 USER@SERVER
```

访问 `http://127.0.0.1:18765/`。首轮在网页里保存账号并打开预览，确认有画面，再设检测区域和手机提醒。Linux 将账号和 SPT 存为仅服务用户可读写的 `0600` 文件，请使用私有的数据目录。还未保存通道组合时，`--autostart 1` 使用已保存的账号启动第 1 路。保存组合后重启会恢复该组合。

验证取流后，可将下面内容保存到 `~/.config/systemd/user/seetong-monitor.service`，由 systemd 管理后台进程。

```ini
[Unit]
Description=Seetong camera monitor

[Service]
WorkingDirectory=%h/seetong-monitor
Environment=WINEPREFIX=%h/.local/share/seetong-wine
ExecStart=/usr/bin/xvfb-run -a %h/seetong-monitor/.venv/bin/python outputs/seetong-monitor.py --wine-python %h/seetong-monitor/win-python/python.exe --port 18765 --autostart 1
Restart=on-failure
RestartSec=10
TimeoutStopSec=25

[Install]
WantedBy=default.target
```

执行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now seetong-monitor`。要让用户服务在退出 SSH 后继续运行，并在重启后随系统启动，需对服务用户执行 `sudo loginctl enable-linger "$USER"`。

### 阿里云盘事件备份

Linux 可通过第三方开源客户端 [aliyunpan](https://github.com/tickstep/aliyunpan) 上传已结束的人员事件。后台扫描 `recordings/*-event.ts`，将视频封装为 MP4，和关联截图一起按 `/Seetong监控/日期/通道/年月日_时分秒` 上传。新备份按北京时间命名，例如目录 `2026-11-28_20-41-00`、视频 `2026-11-28_20-41-00_ch2.mp4`。截图使用实际抓拍时间并附微秒区分同秒图片。已分配网盘路径的旧事件沿用原名称。连续录像和正在录制的 `.part` 文件不进入队列。

将客户端解压到 `/opt/seetong-monitor/tools/aliyunpan/`，确保下面的可执行文件路径存在。用监控服务用户完成网页登录授权。

```sh
sudo install -d -m 0700 -o seetong-monitor -g seetong-monitor \
  /var/lib/seetong-monitor/data/cloud-backup \
  /var/lib/seetong-monitor/data/cloud-backup/account
sudo -u seetong-monitor env ALIYUNPAN_CONFIG_DIR=/var/lib/seetong-monitor/data/cloud-backup/account \
  /opt/seetong-monitor/tools/aliyunpan/aliyunpan login
```

授权完成后安装并启动后台服务。

```sh
sudo cp deploy/seetong-cloud-backup.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now seetong-cloud-backup
```

备份服务默认每 30 秒扫描一次，每条事件独立重试，间隔逐步延长至最多 5 分钟。连续三次封装失败的事件标记为需要处理，其他事件继续上传。视频和每张截图分别记录上传、校验状态，重启后补传缺失文件。上传后下载回读，比对文件大小和 SHA-1；这会产生额外下载流量。旧版已上传记录迁移后标记为“已上传”，以区分新版本的“已校验”。

“历史录像”逐条显示网盘状态、文件完成数量、失败原因、下次重试时间和网盘保存位置，支持筛选、立即上传及手动重试。历史列表顶部显示汇总和损失记录。“网盘设置”可调整缓存容量、磁盘安全余量，并在授权失效时发起网页登录授权。授权链接仅由登录后台页面返回，不写入历史记录。用 `journalctl -u seetong-cloud-backup` 查看服务故障。

待上传文件通过硬链接暂存，默认缓存预算为 1 GB，磁盘安全余量为 2 GB。新事件入队会预留原视频、MP4 和回读校验空间。“网盘设置”保存到运行时数据库；`--pending-gb` 可在启动时显式覆盖缓存预算。优先清理已备份文件；有暂存副本的文件可以清理本地入口。未备份且尚未暂存的文件受保护，当事件容量耗尽时新录像可能不完整，会记录原因；磁盘低于安全余量时允许清理最旧未备份文件。损失记录保存在数据库中，界面展示最近 100 条及累计数量。历史索引独立于本地媒体，清理后仍可查询网盘位置。原有截图清理后，列表展示本地已清理占位。

授权失效或网盘已满会暂停整个上传队列，约每 5 分钟重试，人工完成授权后可提前恢复。备份复用已经绑定的 WxPusher 接收设备，对授权、容量、缓存、磁盘、坏文件及持续 5 分钟的传输故障发送提醒。同类故障合并，恢复时发送一次通知。HTTP 发送结果不明确时采用尽力投递，避免连续重复提醒。

网盘副本独立保留，本地容量清理不会触发网盘删除。授权文件位于私有运行时目录，部署时保持该目录独立于 Git 仓库。

### 手机事件回看

给监控程序的启动命令加上 `--share-base-url https://events.example.com`，将域名替换为手机能访问的 HTTPS 站点。事件服务在 `127.0.0.1:18766` 启动，可用 `--share-port` 修改端口。用 [HTTPS 反向代理](https://caddyserver.com/docs/quick-starts/reverse-proxy) 转发该站点的 `/event/*` 请求到事件服务。例如 Caddy 配置如下。

```caddyfile
events.example.com {
    reverse_proxy /event/* 127.0.0.1:18766
}
```

监控后台仍通过原端口和 SSH 隧道访问。请让回看站点的访问日志省略带签名的 URL，并只将链接发给允许看录像的人。链接可在有效期内转发给其他人使用。签名密钥 `event-share.key` 保存在原数据目录里，重启时复用。第一次从手机播放某条录像时会用 FFmpeg 转成 H.264 MP4，进程仅临时缓存最近播放的一条。
