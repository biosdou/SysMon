# SysMon 系统监视小部件

把"任务管理器 → 性能"页的核心数据（CPU / GPU / 内存 / 磁盘 / 网络）装进一个轻量的桌面悬浮面板，默认吸附在任务栏上方，一眼看清系统状态。

![预览](screenshot.png)

## 功能

- **实时性能面板**：CPU、GPU（NVIDIA 通过 `nvidia-smi`，其他显卡回退 Windows PDH 计数器）、内存、磁盘、网络上下行速度，各带迷你折线图
- **双色填充图**：已用部分为主题色、空闲部分为白色，深色背景下占用比例一目了然
- **置顶悬浮**：默认置顶，标题栏 📌 按钮或右键菜单一键切换
- **自由布局**：鼠标拖动任意位置并自动记忆；可吸附到任务栏上方左/右下角
- **托盘化**：✕ 或 Alt+F4 收进系统托盘（通知区域），双击托盘图标唤出面板，不退出进程
- **彻底退出**：右键菜单「退出」才真正关闭释放资源
- **开机自启**：右键菜单一键开关
- **单实例**、配置本地保存（`sysmon_config.json`）

## 运行

```bash
pip install psutil pystray pillow
pythonw sysmon_widget.py
```

## 打包 exe

推荐 **onedir** 模式（启动快、不受临时目录限制）：

```bash
pip install pyinstaller
pyinstaller --onedir --noconsole --name SysMon --icon sysmon.ico sysmon_widget.py
```

生成的 `dist/SysMon/SysMon.exe` 双击即用，无需 Python 环境（整个文件夹一起分发）。

如需单文件版可改用 `--onefile`，但部分环境（受限临时目录/杀毒软件拦截）下可能无法解包运行。

## 技术栈

Python 3 + tkinter（界面）+ psutil（系统指标）+ pystray（托盘）+ Pillow（图标）

## 说明

- GPU 数据依赖 NVIDIA 驱动自带 `nvidia-smi`；非 N 卡环境自动回退到 Windows 性能计数器（仅显存占用，无温度/利用率）
- 仅支持 Windows