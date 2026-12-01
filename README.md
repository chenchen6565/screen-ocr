# ScreenOCR · 屏幕识别文字字母，可以快速完成屏幕上的内容复制

框选屏幕任意区域，自动识别其中的数字和字母，识别完直接进剪贴板，`Ctrl+V` 就能用。- **可在直播间主播发房间号抢房间码的时候快速抢码进房间**

专为「屏幕上有一串验证码 / 订单号 / 序列号，要手抄下来」这种场景做的。

**完全离线**，截图不上传、不联网、无广告、无次数限制。

<p align="center">
  <img src="docs/demo-select.png" width="720" alt="框选识别演示">
</p>

---

## 特性

- **框完就完**：松手即识别、即复制，不用再点"确认"按钮
- **两种模式**：单次截取，或锁定一块区域持续盯梢（内容一变自动刷新剪贴板）
- **纯数字字母模式**：自动过滤 `-`、空格、中文等杂字符，验证码/订单号拿来即用
- **全局热键**：在任何程序里按快捷键都能唤起，不打断当前工作
- **离线 OCR**：RapidOCR（ONNX Runtime）本地推理，中英文数字都支持，0.3~0.6 秒出结果
- **打包即用**：提供 PyInstaller 打包脚本，生成单文件夹绿色版程序

## 使用

启动后屏幕右下角会出现一个状态条 `● 就绪`，常驻待命，可用鼠标拖到任意位置。

| 热键 | 功能 |
|---|---|
| `Ctrl + Alt + Q` | 框选一块区域 → 识别 → 复制到剪贴板 |
| `Ctrl + Alt + W` | 框选一块区域 → 锁定并持续监控，内容变化时自动刷新剪贴板 |
| `Ctrl + Alt + X` | 停止持续监控 |
| `Esc` | 取消框选 |

**单次识别**：按 `Ctrl+Alt+Q`，屏幕变暗 → 拖动鼠标框住要识别的文字 → 松手，看到「已复制到剪贴板」提示后直接粘贴。

<p align="center">
  <img src="docs/demo-result.png" width="720" alt="识别结果自动写入剪贴板">
</p>

**持续监控**：按 `Ctrl+Alt+W` 框选后，程序会每隔 0.8 秒重新识别该区域，只有内容**变化时**才更新剪贴板。适合盯不断刷新的验证码、倒计时、实时数值。

右键状态条可以：
- 切换识别模式（数字字母 / 原样保留）
- 停止监控
- 退出

## 运行

### 直接用打包好的程序

```
dist/ScreenOCR/ScreenOCR.exe
```

> exe 依赖同目录的 `_internal` 文件夹，移动时整个文件夹一起移动。

### 从源码运行

```bash
pip install -r requirements.txt
python screen_ocr.py
```

仅支持 Windows（用到了 `RegisterHotKey`、`ImageGrab all_screens`、DPI 感知等 Win32 接口）。

### 自己打包

```bash
pip install pyinstaller
python -m PyInstaller --noconfirm --windowed --name ScreenOCR --onedir ^
  --icon icon.ico --collect-all rapidocr_onnxruntime screen_ocr.py
```

## 配置

首次运行会在程序同目录生成 `config.json`，也可以复制 `config.example.json` 修改：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `hotkey_once` | `ctrl+alt+q` | 单次识别热键 |
| `hotkey_monitor` | `ctrl+alt+w` | 持续监控热键 |
| `hotkey_stop` | `ctrl+alt+x` | 停止监控热键 |
| `alnum_only` | `true` | 只保留 `0-9 A-Z a-z`，过滤其它字符 |
| `monitor_interval` | `0.8` | 持续监控轮询间隔（秒） |
| `upscale` | `2` | 小区域自动放大倍数，小字识别不准可调到 3 |
| `show_toast` | `true` | 复制后是否弹出结果提示 |

热键支持 `ctrl` / `alt` / `shift` / `win` 组合字母或 `f1`~`f12`，例如 `"hotkey_once": "ctrl+shift+a"`。改完重启生效。

## 实现要点

做这个小工具踩过的几个坑，记录一下：

1. **全局热键不引第三方库**：用 Win32 `RegisterHotKey` + 独立线程消息循环，比 `keyboard` 之类的钩子库稳定，也不需要管理员权限。

2. **DPI 感知必须最先设置**：`SetProcessDpiAwarenessContext(-4)`（Per-Monitor V2）要在创建窗口前调用，否则高分屏下 Tk 报告的坐标和 `ImageGrab` 抓图的物理像素对不上，框选区域会整体偏移。

3. **剪贴板用 Win32 直接写**：`OpenClipboard` + `SetClipboardData(CF_UNICODETEXT)`，比 Tk 的 `clipboard_append` 可靠——Tk 实现的剪贴板内容在进程退出后会丢失。

4. **蒙层先透明化再销毁**：框选遮罩是全屏 `alpha=0.38` 的 Toplevel，直接 `destroy()` 后立刻截图，容易截到还没重绘完的残影（识别出来字发灰）。先把 alpha 归零、`update_idletasks()` 再销毁，屏幕立刻恢复。

5. **截图要向外扩 8 像素**：用户框得紧时，首尾字符经常被切掉半个，OCR 直接少识别一两位。`pad_bbox()` 把区域扩一圈再抓图，容错高很多。

6. **文本按行聚合**：OCR 返回的是若干独立文字块，需要按中心点 y 坐标聚成行（阈值取中位字高的 0.6 倍），行内按 x 排序拼接；相邻文字块间距超过 0.35 倍字高时补一个空格，保留原始排版。

## 已知限制

- 仅支持 Windows
- 彩色/花哨背景、艺术字、极低对比度场景识别率会下降，尽量框住纯色底上的文字
- 竖排文字、旋转文字不支持
- 持续监控会持续占用少量 CPU（约 3~8%，视区域大小）

## License

[MIT](LICENSE)
