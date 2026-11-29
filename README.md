# aquaPulse

AquaPulse 是面向鱼塘摄食振动采集的监测面板。网页控制 EAI-BOX1500 启停采集，盒子把 HWT605-CAN 六轴数据和 USB 摄像头录像按同一批次保存到 TF 卡，再通过 4G DTU 上传到服务器。

```text
HWT605-CAN ── CAN2 ──┐
                     ├── EAI-BOX1500 ── RS485 ── 4G DTU ── TCP 15002 ── 服务器
USB UVC 摄像头 ──────┘       │                                                │
                             TF 卡                                  AquaPulse HTTPS 网页
```

- **采集**。盒子本地记录三轴加速度、三轴角速度及 H.264 MP4。当前录像设置为 720p、15 fps、约 500 kbps。
- **存储**。停止后先上传六轴数据，再分块上传视频。视频支持断点续传、逐块 CRC32 和完整文件 SHA-256 校验。盒子保留原件，网页可请求补传或确认清理。
- **查看**。总览显示月度热力图和近期采集时长。历史批次支持相对时间筛选、六轴波形、视频播放及下载。热力图按北京时间统计保存的采集批次。
- **运维**。设备页显示节点在线状态、接口、地址和时长，以及盒子 TF 卡与服务器系统盘的用量。

## 代码入口

| 文件 | 作用 |
| --- | --- |
| `eai_can_capture.py` | 盒子端 CAN 采集、TF 存储、串口控制和状态上报 |
| `eai_video.py` | GStreamer 录像、续传和本地原件管理 |
| `imu_dtu_receiver.py` | 服务器端 DTU 接收、六轴 CSV 导出和控制接口 |
| `dashboard_gateway.py` | 公网入口的登录保护和页面转发 |
| `dashboard_media.py` | 视频存储、校验、分段播放、补传与删除 |
| `imu_dashboard.html` | 网页界面与图表 |

部署步骤、启动命令和现场检查见 [部署与运维](docs/部署与运维.md)。第三方网页资源见 [第三方声明](THIRD_PARTY_NOTICES.md)。

## 本地检查

```bash
python3 -m py_compile dashboard_gateway.py dashboard_media.py \
  eai_can_capture.py eai_video.py imu_dtu_receiver.py
```
