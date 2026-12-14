# Siril Meteor Monitor

在 Siril 的 light 序列里自动找**流星轨迹**。逐帧检测，不依赖堆栈，所以跟踪漂移、场旋、
蒙光渐变和天光变化都不影响结果。可以直接扫描 Siril 当前打开的序列或单张图，
也可以选一个目录；结果在 Siril 自己的叠加层上画出来，双击某一行就在 Siril 里打开对应帧。

- 运行环境：**Siril >= 1.3.6**，依赖 `numpy`、`opencv-python`（Siril 自带的 Python 环境里通常已有）
- 当前版本：插件 **v0.2.0**

---

## 安装

Siril 只会把 `%APPDATA%\siril\scripts\` 里的文件列进“脚本”菜单。不要把源码复制进去，
那样每次改代码都要再复制一遍；仓库里自带一个几行的启动器 `MeteorMonitor.py`，
它只负责把 Siril 指向本仓库的检出目录。

1. 克隆本仓库到你喜欢的位置。
2. 把 `MeteorMonitor.py` 复制到 `%APPDATA%\siril\scripts\`。
3. 改启动器里的 `REPO_DIR` 为本仓库的路径（或者设置环境变量 `SIRIL_SCRIPTS_REPO`）。
4. 在 Siril 里执行 `reloadscripts`（或重启），脚本菜单里出现 `MeteorMonitor.py`。

```bash
git clone https://github.com/Duawieh/Siril-Meteor-Monitor.git
copy Siril-Meteor-Monitor\MeteorMonitor.py "%APPDATA%\siril\scripts\"
```

---

## 用法

打开 Siril，加载一个序列或一张图，然后从脚本菜单运行。插件会读取 Siril 当前打开的
目标；“选目录…”可以改为扫描任意目录（FITS、TIFF、PNG、JPEG 等所有 Siril 能读的格式）。

### 两种应用范围

| 模式 | 做什么 | 什么时候用 |
|---|---|---|
| **仅单帧** | 每张图独立检测 | 人工挑出来的图层合集、单张图、不是时间序列的一组图 |
| **应用到序列** | 单帧检测 + 时序过滤 | 真正连续拍摄的序列 |

单帧上，一条屋顶反光边、一束激光、一颗卫星和一颗流星是同一种东西：细、直、连续的亮线，
所有门槛都能通过。能把它们分开的只有时间——流星只在一张里出现，下一帧同一位置和沿射线
方向都没有它。序列模式只比较**相邻两帧**（t−1 / t+1），绝不看得更远，所以同一位置在不同
夜晚出现的两颗流星都会保留：

- **静止**：同一线段在相邻帧同一位置同样亮 → 地景、激光束、传感器辉光
- **连续轨迹**：沿射线方向在相邻帧有新的信号，而本帧同位置没有 → 卫星、飞机、飞鸟

被剔除的候选不会消失：它们保留在表格里，灰色、默认不勾选，随时可以勾回来。

### 结果表

- 第一列是**保留**勾选框，单击切换；“全选 / 全不选 / 仅选通过项”批量操作。
- “显示被序列过滤剔除的项”控制被剔除行是否可见。
- 双击某一行：在 Siril 里打开该帧，并用选框标出这条候选；“叠加勾选候选”把当前勾选的
  候选画在 Siril 的叠加层上（不写文件）。
- “导出勾选项…”：把勾选的行写成 **CSV**（`utf-8-sig`，Excel 直接打开）和 **JSON**
  （附带的检测参数），两个文件并排。

### 参数

- **最短长度 px**：低于此长度的线段不考虑，默认 160。
- **亮度（积分 SNR）**：线段中位信噪比 × √长度。
- **最大弯曲 %**：矢高 / 弦长，针孔投影下真流星应为 0，实测值来自镜头畸变。
- **灵敏度**：`标准` 用 3σ 掩膜播种；`暗弱优先` 把播种阈值降到 2σ 并整体放宽门槛。
  一条 2σ 的轨迹过不了 3σ 掩膜，后面怎么放宽都没用，所以必须换整套参数。

实测基线（9 张流星图层、600 张深空原图）：标准预设 7 条 / 11 条，暗弱预设 11 / 11；
600 张原图上标准 0 候选、暗弱 1 条（一条真卫星轨迹）。只对线性原始帧有效；
8 位成品图上会多出噪声候选。

---

## 命令行

不开 Siril 也能跑：

```bash
python meteor_scan.py scan     X:/data/lights --min-len-px 320 --annotate 10
python meteor_scan.py scan     X:/data/nightscape --sequence
python meteor_scan.py transient X:/data/lights --group 20
python meteor_scan.py selftest X:/data/lights/Light_0001.fit
```

- `scan`：逐帧线性检测，结果写到 `results.csv`。加 `--sequence` 会在相邻帧之间做上面的
  时序过滤，被剔除的行保留在 CSV 里，`seq` 列标明 `static` / `ray`。
- `transient`：按组做中值堆栈再找残差，不限形状，较慢，用来交叉验证“什么都没找到”。
- `selftest`：往一张真实原图里注入一条已知亮度的轨迹，证明检测器对**你的**数据有反应。
  只有这样得出的“没找到”才可信。

---

## 其他文件

| 文件 | 说明 |
|---|---|
| `meteor_scan.py` | 检测核心：背景模型、Hough 播种、各项门槛、时序过滤、命令行 |
| `arcmeasure.py` | 沿候选测量弯曲度（矢高） |
| `starfind.py` / `startable.py` / `starwindow.py` | Siril `findstar` 的 Python 移植，及星表窗口 |
| `gui.py` | 浏览器调参面板 |
| `native/` | 实验性的 C++/CUDA 版本，见 `native/build.bat` |
| `tools/regress_trails.py` + `tools/trail_truth.json` | 回归测试：用人眼确认过的真值检查检测器 |

### 回归测试

```bash
python tools/regress_trails.py                  # 单帧检测，两个预设
python tools/regress_trails.py --sequence       # 时序过滤
```

测试图像**不在仓库里**。`tools/trail_truth.json` 列出了需要的目录、每个文件的真值轨迹
（以全分辨率像素坐标给出）以及为什么某条轨迹被归为可选或仅暗弱预设可见。
把 `path` 改成你自己的目录即可；缺少的集合会被跳过。

---

## 许可证

MIT
